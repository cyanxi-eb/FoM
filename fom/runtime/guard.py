"""Workspace path boundary enforcement and local-model routing classification."""

from __future__ import annotations

import fnmatch
import ipaddress
from pathlib import Path
from urllib.parse import urlparse

DEFAULT_LOCAL_PREFIXES = (
    "200/",
    "local/",
    "ollama/",
    "lmstudio/",
    "vllm/",
)

# Remote/cloud model prefixes that must never be misclassified as local even
# when accessed via the loopback Magpie gateway (http://127.0.0.1:3425/v1).
KNOWN_REMOTE_PREFIXES = (
    "gs-ds/",
    "codex/",
    "gemini/",
    "anthropic/",
    "openai/",
    "deepseek/",
    "google/",
    "claude/",
    "claude-",
    "gemini-",
    "deepseek-",
    "grok-",
    "gpt-",
    "o1-",
    "o3-",
    "o4-",
    "xai/",
    "grok/",
    "mistral/",
    "cohere/",
    "azure/",
    "bedrock/",
    "vertex/",
    "openrouter/",
    "together/",
    "fireworks/",
    "groq/",
    "perplexity/",
    "dashscope/",
    "moonshot/",
    "zhipu/",
)

_KNOWN_REMOTE_SEGMENTS = frozenset(
    p.rstrip("/") for p in KNOWN_REMOTE_PREFIXES if p.endswith("/")
) | {"o1", "o3", "o4"}
_KNOWN_REMOTE_NAME_PREFIXES = tuple(
    p for p in KNOWN_REMOTE_PREFIXES if not p.endswith("/")
)

_RFC1918_NETWORKS = (
    ipaddress.ip_network("10.0.0.0/8"),
    ipaddress.ip_network("172.16.0.0/12"),
    ipaddress.ip_network("192.168.0.0/16"),
)
_IPV6_ULA_NETWORK = ipaddress.ip_network("fc00::/7")

_GLOB_CHARS = frozenset("*?[")
_MAGPIE_PORTS = frozenset({3425})


class PathGuard:
    """Enforces workspace root containment plus optional read/write sub-path rules."""

    def __init__(
        self,
        root: Path | str,
        read_paths: list[str] | None = None,
        write_paths: list[str] | None = None,
    ) -> None:
        self.root = Path(root).resolve(strict=False)
        self._read_rules = None if read_paths is None else self._compile_rules(read_paths)
        self._write_rules = None if write_paths is None else self._compile_rules(write_paths)

    def _compile_rules(self, entries: list[str]) -> list[tuple[str, object]]:
        rules: list[tuple[str, object]] = []
        for entry in entries:
            if not isinstance(entry, str) or not entry or "\x00" in entry:
                raise ValueError(f"Invalid path rule: {entry!r}")
            norm = entry.replace("\\", "/")
            if any(ch in norm for ch in _GLOB_CHARS):
                rules.append(("glob", norm.lstrip("./") if norm.startswith("./") else norm))
            else:
                rules.append(("path", self.resolve_safe(entry)))
        return rules

    def resolve_safe(self, path: str | Path) -> Path:
        """Resolve *path* inside workspace root, rejecting ``..`` and symlink escape."""
        raw = str(path)
        if "\x00" in raw:
            raise PermissionError("Path contains null byte")
        p = Path(path)
        if p.is_absolute():
            candidate = p.resolve(strict=False)
        else:
            candidate = (self.root / p).resolve(strict=False)
        try:
            inside = candidate.is_relative_to(self.root)
        except ValueError:
            inside = False
        if not inside:
            raise PermissionError(f"Path escapes workspace root: {path}")
        return candidate

    def _matches(self, candidate: Path, rules: list[tuple[str, object]] | None) -> bool:
        if rules is None:
            return True
        rel_posix = candidate.relative_to(self.root).as_posix()
        for kind, pattern in rules:
            if kind == "path":
                base = pattern
                assert isinstance(base, Path)
                if candidate == base or candidate.is_relative_to(base):
                    return True
            else:
                if fnmatch.fnmatch(rel_posix, str(pattern)):
                    return True
        return False

    def check_read(self, path: str | Path) -> bool:
        """Return True if *path* is safely readable under this guard."""
        try:
            candidate = self.resolve_safe(path)
        except (PermissionError, ValueError, OSError):
            return False
        return self._matches(candidate, self._read_rules)

    def check_write(self, path: str | Path) -> bool:
        """Return True if *path* is safely writable under this guard."""
        try:
            candidate = self.resolve_safe(path)
        except (PermissionError, ValueError, OSError):
            return False
        return self._matches(candidate, self._write_rules)

    def assert_read(self, path: str | Path) -> Path:
        """Validate read access for *path* and return its resolved Path."""
        candidate = self.resolve_safe(path)
        if not self._matches(candidate, self._read_rules):
            raise PermissionError(f"Read access denied by policy: {path}")
        return candidate

    def assert_write(self, path: str | Path) -> Path:
        """Validate write access for *path* and return its resolved Path."""
        candidate = self.resolve_safe(path)
        if not self._matches(candidate, self._write_rules):
            raise PermissionError(f"Write access denied by policy: {path}")
        return candidate


def _is_loopback_host(host: str) -> bool:
    h = host.strip().strip("[]").lower()
    if h == "localhost":
        return True
    try:
        ip = ipaddress.ip_address(h)
        return ip.is_loopback
    except ValueError:
        return False


def _is_rfc1918_host(host: str) -> bool:
    h = host.strip().strip("[]").lower()
    try:
        ip = ipaddress.ip_address(h)
    except ValueError:
        return False
    if ip.is_unspecified or ip.is_loopback or ip.is_multicast or ip.is_link_local:
        return False
    if ip.version == 4:
        # Strict RFC1918 only; explicitly excludes 198.18.0.0/15 (RFC 2544 / Clash fake-ip)
        # and 100.64.0.0/10 (RFC 6598 CGNAT).
        return any(ip in net for net in _RFC1918_NETWORKS)
    return ip in _IPV6_ULA_NETWORK


def _matches_known_remote(mid: str) -> bool:
    if not mid:
        return False
    if any(mid.startswith(prefix) for prefix in KNOWN_REMOTE_PREFIXES):
        return True
    parts = [seg for seg in mid.split("/") if seg]
    for i, seg in enumerate(parts):
        if seg in _KNOWN_REMOTE_SEGMENTS:
            return True
        if any(seg.startswith(np) for np in _KNOWN_REMOTE_NAME_PREFIXES):
            return True
        suffix = "/".join(parts[i:])
        if any(suffix.startswith(prefix) for prefix in KNOWN_REMOTE_PREFIXES):
            return True
    return False


def is_local_model(
    model_id: str | None,
    api_base: str | None = None,
    local_prefixes: list[str] | None = None,
) -> bool:
    """Classify whether a model call stays on local/LAN infrastructure.

    Known remote/cloud markers are rejected even if wrapped with a local prefix
    (e.g. ``local/anthropic/claude``). Loopback hosts (``127.0.0.1``,
    ``localhost``, ``::1``) may host a gateway like Magpie on any port, so they
    default to remote (fail-closed) unless ``model_id`` explicitly matches a
    local prefix. Only strict RFC1918 (or IPv6 ULA) endpoints are treated as
    LAN infrastructure; ``198.18.0.0/15`` (benchmark/fake-ip) is excluded.
    """
    mid = (model_id or "").strip().lower()

    if _matches_known_remote(mid):
        return False

    if local_prefixes is None:
        prefixes = [p.lower() for p in DEFAULT_LOCAL_PREFIXES]
    else:
        prefixes = [
            item.strip().lower()
            for item in local_prefixes
            if isinstance(item, str) and item.strip()
        ]

    host: str | None = None
    if api_base and isinstance(api_base, str):
        parsed = urlparse(api_base.strip())
        host = parsed.hostname
        if not host:
            return False
        # Public / non-loopback / non-RFC1918 endpoints are never treated as local.
        if not _is_loopback_host(host) and not _is_rfc1918_host(host):
            return False

    if mid and any(mid.startswith(prefix) for prefix in prefixes):
        return True

    if host is not None:
        # Unknown model behind any loopback port defaults to remote (fail-closed).
        if _is_loopback_host(host):
            return False
        if _is_rfc1918_host(host):
            return True

    return False
