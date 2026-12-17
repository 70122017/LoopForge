"""Generic HTTP API adapter for connecting to unmodified AI applications."""

import time
from typing import Any

import httpx

from packages.adapters.errors import ADAPTER_REQUEST_ERRORS
from packages.adapters.protocol import (
    AdapterRequest,
    AdapterResponse,
    BaseAdapter,
    TraceData,
    UsageData,
)


class HttpAdapterConfig:
    """Configuration for the HTTP adapter."""

    def __init__(
        self,
        url: str,
        method: str = "POST",
        headers: dict | None = None,
        auth_header: str | None = None,
        auth_value: str | None = None,
        request_template: str | None = None,
        response_answer_path: str = "answer",
        response_trace_path: str | None = None,
        response_usage_path: str | None = None,
        timeout_seconds: int = 60,
    ):
        self.url = url
        self.method = method
        self.headers = headers or {"Content-Type": "application/json"}
        self.auth_header = auth_header
        self.auth_value = auth_value
        self.request_template = request_template
        self.response_answer_path = response_answer_path
        self.response_trace_path = response_trace_path
        self.response_usage_path = response_usage_path
        self.timeout_seconds = timeout_seconds

        if auth_header and auth_value:
            self.headers[auth_header] = auth_value


class HttpAdapter(BaseAdapter):
    """Generic HTTP adapter for unmodified AI applications.

    Maps the standard AdapterRequest to an HTTP call and maps the
    response back to AdapterResponse using configurable JSON paths.
    """

    def __init__(self, config: HttpAdapterConfig):
        self.config = config
        self._client: httpx.AsyncClient | None = None

    async def _get_client(self) -> httpx.AsyncClient:
        if self._client is None:
            self._client = httpx.AsyncClient(timeout=self.config.timeout_seconds)
        return self._client

    async def execute(self, request: AdapterRequest) -> AdapterResponse:
        client = await self._get_client()
        start = time.monotonic()

        # Build request body
        if self.config.request_template:
            body = self._apply_template(self.config.request_template, request)
        else:
            body = {
                "run_id": request.run_id,
                "case_id": request.case_id,
                "artifact_type": request.artifact_type,
                "artifact_content": request.artifact_content,
                "input": request.input,
            }

        try:
            response = await client.request(
                method=self.config.method,
                url=self.config.url,
                headers=self.config.headers,
                json=body,
            )
            response.raise_for_status()
            data = response.json()
            latency_ms = (time.monotonic() - start) * 1000

            return AdapterResponse(
                answer=self._get_nested(data, self.config.response_answer_path),
                trace=self._extract_trace(data),
                usage=self._extract_usage(data),
                latency_ms=latency_ms,
            )
        except ADAPTER_REQUEST_ERRORS as exc:
            latency_ms = (time.monotonic() - start) * 1000
            return AdapterResponse(
                # Exception messages from HTTP clients can contain a URL,
                # query-string credential, or header value. Preserve a useful
                # category without persisting those details.
                error=f"{type(exc).__name__}: target request failed",
                latency_ms=latency_ms,
            )

    async def health_check(self) -> bool:
        try:
            client = await self._get_client()
            response = await client.request(
                method="GET" if self.config.method == "POST" else self.config.method,
                url=self.config.url,
                headers=self.config.headers,
                timeout=10,
            )
            return response.status_code < 500
        except ADAPTER_REQUEST_ERRORS:
            return False

    async def close(self) -> None:
        if self._client is not None:
            await self._client.aclose()
            self._client = None

    @property
    def capabilities(self) -> dict:
        return {
            "traces": self.config.response_trace_path is not None,
            "usage": self.config.response_usage_path is not None,
            "latency": True,
            "tool_calls": self.config.response_trace_path is not None,
        }

    def _apply_template(self, template: str, request: AdapterRequest) -> dict:
        """Simple template substitution (MVP: just pass-through)."""
        return {
            "prompt": request.artifact_content,
            "question": request.input.get("question", ""),
            "timeout_ms": request.timeout_ms,
        }

    @staticmethod
    def _get_nested(data: dict, path: str, default=None) -> Any:
        """Get a nested value using dot-separated path."""
        keys = path.split(".")
        for key in keys:
            if isinstance(data, dict):
                data = data.get(key)
            else:
                return default
            if data is None:
                return default
        return data

    def _extract_trace(self, data: dict) -> TraceData | None:
        if not self.config.response_trace_path:
            return None
        trace_data = self._get_nested(data, self.config.response_trace_path)
        if trace_data is None:
            return None
        if not isinstance(trace_data, dict):
            raise TypeError("Expected trace to be an object")
        return TraceData(
            intent=trace_data.get("intent"),
            tool_calls=trace_data.get("tool_calls", []),
            field_mappings=trace_data.get("field_mappings", []),
            steps=trace_data.get("steps", []),
        )

    def _extract_usage(self, data: dict) -> UsageData | None:
        if not self.config.response_usage_path:
            return None
        usage_data = self._get_nested(data, self.config.response_usage_path)
        if usage_data is None:
            return None
        if not isinstance(usage_data, dict):
            raise TypeError("Expected usage to be an object")
        return UsageData(
            input_tokens=usage_data.get("input_tokens", 0),
            output_tokens=usage_data.get("output_tokens", 0),
        )
