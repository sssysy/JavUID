from __future__ import annotations

import time
from typing import Generic, TypeVar
from collections import OrderedDict
from collections.abc import Callable

T = TypeVar("T")


class TimedLoginCache(Generic[T]):
    """有界单调时钟 TTL 缓存，用于隔离临时 WebApp 登录会话并防内存膨胀。"""

    def __init__(self, *, timeout: float = 180.0, maxsize: int = 64) -> None:
        self._timeout = max(1.0, timeout)
        self._maxsize = max(1, maxsize)
        self._items: OrderedDict[str, tuple[T, float]] = OrderedDict()

    def _prune_expired(self, now: float) -> None:
        expired_keys = [k for k, (_, exp) in self._items.items() if exp <= now]
        for key in expired_keys:
            del self._items[key]

    def set(self, key: str, value: T, *, ttl: float | None = None) -> None:
        now = time.monotonic()
        self._prune_expired(now)
        effective_ttl = self._timeout if ttl is None else max(1.0, ttl)
        if key in self._items:
            del self._items[key]
        while len(self._items) >= self._maxsize:
            self._items.popitem(last=False)
        self._items[key] = (value, now + effective_ttl)

    def get(self, key: str) -> T | None:
        now = time.monotonic()
        if key not in self._items:
            return None
        value, exp = self._items[key]
        if exp <= now:
            del self._items[key]
            return None
        return value

    def pop(self, key: str) -> T | None:
        if key not in self._items:
            return None
        value, exp = self._items.pop(key)
        return value if exp > time.monotonic() else None

    def delete(self, key: str) -> bool:
        if key not in self._items:
            return False
        del self._items[key]
        return True

    def delete_where(self, predicate: Callable[[T], bool]) -> int:
        now = time.monotonic()
        self._prune_expired(now)
        matched = [k for k, (val, _) in self._items.items() if predicate(val)]
        for key in matched:
            del self._items[key]
        return len(matched)
