"""A tiny in-memory Redis covering the commands the live feed uses."""

from __future__ import annotations

import time


class FakeRedis:
    def __init__(self) -> None:
        self.keys: dict[str, str] = {}
        self.streams: dict[str, list[tuple[str, dict[str, str]]]] = {}
        self.zsets: dict[str, dict[str, float]] = {}
        self.expiries: dict[str, int] = {}
        self.maxlens: dict[str, int] = {}
        self.exists_calls = 0
        self.fail = False
        self._seq = 0

    def _guard(self) -> None:
        if self.fail:
            raise ConnectionError("redis down")

    async def exists(self, key: str) -> int:
        self._guard()
        self.exists_calls += 1
        return int(key in self.keys)

    async def set(self, key: str, value: str, ex: int | None = None) -> None:
        self._guard()
        self.keys[key] = value
        if ex is not None:
            self.expiries[key] = ex

    async def zadd(self, key: str, mapping: dict[str, float]) -> int:
        self._guard()
        self.zsets.setdefault(key, {}).update(mapping)
        return len(mapping)

    async def zrem(self, key: str, member: str) -> int:
        self._guard()
        return int(self.zsets.get(key, {}).pop(member, None) is not None)

    async def expire(self, key: str, seconds: int) -> bool:
        self._guard()
        self.expiries[key] = seconds
        return True

    async def time(self) -> tuple[int, int]:
        now = time.time()
        return int(now), int((now % 1) * 1_000_000)

    def add_entry(self, key: str, fields: dict[str, str]) -> str:
        self._seq += 1
        entry_id = f"{1_000_000 + self._seq}-0"
        self.streams.setdefault(key, []).append((entry_id, fields))
        return entry_id

    async def xread(self, streams: dict[str, str], block=None, count=None):
        self._guard()
        out = []
        for key, last in streams.items():
            after = _id_tuple(last)
            entries = [
                (i, f) for i, f in self.streams.get(key, []) if _id_tuple(i) > after
            ]
            if count is not None:
                entries = entries[:count]
            if entries:
                out.append([key, entries])
        return out

    def pipeline(self, transaction: bool = True) -> _Pipe:
        return _Pipe(self)


def _id_tuple(entry_id: str) -> tuple[int, int]:
    ms, _, seq = entry_id.partition("-")
    return int(ms), int(seq or 0)


class _Pipe:
    def __init__(self, redis: FakeRedis) -> None:
        self._redis = redis
        self._ops: list[tuple] = []

    async def __aenter__(self) -> _Pipe:
        return self

    async def __aexit__(self, *exc) -> None:
        return None

    def xadd(self, key, fields, maxlen=None, approximate=True):
        self._ops.append(("xadd", key, fields, maxlen))

    def expire(self, key, seconds):
        self._ops.append(("expire", key, seconds))

    def zadd(self, key, mapping):
        self._ops.append(("zadd", key, mapping))

    def zremrangebyscore(self, key, low, high):
        self._ops.append(("zremrangebyscore", key, low, high))

    def zcard(self, key):
        self._ops.append(("zcard", key))

    async def execute(self) -> list:
        self._redis._guard()
        results = []
        for op, key, *rest in self._ops:
            if op == "xadd":
                fields, maxlen = rest
                results.append(self._redis.add_entry(key, fields))
                self._redis.maxlens[key] = maxlen
            elif op == "expire":
                self._redis.expiries[key] = rest[0]
                results.append(True)
            elif op == "zadd":
                self._redis.zsets.setdefault(key, {}).update(rest[0])
                results.append(len(rest[0]))
            elif op == "zremrangebyscore":
                z = self._redis.zsets.setdefault(key, {})
                low, high = rest
                gone = [m for m, s in z.items() if low <= s <= float(high)]
                for m in gone:
                    del z[m]
                results.append(len(gone))
            elif op == "zcard":
                results.append(len(self._redis.zsets.get(key, {})))
        self._ops.clear()
        return results
