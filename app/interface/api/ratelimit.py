'''进程内滑动窗口限流：单 worker 前提下的成本护栏。'''

from __future__ import annotations

import time
from collections import deque
from functools import lru_cache
from threading import Lock
from typing import Callable

from fastapi import Depends, HTTPException

from app.interface.api.auth import Identity, current_identity
from config.settings import get_settings

MINUTE = 60.0
DAY = 86400.0
MAX_KEYS = 512


class SlidingWindowLimiter:
    '''按 key 记命中时间，两档阈值：每分钟与每天。'''

    def __init__(self, per_minute: int, per_day: int,
                 clock: Callable[[], float] = time.monotonic) -> None:
        '''阈值与时钟都可注入，时钟可换是为了单测不真睡。'''

        self._per_minute = max(int(per_minute), 1)
        self._per_day = max(int(per_day), self._per_minute)
        self._clock = clock
        self._hits: dict[str, deque[float]] = {}
        self._lock = Lock()

    def check(self, key: str) -> int:
        '''放行返回 0；超限返回建议等待秒数，调用方据此返回 429。'''

        now = self._clock()
        with self._lock:
            hits = self._hits.get(key)
            if hits is None:
                hits = deque()
                self._hits[key] = hits
            self._expire(hits, now)
            if len(hits) >= self._per_day:
                return self._wait(hits[0] + DAY - now)
            recent = [stamp for stamp in hits if stamp > now - MINUTE]
            if len(recent) >= self._per_minute:
                return self._wait(recent[0] + MINUTE - now)
            hits.append(now)
            if len(self._hits) > MAX_KEYS:
                self._drop_idle(now)
            return 0

    def _expire(self, hits: deque[float], now: float) -> None:
        '''丢掉超过一天的记录，队列长度不会超过日配额。'''

        while hits and hits[0] <= now - DAY:
            hits.popleft()

    def _drop_idle(self, now: float) -> None:
        '''key 太多时清掉一天内没再来过的，防止内存随人数无限涨。'''

        for key in [k for k, v in self._hits.items()
                    if not v or v[-1] <= now - DAY]:
            del self._hits[key]

    @staticmethod
    def _wait(seconds: float) -> int:
        '''剩余时间取整并至少 1 秒，Retry-After 不接受 0。'''

        return max(int(seconds) + 1, 1)


@lru_cache
def get_ask_limiter() -> SlidingWindowLimiter:
    '''问数限流器：一次走多步，按分钟卡。'''

    settings = get_settings()
    return SlidingWindowLimiter(settings.rate_limit_per_minute,
                                settings.rate_limit_per_day)


@lru_cache
def get_upload_limiter() -> SlidingWindowLimiter:
    '''上传限流器：一次要跑 embedding，卡得紧一些。'''

    return SlidingWindowLimiter(per_minute=2, per_day=50)


def _guard(limiter: SlidingWindowLimiter, scope: str,
           identity: Identity) -> None:
    '''超限抛 429 并带 Retry-After，前端可以据此提示。'''

    wait = limiter.check(f"{scope}:{identity.employee_id}")
    if wait:
        raise HTTPException(status_code=429,
                            detail=f"请求过于频繁，请 {wait} 秒后再试",
                            headers={"Retry-After": str(wait)})


def ask_limit(identity: Identity = Depends(current_identity)) -> None:
    '''/ask 的限流依赖。'''

    _guard(get_ask_limiter(), "ask", identity)


def upload_limit(identity: Identity = Depends(current_identity)) -> None:
    '''/documents 的限流依赖。'''

    _guard(get_upload_limiter(), "upload", identity)
