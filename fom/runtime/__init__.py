"""Track B (Runtime): OS sandboxing, Windows Job Object lifecycle, Checkpointing, and Budget/Loop breakers."""

from .budget import (
    BudgetExceededError,
    BudgetTracker,
    DoomLoopDetector,
    DoomLoopError,
    compute_cost_usd,
)
from .checkpoint import EXCLUDED_DIRS, CheckpointManager
from .db import (
    ApprovalNotifier,
    approval_notifier,
    atomic_write_json,
    configure_conn,
    mark_initialized,
    needs_init,
    now_iso,
    open_conn,
    pooled,
    read_json,
    reset_init_cache,
    stat_sig,
    use_conn,
)
from .guard import (
    DEFAULT_LOCAL_PREFIXES,
    KNOWN_REMOTE_PREFIXES,
    PathGuard,
    is_local_model,
)
from .job_object import JobObjectHandle, attach_subprocess, create_job
from .redact import REDACTED, redact_obj, redact_text
from .text_index import IndexCache, MemoryInvertedIndex, tokenize

__all__ = [
    "ApprovalNotifier",
    "BudgetExceededError",
    "BudgetTracker",
    "CheckpointManager",
    "DEFAULT_LOCAL_PREFIXES",
    "DoomLoopDetector",
    "DoomLoopError",
    "EXCLUDED_DIRS",
    "IndexCache",
    "JobObjectHandle",
    "KNOWN_REMOTE_PREFIXES",
    "MemoryInvertedIndex",
    "PathGuard",
    "REDACTED",
    "approval_notifier",
    "atomic_write_json",
    "attach_subprocess",
    "compute_cost_usd",
    "configure_conn",
    "create_job",
    "is_local_model",
    "mark_initialized",
    "needs_init",
    "now_iso",
    "open_conn",
    "pooled",
    "read_json",
    "redact_obj",
    "redact_text",
    "reset_init_cache",
    "stat_sig",
    "tokenize",
    "use_conn",
]
