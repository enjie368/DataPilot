'''PDF 解析：pypdf 延迟导入，没装时不影响 txt/md 用。'''

from __future__ import annotations

from pathlib import Path

from app.infrastructure.parsing.base import BaseParser, ParseError


class PdfParser(BaseParser):
    extensions = (".pdf",)

    def _parse(self, path: Path) -> str:
        '''逐页抠文字，空页跳过，页与页之间用空行隔开。'''
        from pypdf import PdfReader   # 延迟导入：pypdf 缺失只影响 PDF，不会拖垮整个包

        reader = PdfReader(str(path))
        # 有的 PDF 有权限密码但空密码可解，先试空密码再判死
        if reader.is_encrypted and not reader.decrypt(""):
            raise ParseError(f"PDF 已加密，无法解析: {path.name}")

        pages = [(page.extract_text() or "").strip() for page in reader.pages]
        return "\n\n".join(p for p in pages if p)
