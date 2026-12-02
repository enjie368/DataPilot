'''解析器门面：调用方只记一条路径。

    from app.infrastructure.parsing import get_parser

加一种格式 = 写个 BaseParser 子类 + 在 _PARSERS 里加一项，get_parser 不用改。
'''

from __future__ import annotations

from app.infrastructure.parsing.base import BaseParser, ParseError, UnsupportedFormat
from app.infrastructure.parsing.pdf_parser import PdfParser
from app.infrastructure.parsing.text_parser import TextParser

_PARSERS: tuple[BaseParser, ...] = (TextParser(), PdfParser())

# 扩展名 -> 解析器实例，import 期建好一次，之后只查表
_REGISTRY: dict[str, BaseParser] = {
    ext: parser for parser in _PARSERS for ext in parser.extensions
}


def get_parser(ext: str) -> BaseParser:
    '''按扩展名取解析器，不区分大小写。ext 带不带点都行。'''
    key = ext.lower() if ext.startswith(".") else "." + ext.lower()
    try:
        return _REGISTRY[key]
    except KeyError:
        supported = ", ".join(sorted(_REGISTRY))
        raise UnsupportedFormat(f"不支持的文件格式 {ext}，仅支持: {supported}") from None


__all__ = ["BaseParser", "ParseError", "UnsupportedFormat", "get_parser"]
