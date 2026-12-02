'''安全四件的单元测试：token 哈希、文件名与扩展名、流式大小、限流窗口。'''

from __future__ import annotations

import io
from types import SimpleNamespace

import pytest
from fastapi import HTTPException

from app.interface.api.auth import (Identity, hash_token, parse_tokens,
                                    resolve_identity)
from app.interface.api.document_router import (check_extension, safe_filename,
                                               save_upload)
from app.interface.api.ratelimit import SlidingWindowLimiter


class FakeClock:
    '''可推进的假时钟，测限流不用真等 60 秒。'''

    def __init__(self) -> None:
        self.now = 1000.0

    def __call__(self) -> float:
        return self.now

    def tick(self, seconds: float) -> None:
        self.now += seconds


def _fake_file(payload: bytes) -> SimpleNamespace:
    '''save_upload 只用到 .file.read，给个带 BytesIO 的假对象就够。'''

    return SimpleNamespace(file=io.BytesIO(payload))


def test_hash_token_is_stable_and_hex():
    '''同一明文永远同一哈希，且是 64 位小写十六进制。'''

    assert hash_token("abc") == hash_token("abc")
    assert len(hash_token("abc")) == 64
    assert hash_token("abc") != hash_token("abd")


def test_parse_tokens_hashes_plain_entry():
    '''明文条目进表时自动转哈希，表里不出现明文。'''

    tokens = parse_tokens("dev-east:1001:east")

    assert "dev-east" not in tokens
    assert hash_token("dev-east") in tokens
    assert tokens[hash_token("dev-east")].dept == "east"


def test_parse_tokens_keeps_hashed_entry():
    '''已经是哈希的条目原样保留，不二次哈希。'''

    raw = f"{hash_token('k')}:1002:north"

    tokens = parse_tokens(raw)

    assert hash_token("k") in tokens
    assert hash_token(hash_token("k")) not in tokens


def test_parse_tokens_skips_bad_entries():
    '''字段数不对、部门不认识的条目全部跳过，不污染结果。'''

    tokens = parse_tokens("a:1:east, b:2, c:3:火星, ,d:4:south")

    assert len(tokens) == 2
    assert {item.dept for item in tokens.values()} == {"east", "south"}


def test_resolve_identity_accepts_plain_config():
    '''老配置（明文）与新配置（哈希）用同一个请求 token 都能登进来。'''

    for raw in ("dev-east:1001:east", f"{hash_token('dev-east')}:1001:east"):
        identity = resolve_identity("Bearer dev-east", parse_tokens(raw))
        assert identity == Identity(employee_id="1001", dept="east")


def test_resolve_identity_rejects_bad_scheme_and_unknown():
    '''不是 Bearer、token 不认识，都必须是 401。'''

    tokens = parse_tokens("dev-east:1001:east")

    for header in ("", "Basic dev-east", "Bearer nope", "Bearer "):
        with pytest.raises(HTTPException) as exc:
            resolve_identity(header, tokens)
        assert exc.value.status_code == 401


def test_safe_filename_strips_both_separators():
    '''Unix 与 Windows 分隔符都要砍掉，不能留路径。'''

    assert safe_filename("../../etc/passwd") == "passwd"
    assert safe_filename(r"C:\Users\x\制度.pdf") == "制度.pdf"
    assert safe_filename("") == "upload.bin"


def test_check_extension_allow_and_block():
    '''白名单内的放行，白名单外一律 415。'''

    assert check_extension("制度.pdf") == ".pdf"
    assert check_extension("README.MD") == ".md"

    with pytest.raises(HTTPException) as exc:
        check_extension("payload.exe")
    assert exc.value.status_code == 415


def test_save_upload_writes_bytes():
    '''正常文件按字节落盘，返回实际大小。'''

    import tempfile
    from pathlib import Path

    with tempfile.TemporaryDirectory() as tmp:
        target = Path(tmp) / "a.txt"
        size = save_upload(_fake_file(b"hello"), target, 1024)
        assert size == 5
        assert target.read_bytes() == b"hello"


def test_save_upload_rejects_oversize():
    '''超过上限立刻 413，不必等整个文件写完。'''

    import tempfile
    from pathlib import Path

    with tempfile.TemporaryDirectory() as tmp:
        with pytest.raises(HTTPException) as exc:
            save_upload(_fake_file(b"a" * 5000), Path(tmp) / "big.txt", 1024)
        assert exc.value.status_code == 413


def test_save_upload_rejects_empty():
    '''空文件 400，不让空文档进库。'''

    import tempfile
    from pathlib import Path

    with tempfile.TemporaryDirectory() as tmp:
        with pytest.raises(HTTPException) as exc:
            save_upload(_fake_file(b""), Path(tmp) / "e.txt", 1024)
        assert exc.value.status_code == 400


def test_limiter_allows_up_to_limit():
    '''额度之内全部放行，check 返回 0。'''

    limiter = SlidingWindowLimiter(per_minute=3, per_day=10, clock=FakeClock())

    assert [limiter.check("u1") for _ in range(3)] == [0, 0, 0]


def test_limiter_blocks_and_reports_wait():
    '''超一分钟额度返回正数秒数，且建议值至少 1。'''

    clock = FakeClock()
    limiter = SlidingWindowLimiter(per_minute=2, per_day=10, clock=clock)

    limiter.check("u1")
    limiter.check("u1")
    wait = limiter.check("u1")

    assert wait >= 1


def test_limiter_window_slides():
    '''过了 60 秒旧的记录作废，额度恢复。'''

    clock = FakeClock()
    limiter = SlidingWindowLimiter(per_minute=1, per_day=10, clock=clock)

    assert limiter.check("u1") == 0
    assert limiter.check("u1") > 0
    clock.tick(61)
    assert limiter.check("u1") == 0


def test_limiter_day_cap_beats_minute_cap():
    '''日额度用完后，即使刚过一分钟窗口也照样拒。'''

    clock = FakeClock()
    limiter = SlidingWindowLimiter(per_minute=1, per_day=2, clock=clock)

    assert limiter.check("u1") == 0
    clock.tick(61)
    assert limiter.check("u1") == 0
    clock.tick(61)
    assert limiter.check("u1") > 0


def test_limiter_isolates_keys():
    '''一个人的额度用光不影响别人。'''

    limiter = SlidingWindowLimiter(per_minute=1, per_day=10, clock=FakeClock())

    assert limiter.check("u1") == 0
    assert limiter.check("u1") > 0
    assert limiter.check("u2") == 0


def test_resolve_identity_rejects_hash_as_bearer():
    '''配置里的哈希串不能直接当口令，否则哈希化等于没做。'''

    tokens = parse_tokens("dev-east:1001:east")
    digest = hash_token("dev-east")

    with pytest.raises(HTTPException) as exc:
        resolve_identity(f"Bearer {digest}", tokens)
    assert exc.value.status_code == 401


def test_security_headers_on_every_response():
    '''普通业务响应也要带三条安全头。'''

    from fastapi.testclient import TestClient

    import main

    resp = TestClient(main.app).get("/health")

    assert resp.headers["x-content-type-options"] == "nosniff"
    assert resp.headers["x-frame-options"] == "DENY"
    assert resp.headers["referrer-policy"] == "no-referrer"


def test_is_prod_recognizes_both_spellings():
    '''prod / PRODUCTION 都算生产，dev / staging 不算。'''

    from main import is_prod

    assert is_prod("prod") and is_prod("PRODUCTION") and is_prod("  Prod ")
    assert not is_prod("dev") and not is_prod("staging")
