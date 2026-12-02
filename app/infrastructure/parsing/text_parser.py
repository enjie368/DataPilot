'''txt / md 解析：唯一要处理的是编码。'''

from __future__ import annotations

from pathlib import Path

from app.infrastructure.parsing.base import BaseParser

# Windows 记事本默认存 GBK，直接按 utf-8 读会 UnicodeDecodeError
# utf-8-sig 放最前：带 BOM 的文件用 utf-8 读会在正文首部留一个 \ufeff
ENCODINGS = ("utf-8-sig", "utf-8", "gbk")


class TextParser(BaseParser):
    extensions = (".txt", ".md",".markdown", ".jsonl")

    def _parse(self, path: Path) -> str:
        '''按 utf-8-sig → utf-8 → gbk 依次试解码，全失败则抛 ValueError。'''
        raw = path.read_bytes()
        for enc in ENCODINGS:
            try:
                return raw.decode(enc)
            except UnicodeDecodeError:
                continue
        raise ValueError(f"无法识别文件编码，已尝试 {ENCODINGS}")
