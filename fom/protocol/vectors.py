"""Dual-tier co-maintained Vector Knowledge Base for FoM v1.0.

Maintains two physical SQLite databases:
- Workspace KB: ``<workspace>/.fom/vectors.sqlite3`` (``scope="workspace"``, IDs ``wvec-<hex12>``)
- Global Master KB: ``<global_home>/vectors.sqlite3`` (``scope="global"``, IDs ``gvec-<hex12>``)

Pure Python 3.11+ standard library only (zero numpy/faiss/requests).
Deterministic SQLite handle closure on Windows via ``fom.runtime.db.use_conn``.
"""

from __future__ import annotations

import array
import hashlib
import json
import math
import os
import re
import sqlite3
import struct
import urllib.error
import urllib.request
import uuid
from contextlib import contextmanager
from pathlib import Path
from typing import Any
from urllib.parse import urlparse

from fom import policy as _policy
from fom.protocol.trust import TrustLevel, assert_can_promote, origin_to_level
from fom.runtime.db import mark_initialized, needs_init, now_iso, use_conn
from fom.runtime.guard import _is_loopback_host
from fom.runtime.redact import mask_secret, redact_text

_VECTOR_SCHEMA = """
CREATE TABLE IF NOT EXISTS vector_items (
    id TEXT PRIMARY KEY,
    title TEXT,
    content TEXT,
    tags_json TEXT,
    namespace TEXT DEFAULT 'default',
    embedding_blob BLOB,
    embedding_dim INTEGER,
    embedding_model TEXT,
    norm REAL,
    origin TEXT,
    trust_level INTEGER,
    author TEXT,
    source_refs_json TEXT,
    version INTEGER DEFAULT 1,
    enabled INTEGER DEFAULT 1,
    tainted INTEGER DEFAULT 0,
    created_at TEXT,
    updated_at TEXT
);
CREATE TABLE IF NOT EXISTS vector_revisions (
    rev_id TEXT PRIMARY KEY,
    item_id TEXT,
    version INTEGER,
    prev_title TEXT,
    prev_content TEXT,
    prev_tags_json TEXT,
    prev_enabled INTEGER,
    action TEXT,
    actor TEXT,
    reason TEXT,
    created_at TEXT
);
CREATE TABLE IF NOT EXISTS vector_meta (
    key TEXT PRIMARY KEY,
    value TEXT
);
CREATE INDEX IF NOT EXISTS idx_vec_items_ns_enabled ON vector_items(namespace, enabled);
CREATE INDEX IF NOT EXISTS idx_vec_revisions_item ON vector_revisions(item_id, version);
"""

_CJK_RANGE = "\u3400-\u4dbf\u4e00-\u9fff\uf900-\ufaff"
_ASCII_TOKEN_RE = re.compile(r"[A-Za-z0-9_.-]+")
_CAMEL_SPLIT_RE = re.compile(r"[A-Z]+(?=[A-Z][a-z]|\d|\b)|[A-Z]?[a-z]+|\d+")
_CJK_RUN_RE = re.compile(f"[{_CJK_RANGE}]+")

_VALID_SCOPES = frozenset({"workspace", "global"})
_SEARCH_SCOPES = frozenset({"workspace", "global", "both"})
_EMBEDDING_MODES = frozenset({"auto", "local", "provider"})
_CONFIG_KEYS = frozenset(
    {
        "embedding_mode",
        "embedding_model",
        "embedding_provider",
        "embedding_api_base",
        "embedding_api_key",
        "embedding_protocol",
        "local_dim",
    }
)


def resolve_global_home(global_home: str | Path | None = None) -> Path:
    """Resolve and ensure FoM's global home identically to ``ProviderRegistry``."""
    raw: str | Path | None = global_home
    if raw is None or (isinstance(raw, str) and not raw.strip()):
        env_home = (os.environ.get("FOM_GLOBAL_HOME") or "").strip()
        raw = Path(env_home) if env_home else (Path.home() / ".config" / "fom")
    home = Path(raw).expanduser().resolve()
    home.mkdir(parents=True, exist_ok=True)
    return home


class _NoRedirectHandler(urllib.request.HTTPRedirectHandler):
    """Refuse all HTTP 3xx redirects to prevent SSRF and credential forwarding."""

    def redirect_request(self, req, fp, code, msg, headers, newurl):  # noqa: ARG002
        return None

    http_error_301 = urllib.request.HTTPRedirectHandler.http_error_302
    http_error_303 = urllib.request.HTTPRedirectHandler.http_error_302
    http_error_307 = urllib.request.HTTPRedirectHandler.http_error_302
    http_error_308 = urllib.request.HTTPRedirectHandler.http_error_302


def _is_loopback_url(url: str) -> bool:
    """Return True only when *url* is an HTTP(S) URL targeting a loopback host."""
    text = str(url or "").strip()
    if not text:
        return False
    try:
        parsed = urlparse(text)
    except ValueError:
        return False
    if parsed.scheme.lower() not in ("http", "https"):
        return False
    host = parsed.hostname
    if not host:
        return False
    return _is_loopback_host(host)


def _extract_multilingual_features(text: str) -> list[tuple[str, float]]:
    """Extract weighted multilingual features for hashing and BM25.

    Includes:
    - Code/ASCII tokens (full + snake_case/hyphen/dot split + camelCase split)
    - CJK unigrams and bigrams
    - Character 3-grams for fuzzy/morphological overlap
    """
    raw = str(text or "")
    if not raw.strip():
        return []

    feats: list[tuple[str, float]] = []

    for m in _ASCII_TOKEN_RE.finditer(raw):
        orig = m.group(0)
        low = orig.lower().strip("._-")
        if not low:
            continue
        feats.append((f"w:{low}", 1.2))
        parts: set[str] = set()
        for seg in re.split(r"[_\-.]+", orig):
            if not seg:
                continue
            seg_low = seg.lower()
            if seg_low != low and len(seg_low) >= 2:
                parts.add(seg_low)
            for sub in _CAMEL_SPLIT_RE.findall(seg):
                sub_low = sub.lower()
                if sub_low != low and len(sub_low) >= 2:
                    parts.add(sub_low)
        for p in parts:
            feats.append((f"s:{p}", 0.9))
        if len(low) >= 3:
            padded = f"^{low}$"
            for i in range(len(padded) - 2):
                feats.append((f"g3:{padded[i : i + 3]}", 0.35))

    for run in _CJK_RUN_RE.findall(raw):
        n = len(run)
        for ch in run:
            feats.append((f"c1:{ch}", 0.7))
        for i in range(n - 1):
            feats.append((f"c2:{run[i : i + 2]}", 1.4))
        for i in range(n - 2):
            feats.append((f"c3:{run[i : i + 3]}", 0.6))

    return feats


def _bm25_tokens(text: str) -> list[str]:
    """Return normalized lexical tokens for BM25 scoring."""
    raw = str(text or "")
    if not raw.strip():
        return []
    tokens: list[str] = []
    for m in _ASCII_TOKEN_RE.finditer(raw):
        orig = m.group(0)
        low = orig.lower().strip("._-")
        if not low:
            continue
        tokens.append(low)
        seen_sub: set[str] = {low}
        for seg in re.split(r"[_\-.]+", orig):
            if not seg:
                continue
            seg_low = seg.lower()
            if seg_low not in seen_sub and len(seg_low) >= 2:
                seen_sub.add(seg_low)
                tokens.append(seg_low)
            for sub in _CAMEL_SPLIT_RE.findall(seg):
                sub_low = sub.lower()
                if sub_low not in seen_sub and len(sub_low) >= 2:
                    seen_sub.add(sub_low)
                    tokens.append(sub_low)
    for run in _CJK_RUN_RE.findall(raw):
        n = len(run)
        for ch in run:
            tokens.append(ch)
        for i in range(n - 1):
            tokens.append(run[i : i + 2])
    return tokens


def _pack_vector(vec: array.array | list[float]) -> tuple[bytes, int, float]:
    """Convert vector to float32 bytes, returning ``(blob, dim, l2_norm)``."""
    arr = vec if isinstance(vec, array.array) and vec.typecode == "f" else array.array("f", (float(x) for x in vec))
    norm = math.sqrt(sum(x * x for x in arr))
    if norm > 0.0:
        inv = 1.0 / norm
        arr = array.array("f", (x * inv for x in arr))
        norm = math.sqrt(sum(x * x for x in arr))
    return arr.tobytes(), len(arr), float(norm)


def _unpack_vector(blob: bytes | memoryview | None) -> array.array:
    arr = array.array("f")
    if blob:
        arr.frombytes(bytes(blob))
    return arr


def _cosine_sim(a: array.array, norm_a: float, b: array.array, norm_b: float) -> float:
    if norm_a <= 0.0 or norm_b <= 0.0 or len(a) != len(b) or not a:
        return 0.0
    dot = math.fsum(x * y for x, y in zip(a, b))
    val = dot / (norm_a * norm_b)
    if val > 1.0:
        return 1.0
    if val < -1.0:
        return -1.0
    return float(val)


def _norm_tags(tags: Any) -> list[str]:
    if tags is None:
        return []
    if isinstance(tags, str):
        s = tags.strip()
        if not s:
            return []
        if s.startswith("["):
            try:
                parsed = json.loads(s)
                if isinstance(parsed, list):
                    return _norm_tags(parsed)
            except json.JSONDecodeError:
                pass
        parts = [p.strip() for p in re.split(r"[,;\s]+", s) if p.strip()]
        return list(dict.fromkeys(parts))
    if isinstance(tags, (list, tuple, set)):
        out: list[str] = []
        for item in tags:
            val = str(item or "").strip()
            if val and val not in out:
                out.append(val)
        return out
    val = str(tags).strip()
    return [val] if val else []


def _norm_refs(refs: Any) -> list[str]:
    if refs is None:
        return []
    if isinstance(refs, str):
        s = refs.strip()
        if not s:
            return []
        if s.startswith("["):
            try:
                parsed = json.loads(s)
                if isinstance(parsed, list):
                    return _norm_refs(parsed)
            except json.JSONDecodeError:
                pass
        return [s]
    if isinstance(refs, (list, tuple, set)):
        out: list[str] = []
        for item in refs:
            val = str(item or "").strip()
            if val and val not in out:
                out.append(val)
        return out
    val = str(refs).strip()
    return [val] if val else []


class LocalFeatureEmbedder:
    """Pure-stdlib multilingual signed feature-hashing embedder (default dim=384)."""

    def __init__(self, dim: int = 384) -> None:
        d = int(dim)
        if d <= 0 or d > 16384:
            raise ValueError(f"dim must be in [1, 16384], got {dim!r}")
        self.dim = d
        self.model_name = f"local-feature-hash-{d}"

    def embed_one(self, text: str) -> tuple[array.array, float]:
        feats = _extract_multilingual_features(text)
        if not feats:
            return array.array("f", [0.0] * self.dim), 0.0

        counts: dict[str, tuple[int, float]] = {}
        for token, weight in feats:
            prev = counts.get(token)
            if prev is None:
                counts[token] = (1, weight)
            else:
                counts[token] = (prev[0] + 1, max(prev[1], weight))

        buckets = [0.0] * self.dim
        dim = self.dim
        for token, (cnt, weight) in counts.items():
            digest = hashlib.blake2b(token.encode("utf-8"), digest_size=8).digest()
            h_val = struct.unpack("<Q", digest)[0]
            idx = h_val % dim
            sign = 1.0 if ((h_val >> 63) & 1) == 0 else -1.0
            tf = 1.0 + math.log(cnt)
            buckets[idx] += sign * weight * tf

        norm = math.sqrt(math.fsum(v * v for v in buckets))
        if norm > 0.0:
            inv = 1.0 / norm
            arr = array.array("f", (v * inv for v in buckets))
            norm = math.sqrt(math.fsum(v * v for v in arr))
            return arr, float(norm)
        return array.array("f", buckets), 0.0

    def embed_batch(self, texts: list[str]) -> list[tuple[array.array, float]]:
        return [self.embed_one(t) for t in texts]


class ProviderEmbedder:
    """Stdlib urllib embedding client for OpenAI, Gemini, and Ollama endpoints.

    Uses ``_NoRedirectHandler`` to prevent SSRF redirects and enforces
    fail-closed ``remote_data=False`` blocking any non-loopback endpoint.
    """

    def __init__(
        self,
        *,
        model: str,
        api_base: str,
        protocol: str = "openai",
        api_key: str = "",
        headers: dict[str, str] | None = None,
        remote_data: bool = True,
        timeout: float = 30.0,
    ) -> None:
        self.model = str(model or "").strip()
        self.api_base = str(api_base or "").strip().rstrip("/")
        self.protocol = self._normalize_protocol(protocol, self.api_base)
        self.api_key = str(api_key or "").strip()
        self.headers = {str(k): str(v) for k, v in (headers or {}).items() if str(k).strip()}
        self.remote_data = bool(remote_data)
        self.timeout = float(timeout)
        if not self.model:
            raise ValueError("ProviderEmbedder requires a non-empty model")
        if not self.api_base.startswith(("http://", "https://")):
            raise ValueError(f"ProviderEmbedder requires an HTTP(S) api_base, got {api_base!r}")
        self.model_name = f"provider:{self.protocol}:{self.model}"

    @staticmethod
    def _normalize_protocol(protocol: str, api_base: str) -> str:
        p = str(protocol or "").strip().lower()
        base_low = str(api_base or "").strip().lower().rstrip("/")
        if p == "gemini" or ":embedcontent" in base_low or "generativelanguage.googleapis.com" in base_low:
            return "gemini"
        if p == "ollama" or base_low.endswith("/api/embeddings") or base_low.endswith("/api/embed"):
            return "ollama"
        return "openai"

    @classmethod
    def from_registry(
        cls,
        embedding_model: str,
        *,
        global_home: str | Path | None = None,
        provider_id: str | None = None,
        api_base: str | None = None,
        api_key: str | None = None,
        protocol: str | None = None,
        remote_data: bool = True,
        timeout: float = 30.0,
    ) -> ProviderEmbedder:
        """Resolve provider endpoint & credentials via ``ProviderRegistry``."""
        raw_spec = str(embedding_model or "").strip()
        pid = str(provider_id or "").strip()
        raw_model = raw_spec
        if not pid and "/" in raw_spec:
            head, tail = raw_spec.split("/", 1)
            if head.strip() and tail.strip():
                pid = head.strip()
                raw_model = tail.strip()

        eff_base = str(api_base or "").strip()
        eff_key = str(api_key or "").strip()
        eff_proto = str(protocol or "").strip()
        eff_headers: dict[str, str] = {}

        if pid:
            from fom.engine.registry import ProviderRegistry

            reg = ProviderRegistry(global_dir=resolve_global_home(global_home))
            rec = reg._get_internal_provider(pid)
            if rec is not None:
                if not eff_base:
                    eff_base = str(rec.get("api_base") or "").strip()
                if not eff_proto:
                    if pid == "ollama" and not eff_base.rstrip("/").endswith("/v1"):
                        eff_proto = "ollama"
                    else:
                        eff_proto = str(rec.get("protocol") or "openai").strip()
                if isinstance(rec.get("headers"), dict):
                    eff_headers.update({str(k): str(v) for k, v in rec["headers"].items()})
                if not eff_key:
                    slots = reg.resolve_credentials(pid)
                    if slots:
                        eff_key = str(slots[0].get("api_key") or "").strip()
                    else:
                        for k_item in rec.get("keys") or []:
                            if isinstance(k_item, dict) and str(k_item.get("key") or "").strip():
                                eff_key = str(k_item["key"]).strip()
                                break
                        if not eff_key and rec.get("api_key_env"):
                            eff_key = (os.environ.get(str(rec["api_key_env"])) or "").strip()

        return cls(
            model=raw_model,
            api_base=eff_base,
            protocol=eff_proto or "openai",
            api_key=eff_key,
            headers=eff_headers,
            remote_data=remote_data,
            timeout=timeout,
        )

    def endpoint_url(self) -> str:
        base = self.api_base.rstrip("/")
        if self.protocol == "gemini":
            if ":embedContent" in base:
                return base
            clean_m = self.model.removeprefix("models/")
            if base.endswith(("/v1beta", "/v1")):
                return f"{base}/models/{clean_m}:embedContent"
            return f"{base}/v1beta/models/{clean_m}:embedContent"
        if self.protocol == "ollama":
            if base.endswith(("/api/embeddings", "/api/embed")):
                return base
            if base.endswith("/v1"):
                base = base[:-3].rstrip("/")
            return f"{base}/api/embeddings"
        if base.endswith("/embeddings"):
            return base
        if base.endswith("/v1"):
            return f"{base}/embeddings"
        return f"{base}/v1/embeddings"

    def is_permitted(self) -> bool:
        if self.remote_data:
            return True
        return _is_loopback_url(self.endpoint_url())

    def _assert_allowed(self) -> None:
        if not self.is_permitted():
            raise PermissionError(
                f"remote_data=false blocks non-loopback embedding endpoint: {self.endpoint_url()}"
            )

    def _post_json(self, url: str, payload: dict[str, Any], headers: dict[str, str]) -> dict[str, Any]:
        self._assert_allowed()
        body = json.dumps(payload, ensure_ascii=False).encode("utf-8")
        req = urllib.request.Request(url, data=body, headers=headers, method="POST")
        opener = urllib.request.build_opener(
            urllib.request.ProxyHandler({}),
            _NoRedirectHandler(),
        )
        secrets = [self.api_key] if self.api_key else []
        try:
            with opener.open(req, timeout=self.timeout) as resp:
                status = int(getattr(resp, "status", 200) or 200)
                if 300 <= status < 400:
                    raise RuntimeError(f"Embedding HTTP redirect {status} blocked (SSRF protection)")
                raw = resp.read().decode("utf-8", errors="replace")
        except urllib.error.HTTPError as exc:
            try:
                code = int(getattr(exc, "code", 0) or 0)
                if 300 <= code < 400:
                    raise RuntimeError(f"Embedding HTTP redirect {code} blocked (SSRF protection)") from None
                try:
                    detail = exc.read().decode("utf-8", errors="replace")[:400]
                except Exception:
                    detail = str(exc)
                cleaned = redact_text(detail, limit=300)
                for sec in secrets:
                    if sec and sec in cleaned:
                        cleaned = cleaned.replace(sec, mask_secret(sec))
                raise RuntimeError(f"Embedding HTTP {code}: {cleaned}") from None
            finally:
                try:
                    exc.close()
                except Exception:
                    pass
        except Exception as exc:
            cleaned = redact_text(str(exc), limit=300)
            for sec in secrets:
                if sec and sec in cleaned:
                    cleaned = cleaned.replace(sec, mask_secret(sec))
            raise RuntimeError(f"Embedding request failed: {cleaned}") from None

        try:
            parsed = json.loads(raw)
        except json.JSONDecodeError as exc:
            raise RuntimeError(f"Invalid JSON from embedding endpoint: {exc}") from None
        if not isinstance(parsed, dict):
            raise RuntimeError("Embedding endpoint returned non-object JSON")
        return parsed

    def embed_batch(self, texts: list[str]) -> list[tuple[array.array, float]]:
        self._assert_allowed()
        if not texts:
            return []
        url = self.endpoint_url()
        base_headers = {
            "Content-Type": "application/json",
            "Accept": "application/json",
            **self.headers,
        }

        if self.protocol == "gemini":
            if self.api_key and "x-goog-api-key" not in {k.lower() for k in base_headers}:
                base_headers["x-goog-api-key"] = self.api_key
            clean_m = self.model.removeprefix("models/")
            out: list[tuple[array.array, float]] = []
            for text in texts:
                payload = {
                    "model": f"models/{clean_m}",
                    "content": {"parts": [{"text": str(text)}]},
                }
                data = self._post_json(url, payload, base_headers)
                emb_obj = data.get("embedding")
                vals = emb_obj.get("values") if isinstance(emb_obj, dict) else None
                if not isinstance(vals, list) or not vals:
                    raise RuntimeError("Gemini embedContent response missing embedding.values")
                blob, _dim, norm = _pack_vector([float(x) for x in vals])
                out.append((_unpack_vector(blob), norm))
            return out

        if self.protocol == "ollama":
            if self.api_key and "authorization" not in {k.lower() for k in base_headers}:
                base_headers["Authorization"] = f"Bearer {self.api_key}"
            out = []
            for text in texts:
                payload = {"model": self.model, "prompt": str(text)}
                data = self._post_json(url, payload, base_headers)
                vals = data.get("embedding")
                if not isinstance(vals, list):
                    embs = data.get("embeddings")
                    if isinstance(embs, list) and embs and isinstance(embs[0], list):
                        vals = embs[0]
                if not isinstance(vals, list) or not vals:
                    raise RuntimeError("Ollama /api/embeddings response missing embedding vector")
                blob, _dim, norm = _pack_vector([float(x) for x in vals])
                out.append((_unpack_vector(blob), norm))
            return out

        # OpenAI /v1/embeddings
        if self.api_key and "authorization" not in {k.lower() for k in base_headers}:
            base_headers["Authorization"] = f"Bearer {self.api_key}"
        payload = {"model": self.model, "input": [str(t) for t in texts]}
        data = self._post_json(url, payload, base_headers)
        items = data.get("data")
        if isinstance(items, list) and items:
            ordered = sorted(
                (x for x in items if isinstance(x, dict)),
                key=lambda x: int(x.get("index", 0)),
            )
            if len(ordered) != len(texts):
                raise RuntimeError(
                    f"OpenAI embeddings returned {len(ordered)} vectors for {len(texts)} inputs"
                )
            out = []
            for item in ordered:
                vals = item.get("embedding")
                if not isinstance(vals, list) or not vals:
                    raise RuntimeError("OpenAI embeddings item missing 'embedding' list")
                blob, _dim, norm = _pack_vector([float(x) for x in vals])
                out.append((_unpack_vector(blob), norm))
            return out
        if isinstance(data.get("embedding"), list) and len(texts) == 1:
            blob, _dim, norm = _pack_vector([float(x) for x in data["embedding"]])
            return [(_unpack_vector(blob), norm)]
        raise RuntimeError("OpenAI /v1/embeddings response missing 'data' list")

    def embed_one(self, text: str) -> tuple[array.array, float]:
        return self.embed_batch([text])[0]


def _chunk_text(text: str, chunk_chars: int = 900, overlap: int = 120) -> list[str]:
    clean = str(text or "").strip()
    if not clean:
        return []
    c_size = int(chunk_chars)
    ov = int(overlap)
    if c_size <= 0:
        raise ValueError("chunk_chars must be positive")
    if ov < 0 or ov >= c_size:
        raise ValueError("overlap must satisfy 0 <= overlap < chunk_chars")
    if len(clean) <= c_size:
        return [clean]

    chunks: list[str] = []
    start = 0
    n = len(clean)
    while start < n:
        end = min(n, start + c_size)
        if end < n:
            # Prefer breaking on paragraph or newline boundary in the latter half of the chunk.
            min_break = start + max(1, c_size // 2)
            para = clean.rfind("\n\n", min_break, end)
            nl = clean.rfind("\n", min_break, end)
            sp = clean.rfind(" ", min_break, end)
            if para != -1:
                end = para + 2
            elif nl != -1:
                end = nl + 1
            elif sp != -1:
                end = sp + 1
        piece = clean[start:end].strip()
        if piece:
            chunks.append(piece)
        if end >= n:
            break
        next_start = end - ov
        if next_start <= start:
            next_start = end
        start = next_start
    return chunks


class DualVectorStore:
    """Dual-tier (workspace + global) co-maintained vector knowledge base."""

    def __init__(
        self,
        workspace_root: str | Path,
        global_home: str | Path | None = None,
    ) -> None:
        self.workspace_root = Path(workspace_root).resolve()
        self.global_home = resolve_global_home(global_home)
        self.workspace_db = self.workspace_root / ".fom" / "vectors.sqlite3"
        self.global_db = self.global_home / "vectors.sqlite3"
        # Initialize both DB files cleanly and close handles immediately.
        with self._connect("workspace"):
            pass
        with self._connect("global"):
            pass

    def close(self) -> None:
        """No persistent SQLite handles are held; provided for lifecycle symmetry."""
        return None

    def _db_path(self, scope: str) -> Path:
        sc = str(scope or "").strip().lower()
        if sc == "workspace":
            return self.workspace_db
        if sc == "global":
            return self.global_db
        raise ValueError(f"scope must be 'workspace' or 'global', got {scope!r}")

    @contextmanager
    def _connect(self, scope: str):
        db_path = self._db_path(scope)
        db_path.parent.mkdir(parents=True, exist_ok=True)
        with use_conn(db_path, wal=True, synchronous="NORMAL") as conn:
            if needs_init(db_path, tag="vectors_v1"):
                conn.executescript(_VECTOR_SCHEMA)
                conn.commit()
                mark_initialized(db_path, tag="vectors_v1")
            yield conn

    def _remote_data_allowed(self) -> bool:
        try:
            cfg = _policy.resolve(self.workspace_root)
            return bool(cfg.get("remote_data", True))
        except Exception:
            # Fail-closed if policy cannot be resolved.
            return False

    def _read_meta(self, scope: str) -> dict[str, str]:
        with self._connect(scope) as conn:
            rows = conn.execute("SELECT key, value FROM vector_meta").fetchall()
        return {str(r["key"]): str(r["value"]) for r in rows}

    def _raw_config(self) -> dict[str, Any]:
        g_meta = self._read_meta("global")
        w_meta = self._read_meta("workspace")
        merged = {**g_meta, **w_meta}
        mode = str(merged.get("embedding_mode") or "auto").strip().lower()
        if mode not in _EMBEDDING_MODES:
            mode = "auto"
        try:
            local_dim = int(merged.get("local_dim") or 384)
        except ValueError:
            local_dim = 384
        if local_dim <= 0:
            local_dim = 384
        return {
            "embedding_mode": mode,
            "embedding_model": str(merged.get("embedding_model") or "").strip(),
            "embedding_provider": str(merged.get("embedding_provider") or "").strip(),
            "embedding_api_base": str(merged.get("embedding_api_base") or "").strip(),
            "embedding_api_key": str(merged.get("embedding_api_key") or "").strip(),
            "embedding_protocol": str(merged.get("embedding_protocol") or "").strip(),
            "local_dim": local_dim,
        }

    def get_config(self) -> dict[str, Any]:
        """Return effective embedding configuration with secrets masked."""
        raw = self._raw_config()
        key = raw.pop("embedding_api_key", "")
        raw["has_api_key"] = bool(key)
        raw["embedding_api_key_masked"] = mask_secret(key) if key else ""
        raw["remote_data"] = self._remote_data_allowed()
        raw["workspace_db"] = str(self.workspace_db)
        raw["global_db"] = str(self.global_db)
        return raw

    def set_config(self, *, scope: str = "workspace", **kwargs: Any) -> dict[str, Any]:
        """Persist embedding config keys in ``vector_meta``."""
        sc = str(scope or "workspace").strip().lower()
        if sc not in _VALID_SCOPES:
            raise ValueError(f"scope must be 'workspace' or 'global', got {scope!r}")
        unknown = sorted(set(kwargs.keys()) - _CONFIG_KEYS)
        if unknown:
            raise ValueError(f"Unsupported vector config keys: {unknown}")

        updates: dict[str, str | None] = {}
        for k, v in kwargs.items():
            if v is None:
                updates[k] = None
                continue
            if k == "embedding_mode":
                mode = str(v).strip().lower()
                if mode not in _EMBEDDING_MODES:
                    raise ValueError(f"embedding_mode must be one of {sorted(_EMBEDDING_MODES)}, got {v!r}")
                updates[k] = mode
            elif k == "local_dim":
                dim = int(v)
                if dim <= 0 or dim > 16384:
                    raise ValueError(f"local_dim must be in [1, 16384], got {v!r}")
                updates[k] = str(dim)
            else:
                updates[k] = str(v).strip()

        with self._connect(sc) as conn:
            with conn:
                for k, v in updates.items():
                    if v is None:
                        conn.execute("DELETE FROM vector_meta WHERE key=?", (k,))
                    else:
                        conn.execute(
                            "INSERT INTO vector_meta(key, value) VALUES(?, ?) "
                            "ON CONFLICT(key) DO UPDATE SET value=excluded.value",
                            (k, v),
                        )
        return self.get_config()

    def _resolve_embedder(self) -> LocalFeatureEmbedder | ProviderEmbedder:
        cfg = self._raw_config()
        mode = cfg["embedding_mode"]
        local_emb = LocalFeatureEmbedder(dim=cfg["local_dim"])
        if mode == "local":
            return local_emb

        model = cfg["embedding_model"]
        provider = cfg["embedding_provider"]
        api_base = cfg["embedding_api_base"]
        api_key = cfg["embedding_api_key"]
        protocol = cfg["embedding_protocol"]
        remote_allowed = self._remote_data_allowed()

        has_provider_cfg = bool(model) and bool(provider or api_base or "/" in model)
        if not has_provider_cfg:
            if mode == "provider":
                raise ValueError("embedding_mode='provider' requires embedding_model and provider/api_base")
            return local_emb

        try:
            p_emb = ProviderEmbedder.from_registry(
                model,
                global_home=self.global_home,
                provider_id=provider or None,
                api_base=api_base or None,
                api_key=api_key or None,
                protocol=protocol or None,
                remote_data=remote_allowed,
            )
        except Exception:
            if mode == "provider":
                raise
            return local_emb

        if not p_emb.is_permitted():
            if mode == "provider":
                # Fail-closed when provider mode is explicitly requested.
                p_emb._assert_allowed()
            # In auto mode, never touch non-loopback endpoint when remote_data=false.
            return local_emb

        return p_emb

    def _embed_text(self, text: str) -> tuple[bytes, int, str, float]:
        embedder = self._resolve_embedder()
        vec, norm = embedder.embed_one(text)
        return vec.tobytes(), len(vec), embedder.model_name, float(norm)

    def _compose_embed_text(self, title: str, content: str, tags: list[str]) -> str:
        parts = [str(title or "").strip(), str(content or "").strip()]
        if tags:
            parts.append(" ".join(tags))
        return "\n".join(p for p in parts if p)

    @staticmethod
    def _row_to_item(row: sqlite3.Row, scope: str) -> dict[str, Any]:
        tags = _norm_tags(row["tags_json"])
        refs = _norm_refs(row["source_refs_json"])
        tl = int(row["trust_level"]) if row["trust_level"] is not None else int(TrustLevel.EXTERNAL_DATA)
        return {
            "id": str(row["id"]),
            "scope": scope,
            "title": str(row["title"] or ""),
            "content": str(row["content"] or ""),
            "tags": tags,
            "namespace": str(row["namespace"] or "default"),
            "embedding_dim": int(row["embedding_dim"] or 0),
            "embedding_model": str(row["embedding_model"] or ""),
            "norm": float(row["norm"] or 0.0),
            "origin": str(row["origin"] or "external"),
            "trust_level": tl,
            "trust_name": TrustLevel(tl).name if tl in (1, 2, 3, 4) else "EXTERNAL_DATA",
            "author": str(row["author"] or ""),
            "source_refs": refs,
            "version": int(row["version"] or 1),
            "enabled": bool(row["enabled"]),
            "tainted": bool(row["tainted"]),
            "created_at": str(row["created_at"] or ""),
            "updated_at": str(row["updated_at"] or ""),
        }

    @staticmethod
    def _row_to_revision(row: sqlite3.Row, scope: str) -> dict[str, Any]:
        return {
            "rev_id": str(row["rev_id"]),
            "item_id": str(row["item_id"]),
            "scope": scope,
            "version": int(row["version"] or 1),
            "prev_title": str(row["prev_title"] or ""),
            "prev_content": str(row["prev_content"] or ""),
            "prev_tags": _norm_tags(row["prev_tags_json"]),
            "prev_enabled": bool(row["prev_enabled"]),
            "action": str(row["action"] or ""),
            "actor": str(row["actor"] or ""),
            "reason": str(row["reason"] or ""),
            "created_at": str(row["created_at"] or ""),
        }

    def _infer_scope(self, item_id: str, scope: str | None = None) -> tuple[str, sqlite3.Row]:
        iid = str(item_id or "").strip()
        if not iid:
            raise ValueError("item_id must be non-empty")
        if scope is not None:
            sc = str(scope).strip().lower()
            if sc not in _VALID_SCOPES:
                raise ValueError(f"scope must be 'workspace' or 'global', got {scope!r}")
            candidates = [sc]
        elif iid.startswith("wvec-"):
            candidates = ["workspace", "global"]
        elif iid.startswith("gvec-"):
            candidates = ["global", "workspace"]
        else:
            candidates = ["workspace", "global"]

        for sc in candidates:
            with self._connect(sc) as conn:
                row = conn.execute("SELECT * FROM vector_items WHERE id=?", (iid,)).fetchone()
                if row is not None:
                    return sc, row
        raise KeyError(f"Vector item not found: {item_id!r}")

    def _insert_revision(
        self,
        conn: sqlite3.Connection,
        row: sqlite3.Row,
        *,
        action: str,
        actor: str,
        reason: str,
        now: str,
    ) -> str:
        rev_id = f"rev-{uuid.uuid4().hex[:12]}"
        conn.execute(
            "INSERT INTO vector_revisions("
            "rev_id, item_id, version, prev_title, prev_content, prev_tags_json, "
            "prev_enabled, action, actor, reason, created_at"
            ") VALUES(?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)",
            (
                rev_id,
                row["id"],
                int(row["version"] or 1),
                row["title"],
                row["content"],
                row["tags_json"],
                int(row["enabled"]),
                str(action),
                str(actor or "ai"),
                str(reason or ""),
                now,
            ),
        )
        return rev_id

    @staticmethod
    def _assert_global_trust(
        eff_level: TrustLevel,
        is_tainted: bool,
        caller_level: TrustLevel | None = None,
        caller_tainted: bool = False,
    ) -> None:
        if is_tainted or caller_tainted:
            raise PermissionError("Cannot write tainted item into global vector KB")
        assert_can_promote(eff_level, "preference")
        if caller_level is not None:
            assert_can_promote(caller_level, "preference")

    @staticmethod
    def _has_user_trust_authority(
        actor: str | None,
        caller_level: TrustLevel | None,
        caller_tainted: bool,
    ) -> bool:
        if caller_tainted:
            return False
        if caller_level is not None:
            return caller_level >= TrustLevel.USER_EXPLICIT
        return str(actor or "").strip().lower() in ("user", "user_explicit")

    def upsert(
        self,
        *,
        title: str,
        content: str,
        scope: str = "workspace",
        tags: list[str] | tuple[str, ...] | str | None = None,
        namespace: str = "default",
        origin: str = "user",
        trust_level: int | TrustLevel | str | None = None,
        author: str = "ai",
        source_refs: list[str] | tuple[str, ...] | str | None = None,
        tainted: bool = False,
        item_id: str | None = None,
        actor: str | None = None,
        reason: str = "",
        caller_trust_level: int | TrustLevel | str | None = None,
        caller_tainted: bool = False,
    ) -> dict[str, Any]:
        """Insert or update a vector item in workspace or global DB."""
        sc = str(scope or "workspace").strip().lower()
        if sc not in _VALID_SCOPES:
            raise ValueError(f"scope must be 'workspace' or 'global', got {scope!r}")
        t_str = str(title or "").strip()
        c_str = str(content or "").strip()
        if not t_str and not c_str:
            raise ValueError("title or content must be non-empty")
        ns = str(namespace or "default").strip() or "default"
        orig = str(origin or "user").strip() or "user"
        tag_list = _norm_tags(tags)
        ref_list = _norm_refs(source_refs)

        caller_lv = origin_to_level(caller_trust_level) if caller_trust_level is not None else None
        orig_lv = origin_to_level(orig)
        if trust_level is not None:
            explicit_lv = origin_to_level(trust_level)
            eff_lv = min(orig_lv, explicit_lv)
        else:
            eff_lv = orig_lv
        if caller_lv is not None:
            eff_lv = min(eff_lv, caller_lv)
        is_tainted = 1 if (bool(tainted) or bool(caller_tainted)) else 0

        if sc == "global":
            self._assert_global_trust(eff_lv, bool(is_tainted), caller_lv, bool(caller_tainted))

        prefix = "wvec-" if sc == "workspace" else "gvec-"
        iid = str(item_id).strip() if item_id and str(item_id).strip() else f"{prefix}{uuid.uuid4().hex[:12]}"

        blob, dim, model_name, norm = self._embed_text(self._compose_embed_text(t_str, c_str, tag_list))
        now = now_iso()
        tags_json = json.dumps(tag_list, ensure_ascii=False)
        refs_json = json.dumps(ref_list, ensure_ascii=False)

        with self._connect(sc) as conn:
            with conn:
                existing = conn.execute("SELECT * FROM vector_items WHERE id=?", (iid,)).fetchone()
                if existing is not None:
                    ex_orig = str(existing["origin"] or "external")
                    ex_tl = min(
                        origin_to_level(ex_orig),
                        origin_to_level(int(existing["trust_level"]) if existing["trust_level"] is not None else 1),
                    )
                    ex_tainted = bool(existing["tainted"])
                    user_auth = self._has_user_trust_authority(
                        actor if actor is not None else author,
                        caller_lv,
                        bool(caller_tainted),
                    )
                    if caller_lv is not None and caller_lv < ex_tl:
                        raise PermissionError(
                            "Lower-trust caller cannot overwrite higher-trust vector item"
                        )
                    if eff_lv > ex_tl and not user_auth:
                        raise PermissionError(
                            "Cannot elevate vector item trust_level without untainted USER_EXPLICIT authority"
                        )
                    if origin_to_level(orig) > ex_tl and not user_auth:
                        raise PermissionError(
                            "Cannot elevate vector item origin without untainted USER_EXPLICIT authority"
                        )
                    if ex_tainted and not user_auth:
                        is_tainted = 1
                    if sc == "global":
                        self._assert_global_trust(eff_lv, bool(is_tainted), caller_lv, bool(caller_tainted))

                    self._insert_revision(
                        conn,
                        existing,
                        action="upsert",
                        actor=str(actor or author or "ai"),
                        reason=reason or "upsert overwrite",
                        now=now,
                    )
                    new_ver = int(existing["version"] or 1) + 1
                    conn.execute(
                        "UPDATE vector_items SET title=?, content=?, tags_json=?, namespace=?, "
                        "embedding_blob=?, embedding_dim=?, embedding_model=?, norm=?, origin=?, "
                        "trust_level=?, author=?, source_refs_json=?, version=?, enabled=1, "
                        "tainted=?, updated_at=? WHERE id=?",
                        (
                            t_str,
                            c_str,
                            tags_json,
                            ns,
                            blob,
                            dim,
                            model_name,
                            norm,
                            orig,
                            int(eff_lv),
                            str(author or "ai"),
                            refs_json,
                            new_ver,
                            is_tainted,
                            now,
                            iid,
                        ),
                    )
                else:
                    conn.execute(
                        "INSERT INTO vector_items("
                        "id, title, content, tags_json, namespace, embedding_blob, embedding_dim, "
                        "embedding_model, norm, origin, trust_level, author, source_refs_json, "
                        "version, enabled, tainted, created_at, updated_at"
                        ") VALUES(?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, 1, 1, ?, ?, ?)",
                        (
                            iid,
                            t_str,
                            c_str,
                            tags_json,
                            ns,
                            blob,
                            dim,
                            model_name,
                            norm,
                            orig,
                            int(eff_lv),
                            str(author or "ai"),
                            refs_json,
                            is_tainted,
                            now,
                            now,
                        ),
                    )
                row = conn.execute("SELECT * FROM vector_items WHERE id=?", (iid,)).fetchone()
        return self._row_to_item(row, sc)

    def update(
        self,
        item_id: str,
        *,
        title: str | None = None,
        content: str | None = None,
        tags: list[str] | tuple[str, ...] | str | None = None,
        namespace: str | None = None,
        enabled: bool | None = None,
        origin: str | None = None,
        trust_level: int | TrustLevel | str | None = None,
        source_refs: list[str] | tuple[str, ...] | str | None = None,
        tainted: bool | None = None,
        actor: str = "ai",
        reason: str = "",
        scope: str | None = None,
        caller_trust_level: int | TrustLevel | str | None = None,
        caller_tainted: bool = False,
    ) -> dict[str, Any]:
        """Update an existing vector item, recording a revision BEFORE modifying."""
        sc, existing = self._infer_scope(item_id, scope=scope)
        new_title = str(existing["title"] or "") if title is None else str(title).strip()
        new_content = str(existing["content"] or "") if content is None else str(content).strip()
        new_tags = _norm_tags(existing["tags_json"]) if tags is None else _norm_tags(tags)
        new_ns = str(existing["namespace"] or "default") if namespace is None else (str(namespace).strip() or "default")
        new_enabled = int(existing["enabled"]) if enabled is None else (1 if bool(enabled) else 0)
        ex_orig = str(existing["origin"] or "external")
        ex_tl = min(
            origin_to_level(ex_orig),
            origin_to_level(int(existing["trust_level"]) if existing["trust_level"] is not None else 1),
        )
        ex_tainted = bool(existing["tainted"])
        caller_lv = origin_to_level(caller_trust_level) if caller_trust_level is not None else None
        user_auth = self._has_user_trust_authority(actor, caller_lv, bool(caller_tainted))

        if caller_lv is not None and caller_lv < ex_tl:
            raise PermissionError("Lower-trust caller cannot modify higher-trust vector item")

        new_origin = ex_orig if origin is None else (str(origin).strip() or ex_orig)
        if trust_level is not None and origin is not None:
            req_tl = min(origin_to_level(new_origin), origin_to_level(trust_level))
        elif trust_level is not None:
            req_tl = origin_to_level(trust_level)
        elif origin is not None:
            req_tl = origin_to_level(new_origin)
        else:
            req_tl = ex_tl

        if req_tl > ex_tl and not user_auth:
            raise PermissionError(
                "Cannot elevate vector item trust_level without untainted USER_EXPLICIT authority"
            )
        if origin is not None and origin_to_level(new_origin) > ex_tl and not user_auth:
            raise PermissionError(
                "Cannot elevate vector item origin without untainted USER_EXPLICIT authority"
            )
        if ex_tainted and tainted is False and not user_auth:
            raise PermissionError(
                "Cannot clear tainted flag without untainted USER_EXPLICIT authority"
            )

        eff_tl = min(req_tl, caller_lv) if caller_lv is not None else req_tl
        if caller_tainted:
            new_tainted = 1
            eff_tl = min(eff_tl, TrustLevel.EXTERNAL_DATA)
        elif tainted is not None:
            new_tainted = 1 if bool(tainted) else 0
        else:
            new_tainted = 1 if ex_tainted else 0

        if sc == "global":
            self._assert_global_trust(eff_tl, bool(new_tainted), caller_lv, bool(caller_tainted))

        new_tl = int(eff_tl)
        new_refs = _norm_refs(existing["source_refs_json"]) if source_refs is None else _norm_refs(source_refs)

        text_changed = (
            new_title != str(existing["title"] or "")
            or new_content != str(existing["content"] or "")
            or new_tags != _norm_tags(existing["tags_json"])
        )
        if text_changed or not existing["embedding_blob"]:
            blob, dim, model_name, norm = self._embed_text(
                self._compose_embed_text(new_title, new_content, new_tags)
            )
        else:
            blob = existing["embedding_blob"]
            dim = int(existing["embedding_dim"] or 0)
            model_name = str(existing["embedding_model"] or "")
            norm = float(existing["norm"] or 0.0)

        now = now_iso()
        new_ver = int(existing["version"] or 1) + 1
        with self._connect(sc) as conn:
            with conn:
                cur = conn.execute("SELECT * FROM vector_items WHERE id=?", (existing["id"],)).fetchone()
                if cur is None:
                    raise KeyError(f"Vector item not found: {item_id!r}")
                self._insert_revision(conn, cur, action="update", actor=actor, reason=reason, now=now)
                conn.execute(
                    "UPDATE vector_items SET title=?, content=?, tags_json=?, namespace=?, "
                    "embedding_blob=?, embedding_dim=?, embedding_model=?, norm=?, origin=?, "
                    "trust_level=?, source_refs_json=?, version=?, enabled=?, tainted=?, updated_at=? "
                    "WHERE id=?",
                    (
                        new_title,
                        new_content,
                        json.dumps(new_tags, ensure_ascii=False),
                        new_ns,
                        blob,
                        dim,
                        model_name,
                        norm,
                        new_origin,
                        new_tl,
                        json.dumps(new_refs, ensure_ascii=False),
                        new_ver,
                        new_enabled,
                        new_tainted,
                        now,
                        existing["id"],
                    ),
                )
                updated = conn.execute("SELECT * FROM vector_items WHERE id=?", (existing["id"],)).fetchone()
        return self._row_to_item(updated, sc)

    def delete(
        self,
        item_id: str,
        *,
        hard: bool = False,
        actor: str = "ai",
        reason: str = "",
        scope: str | None = None,
    ) -> dict[str, Any]:
        """Soft-disable an item (recording revision), or permanently remove when ``hard=True``."""
        sc, existing = self._infer_scope(item_id, scope=scope)
        now = now_iso()
        with self._connect(sc) as conn:
            with conn:
                cur = conn.execute("SELECT * FROM vector_items WHERE id=?", (existing["id"],)).fetchone()
                if cur is None:
                    raise KeyError(f"Vector item not found: {item_id!r}")
                if hard:
                    conn.execute("DELETE FROM vector_items WHERE id=?", (cur["id"],))
                    conn.execute("DELETE FROM vector_revisions WHERE item_id=?", (cur["id"],))
                    return {
                        "deleted": True,
                        "hard": True,
                        "id": str(cur["id"]),
                        "scope": sc,
                    }
                rev_id = self._insert_revision(
                    conn,
                    cur,
                    action="delete",
                    actor=actor,
                    reason=reason or "soft delete",
                    now=now,
                )
                new_ver = int(cur["version"] or 1) + 1
                conn.execute(
                    "UPDATE vector_items SET enabled=0, version=?, updated_at=? WHERE id=?",
                    (new_ver, now, cur["id"]),
                )
        return {
            "deleted": True,
            "hard": False,
            "id": str(existing["id"]),
            "scope": sc,
            "rev_id": rev_id,
            "version": new_ver,
            "enabled": False,
        }

    def promote(
        self,
        item_id: str,
        *,
        actor: str = "ai",
        reason: str = "",
        target_namespace: str | None = None,
        author: str | None = None,
    ) -> dict[str, Any]:
        """Promote a workspace vector item into the global master KB with Trust Lattice guard."""
        sc, row = self._infer_scope(item_id, scope="workspace")
        if sc != "workspace":
            raise ValueError("promote only accepts workspace vector items")

        if bool(row["tainted"]):
            raise PermissionError(
                f"Cannot promote tainted vector item {item_id!r} to global KB"
            )

        orig = str(row["origin"] or "external")
        stored_tl = origin_to_level(int(row["trust_level"]) if row["trust_level"] is not None else 1)
        eff_level = min(origin_to_level(orig), stored_tl)
        # Enforce Trust Lattice via assert_can_promote (rejects EXTERNAL_DATA < MODEL_INFERRED).
        assert_can_promote(eff_level, "preference")

        tags = _norm_tags(row["tags_json"])
        refs = _norm_refs(row["source_refs_json"])
        promo_ref = f"promoted_from:{row['id']}"
        if promo_ref not in refs:
            refs.append(promo_ref)

        ns = str(target_namespace).strip() if target_namespace else str(row["namespace"] or "default")
        new_id = f"gvec-{uuid.uuid4().hex[:12]}"
        now = now_iso()

        with self._connect("global") as conn:
            with conn:
                conn.execute(
                    "INSERT INTO vector_items("
                    "id, title, content, tags_json, namespace, embedding_blob, embedding_dim, "
                    "embedding_model, norm, origin, trust_level, author, source_refs_json, "
                    "version, enabled, tainted, created_at, updated_at"
                    ") VALUES(?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, 1, 1, 0, ?, ?)",
                    (
                        new_id,
                        row["title"],
                        row["content"],
                        json.dumps(tags, ensure_ascii=False),
                        ns,
                        row["embedding_blob"],
                        row["embedding_dim"],
                        row["embedding_model"],
                        row["norm"],
                        orig,
                        int(eff_level),
                        str(author or row["author"] or actor or "ai"),
                        json.dumps(refs, ensure_ascii=False),
                        now,
                        now,
                    ),
                )
                g_row = conn.execute("SELECT * FROM vector_items WHERE id=?", (new_id,)).fetchone()
                self._insert_revision(
                    conn,
                    g_row,
                    action="promote",
                    actor=actor,
                    reason=reason or f"promoted from {row['id']}",
                    now=now,
                )

        g_item = self._row_to_item(g_row, "global")
        out = dict(g_item)
        out["promoted"] = True
        out["source_id"] = str(row["id"])
        out["global_item"] = g_item
        return out

    def list_items(
        self,
        *,
        scope: str = "both",
        namespace: str | None = None,
        tags: list[str] | tuple[str, ...] | str | None = None,
        include_disabled: bool = False,
        limit: int = 100,
        offset: int = 0,
    ) -> list[dict[str, Any]]:
        """List vector items across workspace, global, or both tiers."""
        sc = str(scope or "both").strip().lower()
        if sc not in _SEARCH_SCOPES:
            raise ValueError(f"scope must be one of {sorted(_SEARCH_SCOPES)}, got {scope!r}")
        lim = int(limit)
        off = int(offset)
        if lim <= 0:
            raise ValueError("limit must be positive")
        if off < 0:
            raise ValueError("offset must be >= 0")

        req_tags = {t.lower() for t in _norm_tags(tags)}
        scopes = ["workspace", "global"] if sc == "both" else [sc]
        items: list[dict[str, Any]] = []
        for s in scopes:
            clauses: list[str] = []
            params: list[Any] = []
            if not include_disabled:
                clauses.append("enabled=1")
            if namespace is not None and str(namespace).strip():
                clauses.append("namespace=?")
                params.append(str(namespace).strip())
            where = f" WHERE {' AND '.join(clauses)}" if clauses else ""
            with self._connect(s) as conn:
                rows = conn.execute(
                    f"SELECT * FROM vector_items{where} ORDER BY updated_at DESC, id ASC",
                    params,
                ).fetchall()
            for r in rows:
                it = self._row_to_item(r, s)
                if req_tags:
                    it_tags = {t.lower() for t in it["tags"]}
                    if not req_tags.issubset(it_tags):
                        continue
                items.append(it)

        items.sort(key=lambda x: (x["updated_at"], x["id"]), reverse=True)
        return items[off : off + lim]

    def history(
        self,
        item_id: str,
        *,
        scope: str | None = None,
        limit: int = 50,
    ) -> list[dict[str, Any]]:
        """Return revision history for ``item_id`` ordered newest first."""
        iid = str(item_id or "").strip()
        if not iid:
            raise ValueError("item_id must be non-empty")
        lim = int(limit)
        if lim <= 0:
            raise ValueError("limit must be positive")
        if scope is not None:
            sc = str(scope).strip().lower()
            if sc not in _VALID_SCOPES:
                raise ValueError(f"scope must be 'workspace' or 'global', got {scope!r}")
            scopes = [sc]
        elif iid.startswith("wvec-"):
            scopes = ["workspace", "global"]
        elif iid.startswith("gvec-"):
            scopes = ["global", "workspace"]
        else:
            scopes = ["workspace", "global"]

        for sc in scopes:
            with self._connect(sc) as conn:
                rows = conn.execute(
                    "SELECT * FROM vector_revisions WHERE item_id=? ORDER BY version DESC, created_at DESC LIMIT ?",
                    (iid, lim),
                ).fetchall()
            if rows:
                return [self._row_to_revision(r, sc) for r in rows]
        return []

    def restore(
        self,
        item_id: str,
        rev_id: str,
        *,
        actor: str = "ai",
        reason: str = "",
        scope: str | None = None,
    ) -> dict[str, Any]:
        """Restore a vector item to a previous revision snapshot."""
        sc, existing = self._infer_scope(item_id, scope=scope)
        rid = str(rev_id or "").strip()
        if not rid:
            raise ValueError("rev_id must be non-empty")

        with self._connect(sc) as conn:
            rev = conn.execute(
                "SELECT * FROM vector_revisions WHERE rev_id=? AND item_id=?",
                (rid, existing["id"]),
            ).fetchone()
        if rev is None:
            raise KeyError(f"Revision {rev_id!r} not found for item {item_id!r}")

        restored_title = str(rev["prev_title"] or "")
        restored_content = str(rev["prev_content"] or "")
        restored_tags = _norm_tags(rev["prev_tags_json"])
        restored_enabled = int(rev["prev_enabled"])

        blob, dim, model_name, norm = self._embed_text(
            self._compose_embed_text(restored_title, restored_content, restored_tags)
        )
        now = now_iso()

        with self._connect(sc) as conn:
            with conn:
                cur = conn.execute("SELECT * FROM vector_items WHERE id=?", (existing["id"],)).fetchone()
                if cur is None:
                    raise KeyError(f"Vector item not found: {item_id!r}")
                self._insert_revision(
                    conn,
                    cur,
                    action="restore",
                    actor=actor,
                    reason=reason or f"restore to {rid}",
                    now=now,
                )
                new_ver = int(cur["version"] or 1) + 1
                conn.execute(
                    "UPDATE vector_items SET title=?, content=?, tags_json=?, "
                    "embedding_blob=?, embedding_dim=?, embedding_model=?, norm=?, "
                    "version=?, enabled=?, updated_at=? WHERE id=?",
                    (
                        restored_title,
                        restored_content,
                        json.dumps(restored_tags, ensure_ascii=False),
                        blob,
                        dim,
                        model_name,
                        norm,
                        new_ver,
                        restored_enabled,
                        now,
                        cur["id"],
                    ),
                )
                restored_row = conn.execute("SELECT * FROM vector_items WHERE id=?", (cur["id"],)).fetchone()
        return self._row_to_item(restored_row, sc)

    def search(
        self,
        query: str,
        *,
        scope: str = "both",
        namespace: str | None = None,
        tags: list[str] | tuple[str, ...] | str | None = None,
        top_k: int = 10,
        min_score: float = 0.0,
        include_disabled: bool = False,
        include_tainted: bool = True,
    ) -> list[dict[str, Any]]:
        """Hybrid search combining dense cosine similarity and BM25 via RRF."""
        sc = str(scope or "both").strip().lower()
        if sc not in _SEARCH_SCOPES:
            raise ValueError(f"scope must be one of {sorted(_SEARCH_SCOPES)}, got {scope!r}")
        k_lim = int(top_k)
        if k_lim <= 0:
            raise ValueError("top_k must be positive")
        q_str = str(query or "").strip()
        if not q_str:
            return []

        req_tags = {t.lower() for t in _norm_tags(tags)}
        scopes = ["workspace", "global"] if sc == "both" else [sc]

        candidates: list[tuple[str, sqlite3.Row, dict[str, Any]]] = []
        for s in scopes:
            clauses: list[str] = []
            params: list[Any] = []
            if not include_disabled:
                clauses.append("enabled=1")
            if not include_tainted:
                clauses.append("tainted=0")
            if namespace is not None and str(namespace).strip():
                clauses.append("namespace=?")
                params.append(str(namespace).strip())
            where = f" WHERE {' AND '.join(clauses)}" if clauses else ""
            with self._connect(s) as conn:
                rows = conn.execute(f"SELECT * FROM vector_items{where}", params).fetchall()
            for r in rows:
                item = self._row_to_item(r, s)
                if req_tags:
                    it_tags = {t.lower() for t in item["tags"]}
                    if not req_tags.issubset(it_tags):
                        continue
                candidates.append((s, r, item))

        if not candidates:
            return []

        # Dense similarity ranking.
        embedder = self._resolve_embedder()
        q_vec, q_norm = embedder.embed_one(q_str)
        q_dim = len(q_vec)
        q_model = embedder.model_name
        local_fallback: LocalFeatureEmbedder | None = None
        local_q_vec: array.array | None = None
        local_q_norm = 0.0

        dense_scores: dict[str, float] = {}
        for _s, row, item in candidates:
            iid = item["id"]
            item_dim = int(row["embedding_dim"] or 0)
            item_model = str(row["embedding_model"] or "")
            item_norm = float(row["norm"] or 0.0)
            if item_dim == q_dim and item_model == q_model and row["embedding_blob"] and item_norm > 0.0:
                ivec = _unpack_vector(row["embedding_blob"])
                cos = _cosine_sim(q_vec, q_norm, ivec, item_norm)
            elif item_dim == q_dim and row["embedding_blob"] and item_norm > 0.0 and item_model.startswith("local-feature-hash-") and q_model.startswith("local-feature-hash-"):
                ivec = _unpack_vector(row["embedding_blob"])
                cos = _cosine_sim(q_vec, q_norm, ivec, item_norm)
            else:
                # Dimension/model mismatch fallback: local feature similarity on the fly.
                if local_fallback is None:
                    local_fallback = LocalFeatureEmbedder(dim=self._raw_config()["local_dim"])
                    local_q_vec, local_q_norm = local_fallback.embed_one(q_str)
                assert local_q_vec is not None
                ivec, inorm = local_fallback.embed_one(
                    self._compose_embed_text(item["title"], item["content"], item["tags"])
                )
                cos = _cosine_sim(local_q_vec, local_q_norm, ivec, inorm)
            dense_scores[iid] = cos

        dense_floor = 0.08 if q_model.startswith("local-feature-hash-") else 0.0
        dense_ranked = sorted(
            ((iid, sc_val) for iid, sc_val in dense_scores.items() if sc_val > dense_floor),
            key=lambda kv: (-kv[1], kv[0]),
        )
        dense_rank_map = {iid: rank for rank, (iid, _v) in enumerate(dense_ranked, start=1)}

        # BM25 lexical ranking.
        q_tokens = _bm25_tokens(q_str)
        bm25_scores: dict[str, float] = {}
        if q_tokens:
            doc_tfs: dict[str, dict[str, int]] = {}
            doc_lens: dict[str, int] = {}
            df: dict[str, int] = {}
            q_set = set(q_tokens)

            for _s, _row, item in candidates:
                iid = item["id"]
                doc_text = f"{item['title']} {item['title']} {' '.join(item['tags'])} {item['content']}"
                toks = _bm25_tokens(doc_text)
                doc_lens[iid] = len(toks)
                tf_map: dict[str, int] = {}
                for tok in toks:
                    tf_map[tok] = tf_map.get(tok, 0) + 1
                doc_tfs[iid] = tf_map
                for qt in q_set:
                    if qt in tf_map:
                        df[qt] = df.get(qt, 0) + 1

            n_docs = len(candidates)
            avgdl = (sum(doc_lens.values()) / n_docs) if n_docs > 0 else 1.0
            if avgdl <= 0.0:
                avgdl = 1.0
            k1 = 1.5
            b = 0.75

            for _s, _row, item in candidates:
                iid = item["id"]
                tf_map = doc_tfs[iid]
                dl = doc_lens[iid]
                score = 0.0
                for qt in q_set:
                    tf = tf_map.get(qt, 0)
                    if tf <= 0:
                        continue
                    doc_freq = df.get(qt, 0)
                    idf = math.log(1.0 + (n_docs - doc_freq + 0.5) / (doc_freq + 0.5))
                    denom = tf + k1 * (1.0 - b + b * (dl / avgdl))
                    score += idf * (tf * (k1 + 1.0)) / denom
                if score > 0.0:
                    bm25_scores[iid] = score

        bm25_ranked = sorted(bm25_scores.items(), key=lambda kv: (-kv[1], kv[0]))
        bm25_rank_map = {iid: rank for rank, (iid, _v) in enumerate(bm25_ranked, start=1)}

        # Combine via RRF: 1/(60 + r_dense) + 1/(60 + r_bm25)
        results: list[dict[str, Any]] = []
        min_sc = float(min_score)
        for _s, _row, item in candidates:
            iid = item["id"]
            r_d = dense_rank_map.get(iid)
            r_b = bm25_rank_map.get(iid)
            if r_d is None and r_b is None:
                continue
            rrf = (1.0 / (60.0 + r_d) if r_d is not None else 0.0) + (
                1.0 / (60.0 + r_b) if r_b is not None else 0.0
            )
            if rrf < min_sc:
                continue
            hit = dict(item)
            hit["score"] = round(rrf, 6)
            hit["rrf_score"] = round(rrf, 6)
            hit["dense_score"] = round(float(dense_scores.get(iid, 0.0)), 6)
            hit["bm25_score"] = round(float(bm25_scores.get(iid, 0.0)), 6)
            hit["dense_rank"] = r_d
            hit["bm25_rank"] = r_b
            results.append(hit)

        results.sort(
            key=lambda x: (-x["rrf_score"], -x["dense_score"], -x["bm25_score"], x["id"])
        )
        return results[:k_lim]

    def import_file(
        self,
        file_path: str | Path,
        *,
        scope: str = "workspace",
        chunk_chars: int = 900,
        overlap: int = 120,
        namespace: str = "default",
        tags: list[str] | tuple[str, ...] | str | None = None,
        title_prefix: str | None = None,
        origin: str = "document",
        trust_level: int | TrustLevel | str | None = None,
        author: str = "import",
        actor: str = "import",
        tainted: bool = False,
        caller_trust_level: int | TrustLevel | str | None = None,
        caller_tainted: bool = False,
    ) -> dict[str, Any]:
        """Chunk a UTF-8 text/markdown/code file and upsert into the selected tier."""
        sc = str(scope or "workspace").strip().lower()
        if sc not in _VALID_SCOPES:
            raise ValueError(f"scope must be 'workspace' or 'global', got {scope!r}")
        if sc == "global":
            caller_lv = origin_to_level(caller_trust_level) if caller_trust_level is not None else None
            orig_lv = origin_to_level(origin)
            eff_lv = min(orig_lv, origin_to_level(trust_level)) if trust_level is not None else orig_lv
            if caller_lv is not None:
                eff_lv = min(eff_lv, caller_lv)
            self._assert_global_trust(eff_lv, bool(tainted) or bool(caller_tainted), caller_lv, bool(caller_tainted))

        path = Path(file_path).expanduser().resolve()
        if not path.is_file():
            raise FileNotFoundError(f"File not found: {path}")
        raw_text = path.read_text(encoding="utf-8-sig", errors="replace")
        chunks = _chunk_text(raw_text, chunk_chars=chunk_chars, overlap=overlap)
        base_title = str(title_prefix or path.name).strip() or path.name
        base_tags = _norm_tags(tags)
        ext_tag = path.suffix.lower().lstrip(".")
        if ext_tag and ext_tag not in base_tags:
            base_tags.append(ext_tag)

        created: list[dict[str, Any]] = []
        total = len(chunks)
        for idx, chunk in enumerate(chunks, start=1):
            title = f"{base_title} ({idx}/{total})" if total > 1 else base_title
            item = self.upsert(
                title=title,
                content=chunk,
                scope=sc,
                tags=base_tags,
                namespace=namespace,
                origin=origin,
                trust_level=trust_level,
                author=author,
                source_refs=[f"file:{path}#chunk-{idx}"],
                tainted=tainted,
                actor=actor,
                reason=f"import_file:{path.name}",
                caller_trust_level=caller_trust_level,
                caller_tainted=caller_tainted,
            )
            created.append(item)
        return {
            "file": str(path),
            "scope": sc,
            "chunks": len(created),
            "item_ids": [it["id"] for it in created],
            "items": created,
        }

    def reindex(
        self,
        scope: str = "both",
        *,
        namespace: str | None = None,
    ) -> dict[str, Any]:
        """Recompute embeddings for all items in *scope* with the active embedder."""
        sc = str(scope or "both").strip().lower()
        if sc not in _SEARCH_SCOPES:
            raise ValueError(f"scope must be one of {sorted(_SEARCH_SCOPES)}, got {scope!r}")
        embedder = self._resolve_embedder()
        scopes = ["workspace", "global"] if sc == "both" else [sc]
        reindexed = 0
        dim = 0
        now = now_iso()

        for s in scopes:
            clauses: list[str] = []
            params: list[Any] = []
            if namespace is not None and str(namespace).strip():
                clauses.append("namespace=?")
                params.append(str(namespace).strip())
            where = f" WHERE {' AND '.join(clauses)}" if clauses else ""
            with self._connect(s) as conn:
                rows = conn.execute(f"SELECT id, title, content, tags_json FROM vector_items{where}", params).fetchall()
            if not rows:
                continue
            texts = [
                self._compose_embed_text(str(r["title"] or ""), str(r["content"] or ""), _norm_tags(r["tags_json"]))
                for r in rows
            ]
            vectors = embedder.embed_batch(texts)
            with self._connect(s) as conn:
                with conn:
                    for row, (vec, norm) in zip(rows, vectors):
                        dim = len(vec)
                        conn.execute(
                            "UPDATE vector_items SET embedding_blob=?, embedding_dim=?, "
                            "embedding_model=?, norm=?, updated_at=? WHERE id=?",
                            (vec.tobytes(), dim, embedder.model_name, float(norm), now, row["id"]),
                        )
                        reindexed += 1

        return {
            "scope": sc,
            "reindexed": reindexed,
            "embedding_model": embedder.model_name,
            "embedding_dim": dim,
        }

    def stats(self, *, scope: str = "both") -> dict[str, Any]:
        """Return item, revision, namespace, and model statistics across tiers."""
        sc = str(scope or "both").strip().lower()
        if sc not in _SEARCH_SCOPES:
            raise ValueError(f"scope must be one of {sorted(_SEARCH_SCOPES)}, got {scope!r}")
        scopes = ["workspace", "global"] if sc == "both" else [sc]
        per_scope: dict[str, dict[str, Any]] = {}
        totals = {"items_total": 0, "items_enabled": 0, "items_disabled": 0, "items_tainted": 0, "revisions": 0}
        all_ns: set[str] = set()
        all_models: set[str] = set()

        for s in scopes:
            with self._connect(s) as conn:
                total = int(conn.execute("SELECT COUNT(*) FROM vector_items").fetchone()[0])
                enabled = int(conn.execute("SELECT COUNT(*) FROM vector_items WHERE enabled=1").fetchone()[0])
                tainted = int(conn.execute("SELECT COUNT(*) FROM vector_items WHERE tainted=1").fetchone()[0])
                revs = int(conn.execute("SELECT COUNT(*) FROM vector_revisions").fetchone()[0])
                ns_rows = conn.execute("SELECT DISTINCT namespace FROM vector_items").fetchall()
                m_rows = conn.execute("SELECT DISTINCT embedding_model FROM vector_items").fetchall()
            ns_list = sorted(str(r[0]) for r in ns_rows if r[0])
            m_list = sorted(str(r[0]) for r in m_rows if r[0])
            all_ns.update(ns_list)
            all_models.update(m_list)
            per_scope[s] = {
                "db_path": str(self._db_path(s)),
                "items_total": total,
                "items_enabled": enabled,
                "items_disabled": total - enabled,
                "items_tainted": tainted,
                "revisions": revs,
                "namespaces": ns_list,
                "embedding_models": m_list,
            }
            totals["items_total"] += total
            totals["items_enabled"] += enabled
            totals["items_disabled"] += total - enabled
            totals["items_tainted"] += tainted
            totals["revisions"] += revs

        return {
            "scope": sc,
            **totals,
            "namespaces": sorted(all_ns),
            "embedding_models": sorted(all_models),
            "tiers": per_scope,
            "config": self.get_config(),
        }


def dispatch_vector_action(
    root: str | Path,
    name: str,
    args: dict[str, Any] | None = None,
    *,
    actor: str = "ai",
    trust_level: int | TrustLevel | str | None = None,
    tainted: bool = False,
    global_home: str | Path | None = None,
) -> dict[str, Any]:
    """Dispatch ``fom_invoke(target="vector", name=..., arguments=...)`` actions."""
    action = str(name or "").strip().lower()
    params = dict(args or {})
    store = DualVectorStore(root, global_home=global_home)

    if action == "search":
        results = store.search(
            str(params.get("query") or ""),
            scope=str(params.get("scope") or "both"),
            namespace=params.get("namespace"),
            tags=params.get("tags"),
            top_k=int(params.get("top_k", params.get("limit", 10))),
            min_score=float(params.get("min_score", 0.0)),
            include_disabled=bool(params.get("include_disabled", False)),
            include_tainted=bool(params.get("include_tainted", True)),
        )
        return {"ok": True, "action": "search", "count": len(results), "results": results}

    if action == "upsert":
        eff_tainted = bool(tainted) or bool(params.get("tainted", False))
        arg_tl = params.get("trust_level")
        if trust_level is not None and arg_tl is not None:
            eff_tl: Any = min(origin_to_level(trust_level), origin_to_level(arg_tl))
        elif trust_level is not None:
            eff_tl = trust_level
        else:
            eff_tl = arg_tl
        item = store.upsert(
            title=str(params.get("title") or ""),
            content=str(params.get("content") or ""),
            scope=str(params.get("scope") or "workspace"),
            tags=params.get("tags"),
            namespace=str(params.get("namespace") or "default"),
            origin=str(params.get("origin") or ("user" if actor == "user" else "model")),
            trust_level=eff_tl,
            author=str(params.get("author") or actor),
            source_refs=params.get("source_refs"),
            tainted=eff_tainted,
            item_id=params.get("item_id") or params.get("id"),
            actor=actor,
            reason=str(params.get("reason") or ""),
            caller_trust_level=trust_level,
            caller_tainted=bool(tainted),
        )
        return {"ok": True, "action": "upsert", "item": item, "id": item["id"]}

    if action == "update":
        iid = str(params.get("item_id") or params.get("id") or "")
        item = store.update(
            iid,
            title=params.get("title"),
            content=params.get("content"),
            tags=params.get("tags"),
            namespace=params.get("namespace"),
            enabled=params.get("enabled"),
            origin=params.get("origin"),
            trust_level=params.get("trust_level"),
            source_refs=params.get("source_refs"),
            tainted=params.get("tainted"),
            actor=actor,
            reason=str(params.get("reason") or ""),
            scope=params.get("scope"),
            caller_trust_level=trust_level,
            caller_tainted=bool(tainted),
        )
        return {"ok": True, "action": "update", "item": item, "id": item["id"]}

    if action == "delete":
        iid = str(params.get("item_id") or params.get("id") or "")
        res = store.delete(
            iid,
            hard=bool(params.get("hard", False)),
            actor=actor,
            reason=str(params.get("reason") or ""),
            scope=params.get("scope"),
        )
        return {"ok": True, "action": "delete", **res}

    if action == "list":
        items = store.list_items(
            scope=str(params.get("scope") or "both"),
            namespace=params.get("namespace"),
            tags=params.get("tags"),
            include_disabled=bool(params.get("include_disabled", False)),
            limit=int(params.get("limit", 100)),
            offset=int(params.get("offset", 0)),
        )
        return {"ok": True, "action": "list", "count": len(items), "items": items}

    if action == "promote":
        if bool(tainted):
            raise PermissionError("Tainted caller cannot promote items to global KB")
        if trust_level is not None:
            assert_can_promote(origin_to_level(trust_level), "preference")
        iid = str(params.get("item_id") or params.get("id") or "")
        res = store.promote(
            iid,
            actor=actor,
            reason=str(params.get("reason") or ""),
            target_namespace=params.get("target_namespace") or params.get("namespace"),
            author=params.get("author"),
        )
        return {"ok": True, "action": "promote", **res}

    if action == "history":
        iid = str(params.get("item_id") or params.get("id") or "")
        revs = store.history(
            iid,
            scope=params.get("scope"),
            limit=int(params.get("limit", 50)),
        )
        return {"ok": True, "action": "history", "count": len(revs), "revisions": revs}

    if action == "restore":
        iid = str(params.get("item_id") or params.get("id") or "")
        rid = str(params.get("rev_id") or "")
        item = store.restore(
            iid,
            rid,
            actor=actor,
            reason=str(params.get("reason") or ""),
            scope=params.get("scope"),
        )
        return {"ok": True, "action": "restore", "item": item, "id": item["id"]}

    if action == "stats":
        st = store.stats(scope=str(params.get("scope") or "both"))
        return {"ok": True, "action": "stats", **st}

    if action == "import_file":
        res = store.import_file(
            str(params.get("file_path") or params.get("path") or ""),
            scope=str(params.get("scope") or "workspace"),
            chunk_chars=int(params.get("chunk_chars", 900)),
            overlap=int(params.get("overlap", 120)),
            namespace=str(params.get("namespace") or "default"),
            tags=params.get("tags"),
            title_prefix=params.get("title_prefix"),
            origin=str(params.get("origin") or "document"),
            trust_level=trust_level,
            author=str(params.get("author") or actor),
            actor=actor,
            tainted=bool(tainted) or bool(params.get("tainted", False)),
            caller_trust_level=trust_level,
            caller_tainted=bool(tainted),
        )
        return {"ok": True, "action": "import_file", **res}

    if action == "reindex":
        res = store.reindex(
            scope=str(params.get("scope") or "both"),
            namespace=params.get("namespace"),
        )
        return {"ok": True, "action": "reindex", **res}

    if action == "get_config":
        return {"ok": True, "action": "get_config", "config": store.get_config()}

    if action == "set_config":
        cfg_scope = str(params.pop("scope", "workspace"))
        cfg = store.set_config(scope=cfg_scope, **params)
        return {"ok": True, "action": "set_config", "config": cfg}

    raise ValueError(
        f"Unknown vector action {name!r}; expected one of "
        "search, upsert, update, delete, list, promote, history, restore, stats"
    )


__all__ = [
    "DualVectorStore",
    "LocalFeatureEmbedder",
    "ProviderEmbedder",
    "dispatch_vector_action",
    "resolve_global_home",
]
