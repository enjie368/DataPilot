# DataPilot

企业问数系统。用户用业务口语提问，系统把它翻译成 SQL、在只读账号下执行、返回结果表和图表；问制度类问题时改走知识库检索，问「为什么跌了」时走归因分析。

不是 Text-to-SQL 的 demo，而是围绕「LLM 生成的 SQL 能不能真的拿去用」搭的一整套护栏：口径仲裁、只读执行、行级权限、失败自修复、全链路埋点。

## 它解决什么问题

业务同学想问数，通常有三条路：提需求等排期、自己学 SQL、或者直接问 ChatGPT 然后拿到一条跑不通的语句。DataPilot 走第三条路，但把「跑不通」和「跑对了但口径不对」这两种失败都当成一等公民处理：

- 同一个「成交额」，有人指含退款的财务口径，有人指仅 paid。这类冲突不靠模型猜，靠一份口径字典仲裁，字典里没定义的指标必须反问，不许自己发明。
- LLM 会编造字段名。编了就按执行报错回灌给模型让它自己改一次，改不动才报错。
- 华东的销售问「各区域成交额」，不该看到华西的数据。权限在 SQL 生成之后、执行之前做 AST 级改写，不是靠提示词请求模型配合。问数与归因两条通道都走同一个 `ScopedExecutor`，连自修复里的每次试跑也一起被限。
- 每次问数落一条 trace（问题、SQL、是否通过校验、执行是否成功、行数、耗时、token、成本），被问到「这个数准不准」时能回溯。

## 三条通道

| 通道 | 触发 | 实现 |
|---|---|---|
| 数据问数 | 默认 | 检索 schema/指标 → 生成 SQL → 校验（AST + 只读 + 白名单表）→ 执行 → 失败自修复一次 → 返回结果表 |
| 制度问答 | 命中制度词（报销/流程/审批/假期…）或指定 `datasource_id=ds_docs` | 向量检索 → 命中则按资料作答并给引用，未命中直接回答「资料里没有」，不调模型 |
| 归因分析 | 命中原因词（为什么/原因/为何）且不含制度词 | ReAct Agent 自己决定查哪几组数，调用归因工具做环比拆解，输出结论 + 明细表 |

## 架构

四层，依赖只往里指。`domain` 不认识任何第三方库，`application` 只认识 `domain` 里的端口（Protocol），真正的 MySQL / Chroma / DeepSeek 都在 `infrastructure` 里，由 `main.py` 和 `scripts/` 这两个装配点 new 出来注入。

```
app/
  domain/           模型与端口（AskAnswer、QueryTrace、SqlExecutor、LlmPort…）
  application/      用例：ask_question、generate_sql、sql_validator、self_repair、
                    permissions、clarify、memory、ask_knowledge、attribution、react_agent
  infrastructure/   MySQL 执行器、Chroma 向量库、DeepSeek 客户端、埋点仓储、文档解析
  interface/api/    FastAPI 路由、Bearer 鉴权、请求响应模型
```

## 快速开始

前置：Python 3.11+、MySQL 9（库名 `datapilot_dw`）、DeepSeek 与 SiliconFlow 的 API key（DeepSeek 没有 embedding 接口，向量化走 SiliconFlow 的 bge-m3）。

```bash
python -m venv .venv
.venv\Scripts\activate            # Windows
pip install -r requirements.txt

cp .env.example .env              # 填 DEEPSEEK_API_KEY / SILICONFLOW_API_KEY / DB_PASSWORD

python scripts/seed_data.py       # 建表 + 灌演示数据（约 7 万行明细）
python scripts/ingest.py           # 灌知识库（schema / metrics / docs 三个库）
python main.py                     # http://127.0.0.1:8000/web/
```

浏览器打开 `http://127.0.0.1:8000/web/`，在右上角填 token（**你自己生成并记下的明文**，服务端只存它的 sha256，见下文「鉴权」），然后直接问「2026年10月各渠道成交额」。

Docker 方式：

```bash
docker compose up -d               # 应用 8001，MySQL 3307；等 app 变 healthy
docker compose exec app python scripts/seed_data.py
docker compose exec app python scripts/ingest.py
```

容器里的 `/app/data` 是具名卷，本地 `data/` 是另一份 —— 两边的向量库互不相通，换环境必须重新灌知识库。

## 接口

| 方法 | 路径 | 说明 |
|---|---|---|
| POST | `/api/v1/ask` | `{question, session_id?, datasource_id?}`，三条通道统一入口 |
| POST | `/api/v1/feedback` | `{trace_id, feedback: 1\|-1}`，只能改自己那条，改不到一律 404 |
| POST | `/api/v1/documents` | 上传文件灌进指定知识库。需 `dept=all`；扩展名白名单 `.txt`/`.md`/`.markdown`/`.jsonl`/`.pdf`，其余 415；边写边计数，超 20 MB 返回 413 |
| GET | `/health` | 存活探针，不查任何外部依赖 |
| GET | `/api/v1/meta` | 配置自检，返回模型名与「key 是否已配」，不吐明文 |
| GET | `/docs` | Swagger。`APP_ENV=prod` 时连同 `/redoc`、`/openapi.json` 一起关闭 |

所有接口都带三条安全响应头（`X-Content-Type-Options` / `X-Frame-Options` / `Referrer-Policy`）。`/ask` 限流每分钟 10 次、每天 200 次，`/documents` 每分钟 2 次、每天 50 次，超限返回 429 并带 `Retry-After`。

鉴权是 `Bearer <明文 token>`。`.env` 的 `DATAPILOT_TOKENS` 里**只存 sha256**，格式 `<sha256>:员工号:部门`，服务端把请求里的明文现算一次哈希再比对；部门决定可见区域（`east` / `north` / `south` / `southwest` / `all`）。明文不要写进任何被 git 跟踪的文件。

## 评测

两套题：50 条开发集（写规则时反复看的那批）和 20 条留出集（出完题不看、不调 prompt，只跑一次）。判分比结果集而不是 SQL 文本 —— 两边都归一化（数值留两位、行排序、列名不看）后逐格比对。

| 数据集 | v1 | v2 |
|---|---|---|
| 开发集 50 条 | 72.0%（36/50） | 100%（50/50） |
| 留出集 20 条 | 55.0%（11/20） | 90%（18/20） |

**这个 100% 不能当能力看。** v2 的 R1~R8 规则是从那 50 条的失败里逐条总结出来的，在同一批题上考出 100% 属于训练集分数。真正的泛化证据是留出集的 90%。

留出集这 18 条也不是一次跑出来的：首跑 65%，定位到 2 条真错（缺「商品均价」口径、退款率和金额同查时误加 `WHERE order_status='paid'` 导致退款率恒为 0），补完口径字典和提示词后再跑升到 85%，再补一条「维度值不许翻中文」的反例后到 90%。剩下 2 条失败都是「问二级品类时多输出了一列父级品类」—— 这是产品规则 R7 的要求（保证子层级能归属到父层级），不是错误。

两点要提前说明：

- **20 条样本的 ±2 条就是 ±10 个百分点。** 同一份 prompt 同一题跑两次，B09 一次输出两列一次三列、B19 一次长表一次宽表，都能通过判分。所以 65%→90% 这个提升里，有 10 个点来自口径修复，另有 10 个点来自采样波动。要更稳的结论得每题跑 3 次取多数。
- **这 20 条已经泄漏**（失败原因被逐条分析过）。它现在是开发集，不再是盲集。要证明泛化，需要另出一批不给我看的题。

跑评测：

```bash
python eval/run_eval.py --version v2                              # 开发集
python eval/run_eval.py --version v2 --dataset eval/dataset_blind.jsonl   # 留出集
python eval/run_eval.py --version v2 --out data/eval_detail.jsonl         # 落逐条明细
```

不花 token 的验证：

```bash
python scripts/ask.py "2026年10月各渠道成交额" --dept all        # 走完整问数
python scripts/ask.py "住宿标准是多少" --dept all --kb docs       # 走制度通道
python scripts/ask.py "为什么手机跌了" --dept all --why --period 2026-10   # 走归因，纯 SQL 不调模型
pytest -q                                                        # 373 个用例
```

## 已知限制

- **限流是进程内计数。** `ratelimit.py` 的两个限流器挂在 `@lru_cache` 上，`uvicorn --workers 4` 会变成 4 份独立配额，实际额度翻 4 倍。多进程部署前要换 Redis 的 `ZSET` 滑动窗口。
- **归因通道的追问判据是字面规则**：上一轮是归因、且本句不超过 20 字又不含指标词，才继续留在 Agent 通道。所以「那上个月各渠道成交额呢」这种带指标词的追问会掉回普通问数通道，接不上归因上下文。
- **权限改写对「sqlglot 解析不了」的 SQL 一律拒答**，不是放过。这是安全优先的取舍：模型偶尔吐出结构异常的 SQL 时，用户看到的是「行级权限无法生效」而不是一次裸查。
- **单 worker**：会话记忆和配置缓存都在进程内，多 worker 会各存一份。要横向扩必须先把状态外移。
- **MySQL 容器用 root 建库**，`MYSQL_ROOT_HOST="%"` 允许容器网段内任意主机连 root。端口已绑 `127.0.0.1:3307`，仅本机可达；上公网前要建独立应用账号。
- **ReAct 通道没有成本上限**，一次归因能跑 6~8 步、上万 token，限流只按次数卡，不按钱卡。
- **每条 SQL 都新建连接，没有连接池。** 实测本机握手 ~44ms（`pymysql.connect` 5 次均值），一次归因 6 条 SQL 就多 260ms，占 11.5s 的 2%。单 worker + 内部工具的量级不值得为 2% 引入池和连接生命周期管理，QPS 真的上来再加。

## 后续

- ~~LangGraph 重写同一循环做选型对比~~ **已评估，结论不引入**：同等功能下手写编排层 84 行、框架 105 行，多 11 个依赖，`checkpointer` / `interrupt()` / 子图 / 并行分支 / 时间旅行五项能力本工程都用不上，详见 `docs/选型对比.md` 第十节
- ~~归因结果接进会话记忆~~ **已完成**：`Turn` 加 `channel`，归因轮把真正打到事实表的 SQL（`Attribution.last_sql`）写进记忆，追问时按 `system → 历史 → 本次问题` 注入；会话键统一为 `工号:session_id`，两条通道共用同一份记忆
- 按问题召回压 schema 上下文（v2 现在把整篇口径字典塞进 prompt，单条 4371 token，有压缩空间）
- ~~`ToolBox` 加 SQL 改写钩子~~ **已完成**：钩子下沉到 `SqlExecutor`（`app/application/permissions.py` 的 `ScopedExecutor`），归因通道与自修复的每次试跑都已被改写覆盖
- 真要横向扩（`uvicorn --workers N`）时再说：限流换 Redis 的 `ZSET` 滑动窗口、会话记忆外移。**当前 `Dockerfile` 是单 worker，进程内计数就是对的，不提前引入 Redis**
