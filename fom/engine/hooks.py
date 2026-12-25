"""Lifecycle hook manager for PreToolUse, PostToolUse, PreCompact, and Stop."""

from __future__ import annotations

from dataclasses import dataclass, field
from typing import Any, Callable

HOOK_EVENTS = ("PreToolUse", "PostToolUse", "PreCompact", "Stop")


@dataclass
class HookResult:
    """Outcome of running all hooks registered for an event."""

    blocked: bool = False
    reason: str | None = None
    payload: dict[str, Any] = field(default_factory=dict)


class HookManager:
    """Registers and runs ordered synchronous lifecycle hooks."""

    def __init__(self) -> None:
        self._hooks: dict[str, list[Callable[[dict[str, Any]], Any]]] = {
            ev: [] for ev in HOOK_EVENTS
        }

    def register(self, event: str, fn: Callable[[dict[str, Any]], Any]) -> None:
        if event not in self._hooks:
            raise ValueError(f"Unknown hook event {event!r}; expected one of {HOOK_EVENTS}")
        if not callable(fn):
            raise TypeError("Hook handler must be callable")
        self._hooks[event].append(fn)

    def clear(self, event: str | None = None) -> None:
        if event is None:
            for ev in HOOK_EVENTS:
                self._hooks[ev].clear()
        else:
            if event not in self._hooks:
                raise ValueError(f"Unknown hook event {event!r}")
            self._hooks[event].clear()

    def run(self, event: str, payload: dict[str, Any] | None = None) -> HookResult:
        if event not in self._hooks:
            raise ValueError(f"Unknown hook event {event!r}; expected one of {HOOK_EVENTS}")
        current = dict(payload or {})
        for fn in list(self._hooks[event]):
            try:
                res = fn(dict(current))
            except Exception as exc:
                return HookResult(
                    blocked=True,
                    reason=f"Hook {event} error: {exc}",
                    payload=current,
                )
            if res is None:
                continue
            if not isinstance(res, dict):
                continue
            if res.get("block") is True or res.get("blocked") is True:
                return HookResult(
                    blocked=True,
                    reason=str(res.get("reason") or f"Blocked by {event} hook"),
                    payload=current,
                )
            if isinstance(res.get("payload"), dict):
                current = dict(res["payload"])
            for key in ("arguments", "output", "message", "keep_recent", "reason"):
                if key in res:
                    current[key] = res[key]
        return HookResult(blocked=False, reason=None, payload=current)
