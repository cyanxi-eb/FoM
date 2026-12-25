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
    h = host.lower()
    if h == "localhost":
        return True
    try:
        ip = ipaddress.ip_address(h)
        return ip.is_loopback
    except ValueError:
        return False


def _is_loopback_or_lan_host(host: str) -> bool:
    h = host.lower()
    if h == "localhost":
        return True
    try:
        ip = ipaddress.ip_address(h)
        if ip.is_unspecified:
            return False
        return ip.is_loopback or ip.is_private
    except ValueError:
        return False


def is_local_model(
    model_id: str | None,
    api_base: str | None = None,
    local_prefixes: list[str] | None = None,
) -> bool:
    """Classify whether a model call stays on local/LAN infrastructure.

    Crucially, the Magpie gateway itself listens on ``127.0.0.1:3425``, so
    remote models routed through it (e.g. ``gs-ds/*``, ``codex/*``, ``gemini/*``,
    ``anthropic/*``, ``openai/*``) are NEVER treated as local.
    """
    mid = (model_id or "").strip().lower()
    prefixes = [p.lower() for p in DEFAULT_LOCAL_PREFIXES]
    if local_prefixes:
        for item in local_prefixes:
            if isinstance(item, str):
                cleaned = item.strip().lower()
                if cleaned:
                    prefixes.append(cleaned)

    if mid and any(mid.startswith(prefix) for prefix in prefixes):
        return True

    if mid and any(mid.startswith(prefix) for prefix in KNOWN_REMOTE_PREFIXES):
        return False

    if api_base and isinstance(api_base, str):
        parsed = urlparse(api_base.strip())
        host = parsed.hostname
        if not host:
            return False
        port = parsed.port
        # Unknown model behind the local Magpie gateway defaults to remote (fail-closed).
        if _is_loopback_host(host) and port in _MAGPIE_PORTS:
            return False
        if _is_loopback_or_lan_host(host):
            return True

    return False
