"""Track C (Protocol): Trust Lattice, layered memory, MCP router, skills, adaptation & epoch GC."""

from fom.protocol.adaptation import CATEGORIES, RegretLedger
from fom.protocol.epoch_gc import EpochGC
from fom.protocol.limb import LimbWorkshop
from fom.protocol.mcp_client import MCPManager
from fom.protocol.memory import LayeredMemory, global_home
from fom.protocol.plugins import (
    PluginManager,
    discover_external_agent_settings,
    migrate_external_agent_settings,
    migrate_legacy_workflows,
)
from fom.protocol.proprioception import (
    ProprioceptionStore,
    SessionSensor,
    classify_steering_scope,
)
from fom.protocol.reflexes import ReflexRegistry
from fom.protocol.skills import SkillsLoader
from fom.protocol.trust import (
    TaintRegistry,
    TrustLevel,
    assert_can_promote,
    combine_trust,
    mark_tainted,
    origin_to_level,
)
from fom.protocol.vectors import (
    DualVectorStore,
    LocalFeatureEmbedder,
    ProviderEmbedder,
    dispatch_vector_action,
)

__all__ = [
    "CATEGORIES",
    "DualVectorStore",
    "EpochGC",
    "LayeredMemory",
    "LimbWorkshop",
    "LocalFeatureEmbedder",
    "MCPManager",
    "PluginManager",
    "ProprioceptionStore",
    "ProviderEmbedder",
    "ReflexRegistry",
    "RegretLedger",
    "SessionSensor",
    "SkillsLoader",
    "TaintRegistry",
    "TrustLevel",
    "assert_can_promote",
    "classify_steering_scope",
    "combine_trust",
    "discover_external_agent_settings",
    "dispatch_vector_action",
    "global_home",
    "mark_tainted",
    "migrate_external_agent_settings",
    "migrate_legacy_workflows",
    "origin_to_level",
]
