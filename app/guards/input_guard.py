"""Layer 4: input guards. Cheap checks before any tokens are spent.

Note what is NOT here: keyword blocklists like "DROP" or "ignore instructions".
Those false-positive on legitimate text and are trivially bypassed; the real
protection is downstream (validator + DB). This layer is about abuse and cost.
"""
from __future__ import annotations

import threading
import time
import unicodedata
from collections import defaultdict, deque
from dataclasses import dataclass


@dataclass
class InputCheck:
    ok: bool
    question: str
    reason: str | None = None


class RateLimiter:
    """Sliding-window limiter per session id (in-memory; use Redis in production)."""

    def __init__(self, per_minute: int):
        self.per_minute = per_minute
        self._hits: dict[str, deque] = defaultdict(deque)
        self._lock = threading.Lock()

    def allow(self, key: str) -> bool:
        now = time.monotonic()
        with self._lock:
            q = self._hits[key]
            while q and now - q[0] > 60:
                q.popleft()
            if len(q) >= self.per_minute:
                return False
            q.append(now)
            return True


class InputGuard:
    def __init__(self, max_chars: int, per_minute: int):
        self.max_chars = max_chars
        self.limiter = RateLimiter(per_minute)

    @staticmethod
    def normalize(text: str) -> str:
        # NFKC folds look-alike characters; drop control / format chars (zero-width etc.).
        text = unicodedata.normalize("NFKC", text or "")
        text = "".join(ch for ch in text if ch in "\n\t" or unicodedata.category(ch)[0] != "C")
        return " ".join(text.split())

    def check(self, question: str, session_id: str = "anon") -> InputCheck:
        q = self.normalize(question)
        if not q:
            return InputCheck(False, q, "empty question")
        if len(q) > self.max_chars:
            return InputCheck(False, q, f"question too long ({len(q)} > {self.max_chars} characters)")
        if not self.limiter.allow(session_id):
            return InputCheck(False, q, f"rate limit exceeded ({self.limiter.per_minute} questions/minute)")
        return InputCheck(True, q)
