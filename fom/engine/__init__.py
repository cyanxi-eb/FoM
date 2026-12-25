"""Track A (Engine): native Agent Execution Loop, Provider adapters, Context Manager, and Event Bus."""

from fom.engine.context import SPILL_THRESHOLD_BYTES, STATIC_SYSTEM_PROMPT, ContextManager, spill_if_large
from fom.engine.hooks import HOOK_EVENTS, HookManager, HookResult
from fom.engine.loop import AgentLoop
from fom.engine.providers import ModelResponse, ProviderClient
from fom.engine.service import (
    execute,
    get_session,
    list_events,
    list_sessions,
    resolve_approval,
    submit_steering,
)
from fom.engine.store import SessionStore
from fom.engine.tools import STATIC_TOOLS, StaticToolRouter

__all__ = [
    "AgentLoop",
    "ContextManager",
    "HOOK_EVENTS",
    "HookManager",
    "HookResult",
    "ModelResponse",
    "ProviderClient",
    "SPILL_THRESHOLD_BYTES",
    "STATIC_SYSTEM_PROMPT",
    "STATIC_TOOLS",
    "SessionStore",
    "StaticToolRouter",
    "execute",
    "get_session",
    "list_events",
    "list_sessions",
    "resolve_approval",
    "spill_if_large",
    "submit_steering",
]
