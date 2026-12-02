'''HTTP 身份的契约测试：token 解析、401 边界、dept 只从 token 来。'''

from __future__ import annotations

import pytest
from fastapi import HTTPException

from app.interface.api.auth import (TOKEN_ENV, Identity, current_identity,
                                    hash_token, load_tokens, parse_tokens,
                                    resolve_identity)


RAW = "tok_east:1001:east,tok_north:1002:north,tok_bad"


def test_parse_tokens_maps_three_fields():
    '''token:工号:部门 三段齐全时解析成不可变身份。'''

    tokens = parse_tokens("tok_east:1001:east")
    assert tokens[hash_token("tok_east")] == Identity(employee_id="1001", dept="east")


def test_parse_tokens_skips_malformed():
    '''缺段的条目跳过，不影响同串里的其它条目。'''

    tokens = parse_tokens(RAW)
    assert set(tokens) == {hash_token("tok_east"), hash_token("tok_north")}


def test_parse_tokens_rejects_unknown_dept():
    '''部门不在白名单时丢弃，配错也不会拿到数据。'''

    assert parse_tokens("tok_x:1003:mars") == {}


def test_parse_tokens_empty():
    '''空串解析成空表，不抛异常。'''

    assert parse_tokens("") == {}


def test_parse_tokens_lowercases_dept():
    '''配置写大写也认，内部统一小写。'''

    assert parse_tokens("tok:1:EAST")[hash_token("tok")].dept == "east"


def test_parse_tokens_empty_dept_field():
    '''部门字段为空同样丢弃，不能变成空 scope。'''

    assert parse_tokens("tok:1:") == {}


def test_load_tokens_reads_env(monkeypatch):
    '''token 表每次从环境变量重新读，改配置不用重启。'''

    monkeypatch.setenv(TOKEN_ENV, "tok_east:1001:east")
    assert load_tokens()[hash_token("tok_east")].dept == "east"


def test_load_tokens_missing_env(monkeypatch):
    '''没配环境变量时是空表，所有请求都会被拒。'''

    monkeypatch.delenv(TOKEN_ENV, raising=False)
    assert load_tokens() == {}


def test_resolve_identity_ok():
    '''带对 token 就换回身份。'''

    tokens = parse_tokens("tok_east:1001:east")
    assert resolve_identity("Bearer tok_east", tokens).dept == "east"


def test_resolve_identity_scheme_case_insensitive():
    '''Bearer 的大小写不影响识别。'''

    tokens = parse_tokens("tok_east:1001:east")
    assert resolve_identity("bearer tok_east", tokens).dept == "east"


def test_resolve_identity_missing_header():
    '''没有 Authorization 头直接 401。'''

    with pytest.raises(HTTPException) as exc:
        resolve_identity("", {})
    assert exc.value.status_code == 401


def test_resolve_identity_wrong_scheme():
    '''不是 Bearer 方案也拒绝，不接受裸 token。'''

    with pytest.raises(HTTPException) as exc:
        resolve_identity("Basic dG9r", parse_tokens("tok_east:1001:east"))
    assert exc.value.status_code == 401


def test_resolve_identity_unknown_token():
    '''token 不在表里返回 401，绝不回落成匿名或全量。'''

    with pytest.raises(HTTPException) as exc:
        resolve_identity("Bearer nope", parse_tokens("tok_east:1001:east"))
    assert exc.value.status_code == 401


def test_current_identity_uses_env(monkeypatch):
    '''FastAPI 依赖从环境变量取 token 表，直接调用就能测。'''

    monkeypatch.setenv(TOKEN_ENV, "tok_east:1001:east")
    assert current_identity("Bearer tok_east").employee_id == "1001"

def test_parse_tokens_ignores_duplicate_token():
    '''同一 token 写两遍只保留第一条，不能让后者静默顶掉。'''

    tokens = parse_tokens("tok:1001:east,tok:1002:north")
    assert len(tokens) == 1
    assert tokens[hash_token("tok")].employee_id == "1001"
