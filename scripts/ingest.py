'''知识库灌入的命令行入口，也是整个项目唯一的装配点。

    python scripts/ingest.py
    python scripts/ingest.py --kb schema
    python scripts/ingest.py --kb docs --file D:/资料/季度报告.pdf

四个实现（解析器、embedding、向量库、元数据仓储）在这里被 new 出来，
塞进 IngestDocument。application 层不认识它们，只认识它们背后的端口。
'''

from __future__ import annotations

import argparse
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

from app.application.ingest_document import IngestDocument, IngestResult
from app.infrastructure.chroma_store import KBS, ChromaStore
from app.infrastructure.parsing import get_parser
from app.infrastructure.siliconflow_embedding import SiliconflowEmbedding
from app.infrastructure.sqlite_meta import SqliteDocumentRepository
from config.settings import BASE_DIR, get_settings

KNOWLEDGE_DIR = BASE_DIR / "knowledge"


def _build_ingestor() -> IngestDocument:
    '''装配用例：把四个基础设施实现和解析器工厂一起塞进去。'''

    settings = get_settings()
    return IngestDocument(
        parser_factory=get_parser,
        embedder=SiliconflowEmbedding(),
        store=ChromaStore(settings.chroma_dir),
        repo=SqliteDocumentRepository(settings.meta_db_path),
        archive_dir=settings.uploads_dir,
    )


def _parse_args(argv: list[str] | None = None) -> argparse.Namespace:
    '''解析命令行参数，不给 --kb 就是全量灌库。'''

    parser = argparse.ArgumentParser(description="把文件切块、向量化，写进向量库")
    parser.add_argument("--kb", choices=KBS, help="只处理某一个知识库")
    parser.add_argument("--file", type=Path, help="处理指定文件，必须同时给 --kb")
    return parser.parse_args(argv)


def _targets(kb: str | None, explicit: Path | None) -> list[tuple[Path, str]]:
    '''把参数翻译成要处理的文件清单，每项是（路径，知识库）。'''

    if explicit is not None:
        if kb is None:
            raise SystemExit("--file 必须同时指定 --kb，否则不知道灌进哪个库")
        if not explicit.is_file():
            raise SystemExit(f"文件不存在: {explicit}")
        return [(explicit, kb)]

    if not KNOWLEDGE_DIR.is_dir():
        raise SystemExit(f"知识库目录不存在: {KNOWLEDGE_DIR}")

    pairs: list[tuple[Path, str]] = []
    for path in sorted(KNOWLEDGE_DIR.iterdir()):
        if not path.is_file() or path.stem not in KBS:
            continue
        if kb is not None and path.stem != kb:
            continue
        pairs.append((path, path.stem))
    return pairs


def _report(result: IngestResult) -> None:
    '''打印一份文件的处理结果，失败时把原因一起带出来。'''

    tail = result.error if result.status != "indexed" else ""
    print(
        f"{result.status:8}{result.filename:24}"
        f"{result.chunk_count:>4} 块  {result.chars:>6} 字  "
        f"{result.elapsed:>5.1f}s  {result.kb:8}{tail}"
    )


def main(argv: list[str] | None = None) -> int:
    '''串起参数、文件清单、装配和逐份处理，返回进程退出码。'''

    args = _parse_args(argv)
    pairs = _targets(args.kb, args.file)
    if not pairs:
        print(f"没有找到可处理的文件，{KNOWLEDGE_DIR} 下需要有与库名同名的文件")
        return 1

    ingestor = _build_ingestor()
    failed = 0
    for path, kb in pairs:
        result = ingestor.execute(path, kb)
        _report(result)
        failed += result.status != "indexed"

    print(f"\n共 {len(pairs)} 个文件，成功 {len(pairs) - failed}，失败 {failed}")
    return 0 if failed == 0 else 1


if __name__ == "__main__":
    sys.exit(main())
