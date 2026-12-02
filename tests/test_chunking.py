'''切片器验收：句子边界、表格行完整、重叠生效、参数边界。'''

from __future__ import annotations

import pytest

from app.application.chunking import split_text

LONG = "".join(f"第{i}句华东区手机 GMV 环比下滑明显。" for i in range(60))


def test_short_text_untouched():
    '''不足一块的短文原样返回，不切也不加工。'''
    text = "华东区 10 月手机 GMV 环比 -66.7%。"
    assert split_text(text) == [text]


def test_respect_max_chars():
    '''切完之后每一块的长度都不超过 max_chars。'''
    chunks = split_text(LONG, max_chars=200, overlap=50)
    assert len(chunks) > 1
    assert max(len(c) for c in chunks) <= 200


def test_sentence_not_broken():
    '''每块都以句号收尾，不出现半句话。'''
    for chunk in split_text(LONG, max_chars=200, overlap=50):
        assert chunk.endswith("。"), chunk[-20:]


def test_table_rows_intact():
    '''表格块首尾都是竖线，行不被腰斩。'''
    rows = "| 字段 | 类型 |\n| --- | --- |\n" + "".join(
        f"| col_{i} | varchar(20) |\n" for i in range(40))
    for chunk in split_text(rows, max_chars=300, overlap=60):
        lines = chunk.split("\n")
        assert lines[0].startswith("|")
        assert lines[-1].endswith("|")


def test_overlap_between_neighbors():
    '''相邻两块确实带重叠，后块开头能在前块里找到。'''
    chunks = split_text(LONG, max_chars=200, overlap=50)
    for prev, nxt in zip(chunks, chunks[1:]):
        assert nxt[:10] in prev


def test_hard_cut_when_no_punctuation():
    '''通篇没标点时只能硬切，每块仍不超上限。'''
    text = "".join(f"{i:04d}" for i in range(400))
    chunks = split_text(text, max_chars=500, overlap=100)
    assert len(chunks) >= 4
    assert all(len(c) <= 500 for c in chunks)


@pytest.mark.parametrize("text", ["", "   \n\n  "])
def test_empty_text(text):
    '''空串和纯空白都返回空列表。'''
    assert split_text(text) == []


@pytest.mark.parametrize("max_chars,overlap", [(100, 100), (100, 120), (0, 0), (100, -1)])
def test_invalid_params(max_chars, overlap):
    '''overlap 不小于 max_chars 等非法参数直接抛 ValueError。'''
    with pytest.raises(ValueError):
        split_text("abc", max_chars=max_chars, overlap=overlap)
