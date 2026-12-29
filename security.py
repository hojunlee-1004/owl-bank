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


def admin_key_matches(provided: str | None) -> bool:
    expected = os.environ.get("ADMIN_KEY", "").strip()
    if not expected or not provided:
        return False
    left = provided.encode("utf-8")
    right = expected.encode("utf-8")
    if len(left) != len(right):
        return False
    return hmac.compare_digest(left, right)


def require_admin(provided: str | None = Depends(admin_key_header)) -> None:
    expected = os.environ.get("ADMIN_KEY", "").strip()
    if not expected:
        raise BankError("운영자 기능이 꺼져 있습니다.", 403)
    if not admin_key_matches(provided):
        raise BankError("운영자 키가 올바르지 않습니다.", 401)


class AdminLockout:
    """운영자 키를 5번 틀린 IP를 10분 동안 막습니다."""

    def __init__(self, limit: int = 5, block_seconds: int = 600, clock=time.monotonic):
        self.limit = limit
        self.block_seconds = block_seconds
        self.clock = clock
        self._failures: dict[str, int] = {}
        self._blocked_until: dict[str, float] = {}
        self._lock = threading.Lock()

    def check(self, ip: str) -> None:
        with self._lock:
            until = self._blocked_until.get(ip)
            if until is None:
                return
            remaining = until - self.clock()
            if remaining <= 0:
                self._blocked_until.pop(ip, None)
                self._failures.pop(ip, None)
                return
            minutes = max(1, math.ceil(remaining / 60))
            raise RateLimitError(
                f"운영자 키를 여러 번 틀려 {minutes}분 동안 접속이 제한됩니다.",
                max(1, math.ceil(remaining)),
            )

    def fail(self, ip: str) -> None:
        with self._lock:
            count = self._failures.get(ip, 0) + 1
            self._failures[ip] = count
            if count >= self.limit:
                self._blocked_until[ip] = self.clock() + self.block_seconds

    def succeed(self, ip: str) -> None:
        with self._lock:
            self._failures.pop(ip, None)
            self._blocked_until.pop(ip, None)
