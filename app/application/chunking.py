'''文本切片：把解析后的纯文本切成带重叠的片段，作为向量化单位。

两级切分：
  1. 行不超长时整行是一个原子 —— 表格行、列表项绝不被拦腰切开
  2. 行超长时降到句子，句子仍超长才硬切（唯一会破坏语义的降级）

重叠按"完整原子"回退，所以不会切出半句话。
硬切产生的原子本身就有 max_chars 长，回退会撑破块，因此硬切边界处不给重叠。
'''

from __future__ import annotations

import re
from typing import Iterator
import json

DEFAULT_MAX_CHARS = 500
DEFAULT_OVERLAP = 100

_BLANKLINE = re.compile(r"\n{3,}")
# 中文/全角句末：切在这个标点之后
_CJK_SENT = re.compile(r"[^。！？；!?;]+[。！？；!?;]?")
# 英文句末：只认 ". " 这种后接空白的，避免把 3.14、e.g. 切断
_LATIN_SENT = re.compile(r"(?<=[.!?])(?=\s)")


def _normalize(text: str) -> str:
    '''统一换行符、去掉行尾空白、把连续空行压成一个空行。'''
    text = text.replace("\r\n", "\n").replace("\r", "\n").replace("\t", " ")
    text = "\n".join(line.rstrip() for line in text.split("\n"))
    return _BLANKLINE.sub("\n\n", text).strip()


def _iter_sentences(body: str) -> Iterator[str]:
    '''把一段文字逐个吐成句子，句末标点跟着前一句一起吐出。'''
    for part in _CJK_SENT.findall(body):
        for piece in _LATIN_SENT.split(part):
            if piece:
                yield piece


def _split_long_line(line: str, max_chars: int) -> list[str]:
    '''超长行拆成句子级原子，末尾那个原子保留换行。'''
    tail = "\n" if line.endswith("\n") else ""
    atoms: list[str] = []
    for sent in _iter_sentences(line.rstrip("\n")):
        while len(sent) > max_chars:
            atoms.append(sent[:max_chars])
            sent = sent[max_chars:]
        if sent:
            atoms.append(sent)
    if atoms:
        atoms[-1] += tail
    return atoms


def _to_atoms(text: str, max_chars: int) -> list[str]:
    '''按行切成原子：短行整行算一个原子，超长行换成句子级原子。'''
    atoms: list[str] = []
    for line in text.splitlines(keepends=True):
        if len(line) > max_chars:
            atoms.extend(_split_long_line(line, max_chars))
        else:
            atoms.append(line)
    return atoms


def _postprocess(chunks: list[str], max_chars: int) -> list[str]:
    '''去空块、去完全重复的块，末尾过短的块并回上一块。'''
    out: list[str] = []
    seen: set[str] = set()
    for chunk in chunks:
        chunk = chunk.strip()
        if not chunk:
            continue
        # 页眉、表头、重复段落这类内容不该在向量库里占多份，空白差异不算不同
        key = " ".join(chunk.split())
        if key in seen:
            continue
        seen.add(key)
        out.append(chunk)

    # 尾块太短就并回上一块：几十字的块语义太稀，召回时只是噪声
    if len(out) >= 2 and len(out[-1]) < max_chars // 5:
        out[-2] = out[-2] + "\n" + out[-1]
        out.pop()
    return out


def split_text(
    text: str,
    max_chars: int = DEFAULT_MAX_CHARS,
    overlap: int = DEFAULT_OVERLAP,
) -> list[str]:
    '''把纯文本切成若干片段，相邻片段尾部重叠约 overlap 个字符。'''
    if max_chars <= 0:
        raise ValueError("max_chars 必须大于 0")
    if overlap < 0:
        raise ValueError("overlap 不能为负数")
    if overlap >= max_chars:
        raise ValueError("overlap 必须小于 max_chars")

    text = _normalize(text)
    if not text:
        return []

    buf: list[str] = []
    size = 0
    chunks: list[str] = []

    for atom in _to_atoms(text, max_chars):
        if buf and size + len(atom) > max_chars:
            chunks.append("".join(buf))
            keep: list[str] = []
            keep_len = 0
            # 回退完整原子做重叠，封顶半块，避免整块都是重复内容
            for prev in reversed(buf):
                if keep_len >= overlap or keep_len + len(prev) > max_chars // 2:
                    break
                keep.insert(0, prev)
                keep_len += len(prev)
            buf, size = keep, keep_len
        buf.append(atom)
        size += len(atom)

    if buf:
        chunks.append("".join(buf))
    return _postprocess(chunks, max_chars)

def split_jsonl(text: str) -> list[str]:
    '''一行一块，不改写内容；某行不是合法 JSON 就报错，不让坏数据进库。'''
    blocks: list[str] = []
    for lineno, line in enumerate(text.splitlines(), 1):
        line = line.strip()
        if not line:
            continue
        try:
            json.loads(line)
        except json.JSONDecodeError as exc:
            raise ValueError(f"第 {lineno} 行不是合法 JSON: {exc}") from exc
        blocks.append(line)
    return blocks

