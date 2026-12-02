'''文档入库接口：一条 HTTP 请求走完和 CLI 完全相同的七站点。'''

from __future__ import annotations

import sys
import tempfile
from functools import lru_cache
from pathlib import Path

ROOT_DIR = Path(__file__).resolve().parents[3]
if str(ROOT_DIR) not in sys.path:
    sys.path.insert(0, str(ROOT_DIR))

from fastapi import (APIRouter, Depends, FastAPI, File, Form, HTTPException,
                     UploadFile)

from app.application.ingest_document import IngestDocument, IngestResult
from app.infrastructure.chroma_store import KBS, ChromaStore
from app.infrastructure.parsing import get_parser
from app.infrastructure.siliconflow_embedding import SiliconflowEmbedding
from app.infrastructure.sqlite_meta import SqliteDocumentRepository
from app.interface.api.auth import Identity, current_identity
from app.interface.api.ratelimit import upload_limit
from config.settings import get_settings

router = APIRouter(prefix="/api/v1/documents", tags=["documents"])

UPLOAD_EXTS = frozenset({".txt", ".md", ".markdown", ".jsonl", ".pdf"})
WRITE_DEPTS = frozenset({"all"})
BLOCK_BYTES = 1024 * 1024


@lru_cache
def get_ingestor() -> IngestDocument:
    '''装配四个实现，整个进程只装配一次。'''

    settings = get_settings()
    return IngestDocument(
        parser_factory=get_parser,
        embedder=SiliconflowEmbedding(),
        store=ChromaStore(settings.chroma_dir),
        repo=SqliteDocumentRepository(settings.meta_db_path),
        archive_dir=settings.uploads_dir,
    )


def safe_filename(name: str) -> str:
    '''只留最后一段名字，反斜杠也当分隔符，防止跨平台路径拼接。'''

    text = (name or "").replace("\\", "/").strip()
    return Path(text).name or "upload.bin"


def check_extension(filename: str) -> str:
    '''扩展名白名单：不在名单里落盘之前就拒。'''

    ext = Path(filename).suffix.lower()
    if ext not in UPLOAD_EXTS:
        raise HTTPException(
            status_code=415,
            detail=f"不支持 {ext or '(无扩展名)'}，仅支持 {sorted(UPLOAD_EXTS)}",
        )
    return ext


def save_upload(file: UploadFile, target: Path, limit_bytes: int) -> int:
    '''边写边计数，超限立刻 413，不把大文件完整落盘再检查。'''

    size = 0
    with target.open("wb") as out:
        while True:
            block = file.file.read(BLOCK_BYTES)
            if not block:
                break
            size += len(block)
            if size > limit_bytes:
                raise HTTPException(
                    status_code=413,
                    detail=f"文件超过 {limit_bytes // 1024 // 1024} MB",
                )
            out.write(block)
    if size == 0:
        raise HTTPException(status_code=400, detail="文件是空的")
    return size


@router.post("")
def upload_document(
    file: UploadFile = File(...),
    kb: str = Form(...),
    identity: Identity = Depends(current_identity),
    _limit: None = Depends(upload_limit),
) -> IngestResult:
    '''收一个文件灌进知识库；写共享库要求全区域账号。'''

    if kb not in KBS:
        raise HTTPException(status_code=400,
                            detail=f"未知知识库 {kb}，可选 {list(KBS)}")
    if identity.dept not in WRITE_DEPTS:
        raise HTTPException(status_code=403,
                            detail=f"部门 {identity.dept} 无写入权限，需要 all")
    settings = get_settings()
    filename = safe_filename(file.filename or "")
    check_extension(filename)
    with tempfile.TemporaryDirectory() as tmp:
        staged = Path(tmp) / filename
        save_upload(file, staged, settings.max_upload_mb * 1024 * 1024)
        return get_ingestor().execute(staged, kb)


def create_app() -> FastAPI:
    '''建一个只挂本路由的应用，供单独调试时使用。'''

    app = FastAPI(title="DataPilot 文档入库", version="0.1.0")
    app.include_router(router)
    return app


def main() -> None:
    '''直接运行本文件时启动服务，改代码自动重启。'''

    import uvicorn

    uvicorn.run(
        "app.interface.api.document_router:create_app",
        factory=True,
        host="127.0.0.1",
        port=8000,
        reload=True,
    )
