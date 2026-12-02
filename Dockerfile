FROM python:3.13-slim

ENV PYTHONDONTWRITEBYTECODE=1 \
    PYTHONUNBUFFERED=1 \
    PIP_NO_CACHE_DIR=1

WORKDIR /app

# chromadb 的依赖里可能有需要编译的包，slim 镜像不带 gcc
RUN apt-get update \
 && apt-get install -y --no-install-recommends build-essential \
 && rm -rf /var/lib/apt/lists/*

# 先只拷依赖清单，改代码不会让这一层缓存失效
COPY requirements.txt .
RUN pip install --no-cache-dir -r requirements.txt

COPY . .

# data/ 被 .dockerignore 排除，这里建出来并交给非 root 用户
RUN useradd -m -u 1000 appuser \
 && mkdir -p /app/data/chroma /app/data/uploads \
 && chown -R appuser:appuser /app
USER appuser

EXPOSE 8000

# slim 镜像没有 curl，用 Python 自己发请求
HEALTHCHECK --interval=30s --timeout=5s --start-period=20s --retries=3 \
  CMD python -c "import urllib.request,sys; sys.exit(0 if urllib.request.urlopen('http://127.0.0.1:8000/health', timeout=3).status==200 else 1)"

# 单 worker：会话记忆和 lru_cache 单例都在进程内，多 worker 会串会话
CMD ["uvicorn", "main:app", "--host", "0.0.0.0", "--port", "8000"]
