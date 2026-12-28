"""요청 횟수 제한과 운영자 인증."""

import hmac
import math
import os
import threading
import time
from collections import deque

from fastapi import Depends, Request
from fastapi.security import APIKeyHeader

from bank import BankError

SIGNUP_LIMIT = 5
SIGNUP_WINDOW = 60 * 60
ACTION_LIMIT = 30
ACTION_WINDOW = 60


class RateLimitError(BankError):
    def __init__(self, message: str, retry_after: int):
        super().__init__(message, 429)
        self.retry_after = retry_after


class RateLimiter:
    """정해진 시간 안의 요청 횟수를 메모리에서 셉니다."""

    def __init__(self, limit: int, window: float, message: str, clock=time.monotonic):
        self.limit = limit
        self.window = window
        self.message = message
        self.clock = clock
        self._hits: dict[str, deque[float]] = {}
        self._lock = threading.Lock()
        self._last_sweep = clock()

    def _prune(self, key: str, now: float) -> deque[float]:
        hits = self._hits.setdefault(key, deque())
        while hits and now - hits[0] >= self.window:
            hits.popleft()
        return hits

    def _sweep(self, now: float) -> None:
        if now - self._last_sweep < self.window:
            return
        self._last_sweep = now
        for key in [k for k, v in self._hits.items() if not v or now - v[-1] >= self.window]:
            del self._hits[key]

    def hit(self, key: str) -> float:
        with self._lock:
            now = self.clock()
            self._sweep(now)
            hits = self._prune(key, now)
            if len(hits) >= self.limit:
                retry_after = max(1, math.ceil(self.window - (now - hits[0])))
                raise RateLimitError(f"{self.message} {retry_after}초 뒤에 다시 시도해 주세요.", retry_after)
            hits.append(now)
            return now

    def refund(self, key: str, stamp: float) -> None:
        """실패한 요청은 횟수에서 빼 줍니다."""
        with self._lock:
            hits = self._hits.get(key)
            if hits and stamp in hits:
                hits.remove(stamp)


def client_ip(request: Request) -> str:
    # Render는 실행 환경에 RENDER 변수를 넣어 줍니다.
    # Render 앞단의 Cloudflare가 붙여 주는 CF-Connecting-IP를 실제 접속 IP로 씁니다.
    if os.environ.get("RENDER"):
        forwarded = request.headers.get("cf-connecting-ip", "").strip()
        if forwarded:
            return forwarded
    return request.client.host if request.client else "unknown"


admin_key_header = APIKeyHeader(
    name="X-Admin-Key",
    scheme_name="AdminKey",
    auto_error=False,
    description="운영자 키 (ADMIN_KEY 환경변수)",
)


def require_admin(provided: str | None = Depends(admin_key_header)) -> None:
    expected = os.environ.get("ADMIN_KEY", "").strip()
    if not expected:
        raise BankError("운영자 기능이 꺼져 있습니다.", 403)
    if not provided or not hmac.compare_digest(provided.encode("utf-8"), expected.encode("utf-8")):
        raise BankError("운영자 키가 올바르지 않습니다.", 401)
