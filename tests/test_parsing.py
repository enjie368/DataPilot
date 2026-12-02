'''解析器验收：零网络、零二进制测试文件，PDF 现造。'''

from __future__ import annotations

import pytest

from app.infrastructure.parsing import ParseError, UnsupportedFormat, get_parser
from app.infrastructure.parsing.pdf_parser import PdfParser


def _write_pdf(path, text: str) -> None:
    '''手造一个单页 PDF，避免往仓库里塞二进制文件。'''
    objs = [
        b"<< /Type /Catalog /Pages 2 0 R >>",
        b"<< /Type /Pages /Kids [3 0 R] /Count 1 >>",
        b"<< /Type /Page /Parent 2 0 R /MediaBox [0 0 300 200] "
        b"/Resources << /Font << /F1 4 0 R >> >> /Contents 5 0 R >>",
        b"<< /Type /Font /Subtype /Type1 /BaseFont /Helvetica >>",
    ]
    stream = b"BT /F1 18 Tf 20 100 Td (" + text.encode("ascii") + b") Tj ET"
    objs.append(b"<< /Length " + str(len(stream)).encode() + b" >>\nstream\n"
                + stream + b"\nendstream")

    out = bytearray(b"%PDF-1.4\n")
    offsets = []
    for i, o in enumerate(objs, start=1):
        offsets.append(len(out))
        out += str(i).encode() + b" 0 obj\n" + o + b"\nendobj\n"
    xref = len(out)
    out += b"xref\n0 " + str(len(objs) + 1).encode() + b"\n0000000000 65535 f \n"
    for off in offsets:
        out += ("%010d 00000 n \n" % off).encode()
    out += (b"trailer\n<< /Size " + str(len(objs) + 1).encode()
            + b" /Root 1 0 R >>\nstartxref\n" + str(xref).encode() + b"\n%%EOF")
    path.write_bytes(bytes(out))


def test_text_parser_md(tmp_path):
    '''Markdown 走文本解析器，正文原样取回。'''
    f = tmp_path / "a.md"
    f.write_text("# 订单\n华东区手机 GMV 下滑。", encoding="utf-8")
    assert "华东区手机" in get_parser(".md").parse(f)


def test_text_parser_gbk(tmp_path):
    '''GBK 编码的 txt 也能解，不抛 UnicodeDecodeError。'''
    f = tmp_path / "b.txt"
    f.write_bytes("销售额环比下降".encode("gbk"))
    assert "环比下降" in get_parser(".txt").parse(f)


def test_text_parser_bom(tmp_path):
    '''带 BOM 的 UTF-8 文件，返回的第一句不带 BOM 残留。'''
    f = tmp_path / "c.txt"
    f.write_bytes("\ufeff带 BOM 的文本".encode("utf-8"))
    assert get_parser(".txt").parse(f).startswith("带 BOM")


def test_pdf_parser(tmp_path):
    '''PDF 用现造的文件解析，正文能抽出来。'''
    f = tmp_path / "d.pdf"
    _write_pdf(f, "Hello DataPilot")
    assert "DataPilot" in get_parser(".pdf").parse(f)


def test_get_parser_case_and_unsupported():
    '''扩展名大小写、带不带点都认；不支持的格式报 UnsupportedFormat。'''
    assert isinstance(get_parser(".PDF"), PdfParser)
    assert isinstance(get_parser("PDF"), PdfParser)
    with pytest.raises(UnsupportedFormat):
        get_parser(".docx")


def test_empty_file(tmp_path):
    '''只有空白字符的文件按空文件处理，报 ParseError。'''
    f = tmp_path / "e.txt"
    f.write_text("   \n\n  ", encoding="utf-8")
    with pytest.raises(ParseError):
        get_parser(".txt").parse(f)


def test_missing_file(tmp_path):
    '''文件不存在时报 ParseError，而不是裸的 FileNotFoundError。'''
    with pytest.raises(ParseError):
        get_parser(".txt").parse(tmp_path / "nope.txt")
