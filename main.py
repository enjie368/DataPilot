'''应用入口。'''
from pathlib import Path

from fastapi import FastAPI, Request
from fastapi.staticfiles import StaticFiles

from dotenv import load_dotenv

load_dotenv()

from config.settings import get_settings
from app.interface.api.document_router import router as document_router
from app.interface.api.ask_router import router as ask_router


PROD_ENVS = frozenset({"prod", "production"})


def is_prod(env: str) -> bool:
    '''生产环境的两种写法都算生产，其余一律按开发处理。'''

    return env.strip().lower() in PROD_ENVS


# 在入口处调用一次，之后整个进程共用（get_settings 内部有缓存）
settings = get_settings()
IS_PROD = is_prod(settings.app_env)
# app 是 FastAPI 实例；uvicorn 就是按 "main:app" 这个名字找到它的
# title / version 会显示在 /docs 页面顶部
app = FastAPI(title="DataPilot",
              version="0.1.0",
              docs_url=None if IS_PROD else "/docs",
              redoc_url=None if IS_PROD else "/redoc",
              openapi_url=None if IS_PROD else "/openapi.json",
              )

@app.middleware("http")
async def security_headers(request: Request, call_next):
    '''给每个响应补三条安全头；中间件签名必须是 async，内部只是透传。'''

    response = await call_next(request)
    response.headers["X-Content-Type-Options"] = "nosniff"
    response.headers["X-Frame-Options"] = "DENY"
    response.headers["Referrer-Policy"] = "no-referrer"
    return response


app.include_router(document_router)
app.include_router(ask_router)

WEB_DIR = Path(__file__).resolve().parent / "web"
if WEB_DIR.is_dir():
    app.mount("/web", StaticFiles(directory=str(WEB_DIR), html=True), name="web")

@app.get("/health")
# 装饰器：把下面的函数注册成"收到 GET /health 请求时调用它"
def health() -> dict:
    '''存活探针：只证明进程活着，不依赖任何外部资源。'''
    return {"status": "ok", "env": settings.app_env}


@app.get("/api/v1/meta")
def meta() -> dict:
    '''配置自检：确认 .env 真的被读到了。'''
    return {
        "chat_model": settings.llm_model,
        "embedding_model": settings.embedding_model,
        "base_url": settings.llm_base_url,
        "api_key_configured": settings.has_api_key,   # 布尔值，不是 key 本身
    }

if __name__ == "__main__":
    import uvicorn
    uvicorn.run("main:app", host="127.0.0.1", port=8000, reload=True)
