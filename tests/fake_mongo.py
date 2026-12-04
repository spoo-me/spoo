"""A tiny in-memory stand-in for a pymongo AsyncCollection.

Enough of the query language for the repositories under test: equality on
top-level and dotted keys, ``$ne``, ``$in``, ``$nin``, ``$gt``, ``$gte``,
``$lt``, ``$lte``, ``$exists`` and ``$or``; updates with ``$set``, ``$setOnInsert``
and ``$unset``; one unique key per collection so DuplicateKeyError behaves.
"""

from __future__ import annotations

import copy
import re
from typing import Any

from bson import ObjectId
from pymongo.errors import DuplicateKeyError


def _get(doc: dict, path: str) -> Any:
    cur: Any = doc
    for part in path.split("."):
        if not isinstance(cur, dict) or part not in cur:
            return None
        cur = cur[part]
    return cur


def _get_values(doc: Any, parts: list[str]) -> list[Any]:
    if not parts:
        return [doc]
    head, *rest = parts
    if isinstance(doc, list):
        out: list[Any] = []
        for item in doc:
            out.extend(_get_values(item, parts))
        return out
    if isinstance(doc, dict) and head in doc:
        return _get_values(doc[head], rest)
    return []


def _match_value(actual: Any, expected: Any) -> bool:
    if isinstance(expected, dict) and any(k.startswith("$") for k in expected):
        for op, arg in expected.items():
            if op == "$ne" and actual == arg:
                return False
            if op == "$in" and actual not in arg:
                return False
            if op == "$nin" and actual in arg:
                return False
            if op == "$exists" and (actual is not None) != bool(arg):
                return False
            if op == "$regex":
                if not isinstance(actual, str):
                    return False
                flags = re.IGNORECASE if "i" in str(expected.get("$options", "")) else 0
                if re.search(arg, actual, flags) is None:
                    return False
            if op in ("$gt", "$gte", "$lt", "$lte"):
                if actual is None:
                    return False
                if op == "$gt" and not actual > arg:
                    return False
                if op == "$gte" and not actual >= arg:
                    return False
                if op == "$lt" and not actual < arg:
                    return False
                if op == "$lte" and not actual <= arg:
                    return False
        return True
    if hasattr(expected, "value") and not isinstance(expected, dict):
        expected = expected.value
    return actual == expected


def _matches(doc: dict, query: dict) -> bool:
    for key, expected in query.items():
        if key == "$or":
            if not any(_matches(doc, q) for q in expected):
                return False
            continue
        if key == "$and":
            if not all(_matches(doc, q) for q in expected):
                return False
            continue
        values = _get_values(doc, key.split("."))
        if not values:
            if not _match_value(None, expected):
                return False
        elif not any(_match_value(v, expected) for v in values):
            return False
    return True


class _Result:
    def __init__(self, **kw):
        self.__dict__.update(kw)


class FakeCursor:
    def __init__(self, docs: list[dict]):
        self._docs = docs

    def sort(self, key, direction=1):
        keys = key if isinstance(key, list) else [(key, direction)]
        # Stable sorts applied from the least significant key up.
        for field, way in reversed(keys):
            self._docs = sorted(
                self._docs,
                key=lambda d, f=field: (_get(d, f) is None, _get(d, f) or 0),
                reverse=way == -1,
            )
        return self

    def skip(self, n):
        self._docs = self._docs[n:]
        return self

    def limit(self, n):
        if n:
            self._docs = self._docs[:n]
        return self

    def batch_size(self, n):
        return self

    def max_time_ms(self, n):
        return self

    def __aiter__(self):
        return self._iter()

    async def _iter(self):
        for d in self._docs:
            yield copy.deepcopy(d)

    async def to_list(self, length=None):
        return [copy.deepcopy(d) for d in self._docs]


class FakeCollection:
    def __init__(self, name: str, *, unique: tuple[str, ...] = ()):
        self.name = name
        self.docs: list[dict] = []
        self._unique = unique

    def _check_unique(self, doc: dict, exclude_id=None):
        for key in self._unique:
            value = _get(doc, key)
            for other in self.docs:
                if other.get("_id") != exclude_id and _get(other, key) == value:
                    raise DuplicateKeyError(f"duplicate {key}")

    async def find_one(self, query: dict, projection=None):
        for d in self.docs:
            if _matches(d, query):
                return copy.deepcopy(d)
        return None

    def find(self, query: dict | None = None, projection=None):
        return FakeCursor([d for d in self.docs if _matches(d, query or {})])

    async def insert_one(self, doc: dict):
        doc = copy.deepcopy(doc)
        doc.setdefault("_id", ObjectId())
        self._check_unique(doc)
        self.docs.append(doc)
        return _Result(inserted_id=doc["_id"])

    async def count_documents(self, query: dict):
        return sum(1 for d in self.docs if _matches(d, query))

    async def distinct(self, key: str, query: dict | None = None):
        values = [_get(d, key) for d in self.docs if _matches(d, query or {})]
        return list(dict.fromkeys(values))

    def _apply(self, doc: dict, ops: dict, *, inserting: bool) -> bool:
        changed = False
        for k, v in ops.get("$set", {}).items():
            if "." in k:
                parts = k.split(".")
                target = doc
                for part in parts[:-1]:
                    if not isinstance(target.get(part), dict):
                        target[part] = {}
                    target = target[part]
                leaf = parts[-1]
                if target.get(leaf) != v:
                    target[leaf] = copy.deepcopy(v)
                    changed = True
            elif doc.get(k) != v:
                doc[k] = copy.deepcopy(v)
                changed = True
        if inserting:
            for k, v in ops.get("$setOnInsert", {}).items():
                doc[k] = copy.deepcopy(v)
        for k in ops.get("$unset", {}):
            parent, _, leaf = k.rpartition(".")
            target = _get(doc, parent) if parent else doc
            if isinstance(target, dict) and leaf in target:
                del target[leaf]
                changed = True
        for k, v in ops.get("$inc", {}).items():
            doc[k] = doc.get(k, 0) + v
            changed = True
        return changed

    async def update_one(self, query: dict, ops: dict, upsert: bool = False):
        for d in self.docs:
            if _matches(d, query):
                modified = self._apply(d, ops, inserting=False)
                return _Result(
                    matched_count=1, modified_count=int(modified), upserted_id=None
                )
        if upsert:
            doc = {k: v for k, v in query.items() if not k.startswith("$")}
            self._apply(doc, ops, inserting=True)
            doc.setdefault("_id", ObjectId())
            self._check_unique(doc)
            self.docs.append(doc)
            return _Result(matched_count=0, modified_count=0, upserted_id=doc["_id"])
        return _Result(matched_count=0, modified_count=0, upserted_id=None)

    async def update_many(self, query: dict, ops: dict):
        n = 0
        for d in self.docs:
            if _matches(d, query) and self._apply(d, ops, inserting=False):
                n += 1
        return _Result(matched_count=n, modified_count=n)

    async def delete_one(self, query: dict):
        for i, d in enumerate(self.docs):
            if _matches(d, query):
                del self.docs[i]
                return _Result(deleted_count=1)
        return _Result(deleted_count=0)

    async def delete_many(self, query: dict):
        before = len(self.docs)
        self.docs = [d for d in self.docs if not _matches(d, query)]
        return _Result(deleted_count=before - len(self.docs))


class FakeRedis:
    """get / setex / set(nx, ex) / delete / exists on a dict."""

    def __init__(self):
        self.store: dict[str, str] = {}

    async def get(self, key):
        return self.store.get(key)

    async def setex(self, key, ttl, value):
        self.store[key] = value

    async def set(self, key, value, nx=False, ex=None):
        if nx and key in self.store:
            return False
        self.store[key] = value
        return True

    async def delete(self, *keys):
        n = 0
        for k in keys:
            if self.store.pop(k, None) is not None:
                n += 1
        return n

    async def exists(self, key):
        return int(key in self.store)
