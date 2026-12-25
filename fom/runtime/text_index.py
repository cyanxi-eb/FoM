"""Multilingual in-memory inverted index and stat-sig-validated LRU cache.

Tokenization matches ``fom.catalog._terms`` exactly: lowercase ASCII words
(with underscore parts weighted ``0.5``) plus CJK bigrams (and optional low-weight
unigrams for document indexing).
"""

from __future__ import annotations

import re
import threading
from collections import OrderedDict
from typing import Any

_CJK = "\u3400-\u4dbf\u4e00-\u9fff\uf900-\ufaff"
_WORD = re.compile(r"[a-z0-9_]+")
_CJK_RUN = re.compile(f"[{_CJK}]+")
_SPACE_RE = re.compile(r"\s+")


def tokenize(text: str, include_chars: bool = False) -> dict[str, float]:
    """Multilingual keyword tokenizer: ASCII words + underscore splits + CJK bigrams.

    Documents should pass ``include_chars=True`` so one-character CJK queries can
    match; multi-character queries use bigrams only to avoid single-char noise.
    """
    s = str(text or "").lower()
    out: dict[str, float] = {}

    def add(term: str, weight: float) -> None:
        if term and weight > out.get(term, 0.0):
            out[term] = weight

    for m in _WORD.finditer(s):
        word = m.group(0)
        add(word, 1.0)
        if "_" in word:
            for part in word.split("_"):
                if len(part) >= 2:
                    add(part, 0.5)
    for run in _CJK_RUN.findall(s):
        if len(run) == 1:
            add(run, 1.0)
        else:
            for i in range(len(run) - 1):
                add(run[i : i + 2], 1.0)
            if include_chars:
                for ch in run:
                    add(ch, 0.25)
    return out


class MemoryInvertedIndex:
    """Fast in-memory inverted index partitioned by document ``kind``."""

    def __init__(self) -> None:
        self._docs: dict[str, tuple[str, str, dict[str, float]]] = {}
        self._postings: dict[str, dict[str, dict[str, float]]] = {}
        self._by_kind: dict[str, set[str]] = {}

    def __len__(self) -> int:
        return len(self._docs)

    def add(self, doc_id: str, kind: str, fields: list[tuple[str, float]]) -> None:
        """Insert or replace *doc_id* under *kind* with weighted ``(text, weight)`` fields."""
        self.remove(doc_id)
        terms: dict[str, float] = {}
        parts: list[str] = []
        for text, fw in fields:
            s = str(text or "")
            if not s:
                continue
            parts.append(s)
            for term, tw in tokenize(s, include_chars=True).items():
                sc = tw * fw
                if sc > terms.get(term, 0.0):
                    terms[term] = sc
        joined = " ".join(parts).lower()
        self._docs[doc_id] = (kind, joined, terms)
        self._by_kind.setdefault(kind, set()).add(doc_id)
        if terms:
            kind_postings = self._postings.setdefault(kind, {})
            for term, weight in terms.items():
                bucket = kind_postings.get(term)
                if bucket is None:
                    kind_postings[term] = {doc_id: weight}
                else:
                    bucket[doc_id] = weight

    def remove(self, doc_id: str) -> None:
        """Remove *doc_id* if present."""
        entry = self._docs.pop(doc_id, None)
        if entry is None:
            return
        kind, _joined, terms = entry
        ids = self._by_kind.get(kind)
        if ids is not None:
            ids.discard(doc_id)
            if not ids:
                del self._by_kind[kind]
        kind_postings = self._postings.get(kind)
        if kind_postings is not None:
            for term in terms:
                bucket = kind_postings.get(term)
                if bucket is not None:
                    bucket.pop(doc_id, None)
                    if not bucket:
                        del kind_postings[term]
            if not kind_postings:
                del self._postings[kind]

    def clear(self) -> None:
        """Remove all indexed documents."""
        self._docs.clear()
        self._postings.clear()
        self._by_kind.clear()

    def score(
        self,
        query: str,
        *,
        kind: str | None = None,
        allowed_ids: set[str] | None = None,
        limit: int | None = None,
    ) -> list[tuple[str, float]]:
        """Score documents against *query* and return ``[(doc_id, score), ...]`` descending."""
        if limit is not None and limit <= 0:
            return []
        q = str(query or "").strip().lower()
        if not q:
            if kind is not None:
                ids = self._by_kind.get(kind, ())
                items = [
                    (doc_id, 0.0)
                    for doc_id in ids
                    if allowed_ids is None or doc_id in allowed_ids
                ]
            else:
                items = [
                    (doc_id, 0.0)
                    for doc_id in self._docs
                    if allowed_ids is None or doc_id in allowed_ids
                ]
            items.sort(key=lambda x: x[0])
            return items[:limit] if limit is not None else items

        qt = tokenize(q, include_chars=False)
        if not qt:
            return []

        kinds = (kind,) if kind is not None else tuple(self._postings.keys())
        scores: dict[str, float] = {}
        for k in kinds:
            kind_postings = self._postings.get(k)
            if not kind_postings:
                continue
            for term, qw in qt.items():
                bucket = kind_postings.get(term)
                if not bucket:
                    continue
                if allowed_ids is not None:
                    for doc_id, dw in bucket.items():
                        if doc_id in allowed_ids:
                            scores[doc_id] = scores.get(doc_id, 0.0) + qw * dw
                else:
                    for doc_id, dw in bucket.items():
                        scores[doc_id] = scores.get(doc_id, 0.0) + qw * dw

        qn = _SPACE_RE.sub(" ", q)
        if len(qn) >= 2:
            if allowed_ids is not None:
                for doc_id in allowed_ids:
                    doc = self._docs.get(doc_id)
                    if doc is not None and (kind is None or doc[0] == kind) and qn in doc[1]:
                        scores[doc_id] = scores.get(doc_id, 0.0) + 6.0
            else:
                for k in kinds:
                    for doc_id in self._by_kind.get(k, ()):
                        if qn in self._docs[doc_id][1]:
                            scores[doc_id] = scores.get(doc_id, 0.0) + 6.0

        ranked = [(doc_id, sc) for doc_id, sc in scores.items() if sc > 0.0]
        ranked.sort(key=lambda kv: (-kv[1], kv[0]))
        return ranked[:limit] if limit is not None else ranked


class IndexCache:
    """Thread-safe LRU cache mapping ``key -> (sig, MemoryInvertedIndex)``.

    Never holds any open SQLite file handles.
    """

    def __init__(self, max_entries: int = 32) -> None:
        if max_entries <= 0:
            raise ValueError("max_entries must be positive")
        self._max_entries = int(max_entries)
        self._lock = threading.Lock()
        self._items: OrderedDict[Any, tuple[Any, MemoryInvertedIndex]] = OrderedDict()

    def get(self, key: Any, sig: Any) -> MemoryInvertedIndex | None:
        """Return cached index when *key* exists and its signature equals *sig*."""
        with self._lock:
            entry = self._items.get(key)
            if entry is None:
                return None
            cached_sig, index = entry
            if cached_sig != sig:
                return None
            self._items.move_to_end(key)
            return index

    def put(self, key: Any, sig: Any, index: MemoryInvertedIndex) -> None:
        """Insert or atomically update ``key -> (sig, index)`` with LRU eviction."""
        with self._lock:
            if key in self._items:
                self._items[key] = (sig, index)
                self._items.move_to_end(key)
            else:
                self._items[key] = (sig, index)
                while len(self._items) > self._max_entries:
                    self._items.popitem(last=False)

    def invalidate(self, key: Any | None = None) -> None:
        """Evict *key*, or clear the entire cache when *key* is ``None``."""
        with self._lock:
            if key is None:
                self._items.clear()
            else:
                self._items.pop(key, None)


__all__ = [
    "IndexCache",
    "MemoryInvertedIndex",
    "tokenize",
]
