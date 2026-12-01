"""Unified adapter protocol for connecting to AI applications under test."""

from dataclasses import dataclass, field
from typing import Any, Optional


@dataclass
class AdapterRequest:
    """Standardized request sent to the target AI application."""

    run_id: str
    case_id: str
    artifact_type: str  # "prompt" or "skill"
    artifact_content: str
    input: dict[str, Any]  # e.g. {"question": "..."}
    timeout_ms: int = 60000


@dataclass
class AdapterResponse:
    """Standardized response from the target AI application."""

    answer: Optional[str] = None
    trace: Optional["TraceData"] = None
    usage: Optional["UsageData"] = None
    latency_ms: float = 0.0
    error: Optional[str] = None

    @property
    def is_error(self) -> bool:
        return self.error is not None


@dataclass
class TraceData:
    """Structured execution trace from the target application."""
    intent: Optional[str] = None
    tool_calls: list[dict] = field(default_factory=list)
    field_mappings: list[dict] = field(default_factory=list)
    steps: list[dict] = field(default_factory=list)


@dataclass
class UsageData:
    """Token usage information."""
    input_tokens: int = 0
    output_tokens: int = 0


class BaseAdapter:
    """Abstract base for all adapters."""

    async def execute(self, request: AdapterRequest) -> AdapterResponse:
        raise NotImplementedError

    async def health_check(self) -> bool:
        raise NotImplementedError

    async def close(self) -> None:
        """Release adapter-owned resources.

        Stateless adapters can inherit this no-op.  Network-backed adapters
        override it so the runner can close every adapter uniformly.
        """
        return None

    @property
    def capabilities(self) -> dict:
        """Return what this adapter can provide (traces, usage, etc.)."""
        raise NotImplementedError
