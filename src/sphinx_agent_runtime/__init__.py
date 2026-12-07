"""sphinx-agent-runtime: goal-driven agents with planning, tools and verification."""

from .budget import Budget
from .errors import (
    AllProvidersFailedError,
    ApprovalRequiredError,
    BudgetExceededError,
    ConfigurationError,
    IdempotencyConflictError,
    LeaseLostError,
    NotAuthorizedError,
    ProviderAuthError,
    ProviderError,
    ProviderQuotaError,
    ProviderRateLimitError,
    ProviderTransientError,
    SphinxRuntimeError,
    ToolError,
    ToolExecutionError,
    ValidationError,
    VerificationError,
)
from .memory import SessionMemory
from .providers import (
    Completion,
    ModelRouter,
    OpenAICompatibleProvider,
    Provider,
    ProviderRequest,
    ScriptedProvider,
)
from .retry import RetryPolicy
from .runtime import AgentRuntime
from .security import SandboxPolicy, SandboxViolation, mark_untrusted, resolve_under
from .state import MemoryRunStore, PostgresRunStore, RunStore, SqliteRunStore
from .tools import NotesStore, ToolContext, ToolRegistry, ToolSpec, builtin_tools
from .tools.files import files_tools
from .tools.shell import run_command, shell_tool
from .types import (
    Event,
    Goal,
    Message,
    Plan,
    PlanStep,
    RunRecord,
    RunStatus,
    StepRecord,
    StepStatus,
    ToolCall,
    ToolOutcome,
    ToolResult,
    VerificationResult,
)

__version__ = "0.2.0rc5"

__all__ = [
    "AgentRuntime",
    "AllProvidersFailedError",
    "ApprovalRequiredError",
    "Budget",
    "BudgetExceededError",
    "Completion",
    "ConfigurationError",
    "Event",
    "Goal",
    "IdempotencyConflictError",
    "LeaseLostError",
    "MemoryRunStore",
    "Message",
    "ModelRouter",
    "NotAuthorizedError",
    "NotesStore",
    "OpenAICompatibleProvider",
    "SphinxRuntimeError",
    "Plan",
    "PlanStep",
    "PostgresRunStore",
    "Provider",
    "ProviderAuthError",
    "ProviderError",
    "ProviderQuotaError",
    "ProviderRateLimitError",
    "ProviderRequest",
    "ProviderTransientError",
    "RetryPolicy",
    "RunRecord",
    "RunStatus",
    "SandboxPolicy",
    "SandboxViolation",
    "RunStore",
    "ScriptedProvider",
    "SessionMemory",
    "SqliteRunStore",
    "StepRecord",
    "StepStatus",
    "ToolCall",
    "ToolContext",
    "ToolError",
    "ToolExecutionError",
    "ToolOutcome",
    "ToolRegistry",
    "ToolResult",
    "ToolSpec",
    "ValidationError",
    "VerificationError",
    "VerificationResult",
    "files_tools",
    "mark_untrusted",
    "resolve_under",
    "run_command",
    "shell_tool",
    "builtin_tools",
]
