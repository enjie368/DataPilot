'''全局配置：从 .env 读取，全项目共用一份。

为什么要有这个文件：
  .env 里只有"值"（字符串），没有类型、没有默认值、没有校验。
  这个文件负责把那些字符串变成带类型的 Python 属性，并在启动时校验。
'''

from functools import lru_cache   # lru_cache：把函数第一次的返回值缓存住，之后直接给同一个对象
from pathlib import Path          # Path：面向对象的路径操作，比 os.path 拼接清晰

from pydantic import SecretStr
from pydantic_settings import BaseSettings, SettingsConfigDict

# __file__                    → ...\DataPilot\config\settings.py
# .resolve()                  → 转成绝对路径
# .parent                     → ...\DataPilot\config
# .parent                     → ...\DataPilot   ← 项目根
# 目的：.env 用绝对路径，不管从哪个目录启动程序都能找到它
BASE_DIR = Path(__file__).resolve().parent.parent


class Settings(BaseSettings):
    # 继承 BaseSettings（不是 BaseModel）才有"自动从 .env / 环境变量读取"的能力

    model_config = SettingsConfigDict(
        env_file=BASE_DIR / ".env",     # 去哪个文件读
        env_file_encoding="utf-8",      # 用 UTF-8 解码；Windows 默认 GBK，.env 里有中文会报错
        extra="ignore",                 # 文件里有不认识的键就跳过，不报错
    )

    # ---- 运行环境 ----
    app_env: str = "dev"
    # 字段名小写，自动匹配 .env 里的大写键 APP_ENV
    # （pydantic 默认大小写不敏感，所以 .env 写成大写没问题）

    # ---- LLM：DeepSeek ----
    deepseek_api_key: SecretStr = SecretStr("")
    llm_base_url: str = "https://api.deepseek.com"
    llm_model: str = "deepseek-flash"  # 默认：快、便宜
    llm_model_hard: str = "deepseek-v4-pro"  # 归因等难任务
    llm_thinking: bool = False  # 评测要可复现，默认关

    # ---- Embedding：SiliconFlow ----
    siliconflow_api_key: SecretStr = SecretStr("")
    embedding_base_url: str = "https://api.siliconflow.cn/v1"
    embedding_model: str = "BAAI/bge-m3"
    embedding_batch_size: int = 32
    embedding_dimension: int = 1024

    # ---- 向量库 ----
    chroma_dir: str = str(BASE_DIR / "data" / "chroma")
    meta_db_path: str = str(BASE_DIR / "data" / "meta.sqlite3")

    # ---- 切片与存档 ----
    chunk_max_chars: int = 500
    chunk_overlap: int = 100
    uploads_dir: str = str(BASE_DIR / "data" / "uploads")

    # ---- 接口护栏 ----
    max_upload_mb: int = 20
    rate_limit_per_minute: int = 10
    rate_limit_per_day: int = 200

    # ---- MySQL 数仓 ----
    db_host: str = "127.0.0.1"
    db_port: int = 3306
    db_user: str = "root"
    db_password: SecretStr = SecretStr("")   # 同样用 SecretStr，日志里不泄露
    db_name: str = "datapilot_dw"
    db_ro_user: str = "datapilot_ro"
    db_ro_password: SecretStr = SecretStr("")

    @property
    def has_api_key(self) -> bool:
        '''是否已配置 DeepSeek key。只返回 True / False，不吐明文。'''
        return bool(self.deepseek_api_key.get_secret_value().strip())

    @property
    def has_embedding_key(self) -> bool:
        return bool(self.siliconflow_api_key.get_secret_value().strip())


@lru_cache
def get_settings() -> Settings:
    '''进程内单例：第一次调用才读 .env，之后都返回同一个对象。'''
    # 不写成模块级 settings = Settings() 的原因：
    #   那样 import 的那一刻就会读文件（隐式副作用），测试里也没法换配置。
    #   用工厂 + 缓存，测试时 get_settings.cache_clear() 就能换一份。
    return Settings()
