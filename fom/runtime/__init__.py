"""Track B (Runtime): OS sandboxing, Windows Job Object lifecycle, Checkpointing, and Budget/Loop breakers."""

from .budget import (
    BudgetExceededError,
    BudgetTracker,
    DoomLoopDetector,
    DoomLoopError,
    compute_cost_usd,
)
from .checkpoint import EXCLUDED_DIRS, CheckpointManager
from .guard import (
    DEFAULT_LOCAL_PREFIXES,
    KNOWN_REMOTE_PREFIXES,
    PathGuard,
    is_local_model,
)
from .job_object import JobObjectHandle, attach_subprocess, create_job
from .redact import REDACTED, redact_obj, redact_text

__all__ = [
    "BudgetExceededError",
    "BudgetTracker",
    "CheckpointManager",
    "DEFAULT_LOCAL_PREFIXES",
    "DoomLoopDetector",
    "DoomLoopError",
    "EXCLUDED_DIRS",
    "JobObjectHandle",
    "KNOWN_REMOTE_PREFIXES",
    "PathGuard",
    "REDACTED",
    "attach_subprocess",
    "compute_cost_usd",
    "create_job",
    "is_local_model",
    "redact_obj",
    "redact_text",
]
