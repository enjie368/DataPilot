'''HTTP 身份：dept 只从 token 解析，绝不采信请求体。'''

from __future__ import annotations

import logging
import hashlib
import os
from dataclasses import dataclass

from fastapi import Header, HTTPException

from app.application.permissions import DEPT_REGIONS

logger = logging.getLogger(__name__)

TOKEN_ENV = "DATAPILOT_TOKENS"
HASH_HEX_LEN = 64
_HEX_CHARS = frozenset("0123456789abcdef")


@dataclass(frozen=True)
class Identity:
    '''已认证的提问人，只带工号和部门。'''

    employee_id: str
    dept: str


def hash_token(token: str) -> str:
    '''明文 token 转 sha256 十六进制串，配置里只存这个。'''

    return hashlib.sha256(token.encode("utf-8")).hexdigest()


def _looks_hashed(text: str) -> bool:
    '''64 位纯小写十六进制视为已哈希，其余按明文处理。'''

    return len(text) == HASH_HEX_LEN and all(ch in _HEX_CHARS for ch in text)


def parse_tokens(raw: str) -> dict[str, Identity]:
    '''解析 token:工号:部门 的逗号串，坏条目跳过并留日志。'''

    tokens: dict[str, Identity] = {}
    plain = 0
    for item in (raw or "").split(","):
        if not item.strip():
            continue
        parts = [part.strip() for part in item.split(":")]
        if len(parts) != 3 or not all(parts):
            logger.warning("skip malformed token entry")
            continue
        token, employee_id, dept = parts
        if dept.lower() not in DEPT_REGIONS:
            logger.warning("unknown dept in token entry: %s", dept)
            continue
        if _looks_hashed(token):
            key = token
        else:
            key = hash_token(token)
            plain += 1
        if key in tokens:
            logger.warning("duplicate token ignored: %s / %s", employee_id, dept)
            continue
        tokens[key] = Identity(employee_id=employee_id, dept=dept.lower())
    if plain:
        logger.warning("%d 条明文 token 已自动哈希，建议改用哈希值配置", plain)
    return tokens


def load_tokens() -> dict[str, Identity]:
    '''每次调用都读环境变量，改配置不用重启进程。'''

    return parse_tokens(os.getenv(TOKEN_ENV, ""))


def resolve_identity(authorization: str, tokens: dict[str, Identity]) -> Identity:
    '''把 Authorization 头换成身份，缺头或不认识都返回 401。'''

    scheme, _, token = (authorization or "").partition(" ")
    if scheme.lower() != "bearer" or not token.strip():
        raise HTTPException(status_code=401, detail="缺少 Bearer token")
    text = token.strip()
    identity = tokens.get(hash_token(text))
    if identity is None:
        raise HTTPException(status_code=401, detail="token 无效")
    return identity


def current_identity(authorization: str = Header(default="")) -> Identity:
    '''FastAPI 依赖：请求头进，身份出。'''

    return resolve_identity(authorization, load_tokens())
