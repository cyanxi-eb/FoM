"""Track A (Engine): native Agent Execution Loop, Provider adapters, Context Manager, and Event Bus."""

from fom.engine.context import SPILL_THRESHOLD_BYTES, STATIC_SYSTEM_PROMPT, ContextManager, spill_if_large
from fom.engine.gateway import (
    GatewayKeyManager,
    SpineGateway,
    gateway_status,
    start_in_process_gateway,
    stop_in_process_gateway,
)
from fom.engine.hooks import HOOK_EVENTS, HookManager, HookResult
from fom.engine.loop import AgentLoop
from fom.engine.providers import ModelResponse, ProviderClient
from fom.engine.registry import VENDOR_PRESETS, ProviderRegistry
from fom.engine.router import ROUTING_STRATEGIES, ModelRouter
from fom.engine.service import (
    execute,
    get_session,
    list_events,
    list_sessions,
    resolve_approval,
    submit_steering,
)
from fom.engine.sessions_hub import SessionsHub
from fom.engine.store import SessionStore
from fom.engine.tools import STATIC_TOOLS, StaticToolRouter
from fom.engine.usage_ledger import UsageLedger

__all__ = [
    "AgentLoop",
    "ContextManager",
    "GatewayKeyManager",
    "HOOK_EVENTS",
    "HookManager",
    "HookResult",
    "ModelResponse",
    "ModelRouter",
    "ProviderClient",
    "ProviderRegistry",
    "ROUTING_STRATEGIES",
    "SPILL_THRESHOLD_BYTES",
    "STATIC_SYSTEM_PROMPT",
    "STATIC_TOOLS",
    "SessionStore",
    "SessionsHub",
    "SpineGateway",
    "StaticToolRouter",
    "UsageLedger",
    "VENDOR_PRESETS",
    "execute",
    "gateway_status",
    "get_session",
    "list_events",
    "list_sessions",
    "resolve_approval",
    "spill_if_large",
    "start_in_process_gateway",
    "stop_in_process_gateway",
    "submit_steering",
]
