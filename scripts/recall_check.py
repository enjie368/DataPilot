'''10 个问题在 schema 库的召回抽检。'''

import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))
from app.infrastructure.chroma_store import ChromaStore
from app.infrastructure.siliconflow_embedding import SiliconflowEmbedding
from config.settings import get_settings

CASES = [
    ("上个月各品类的成交额分别是多少", ["category", "gmv", "yyyy_mm"]),
    ("2026 年 10 月华东区有多少订单", ["order_no", "region", "华东"]),
    ("抖音渠道卖了多少件", ["channel", "quantity", "抖音"]),
    ("退款订单的金额要不要算进销售额", ["order_status", "refunded", "paid"]),
    ("手机和食品哪个贡献的销售额更高", ["category", "list_price", "手机"]),
    ("怎么区分新客和老客", ["register_date", "register_channel"]),
    ("周末和工作日的销量有差别吗", ["is_weekend", "day_of_week"]),
    ("商品的标价和成交价有什么区别", ["list_price", "unit_price"]),
    ("各省份的销售额排名", ["province"]),
    ("库里有用户年龄和性别吗", ["数据不支持", "年龄"]),
]

emb = SiliconflowEmbedding()
store = ChromaStore(get_settings().chroma_dir)

hit = 0
for i, (q, keys) in enumerate(CASES, 1):
    hits = store.query("schema", emb.embed_batch([q])[0], top_k=3)
    blob = " ".join(h.text for h in hits)
    ok = any(k in blob for k in keys)
    hit += ok
    print(f"[{'OK  ' if ok else 'MISS'}] Q{i:02d} {q}")
    print(f"       期望命中: {keys}")
    for h in hits:
        print(f"       {h.score:.4f} | {h.text[:64].replace(chr(10), ' ')}")
    print()

print(f"=== 命中 {hit}/{len(CASES)} ===")
