"""Helpers for keeping credentials out of persisted JSON configuration."""

from __future__ import annotations

from copy import deepcopy
from typing import Any


_SENSITIVE_KEYS = {
    "api_key",
    "apikey",
    "access_token",
    "refresh_token",
    "auth_token",
    "bearer_token",
    "authorization",
    "proxy_authorization",
    "password",
    "passwd",
    "secret",
    "client_secret",
    "auth_value",
    "credential",
    "credentials",
}
_SENSITIVE_SUFFIXES = (
    "_api_key",
    "_access_token",
    "_refresh_token",
    "_auth_token",
    "_password",
    "_secret",
    "_credential",
    "_credentials",
)
_REFERENCE_SUFFIXES = ("_env", "_ref", "_name", "_path")


def is_sensitive_config_key(key: object) -> bool:
    """Return whether a JSON key normally contains credential material.

    Environment-variable names and opaque references are explicitly allowed;
    they identify a secret but do not contain its value.
    """

    normalized = str(key).strip().lower().replace("-", "_")
    if normalized.endswith(_REFERENCE_SUFFIXES):
        return False
    return normalized in _SENSITIVE_KEYS or normalized.endswith(_SENSITIVE_SUFFIXES)


def find_sensitive_config_paths(value: Any, prefix: str = "") -> list[str]:
    """List sensitive key paths without ever including their values."""

    paths: list[str] = []
    if isinstance(value, dict):
        for key, nested in value.items():
            path = f"{prefix}.{key}" if prefix else str(key)
            if is_sensitive_config_key(key):
                paths.append(path)
            else:
                paths.extend(find_sensitive_config_paths(nested, path))
    elif isinstance(value, list):
        for index, nested in enumerate(value):
            path = f"{prefix}[{index}]" if prefix else f"[{index}]"
            paths.extend(find_sensitive_config_paths(nested, path))
    return paths


def scrub_sensitive_config(value: Any) -> tuple[Any, int]:
    """Return a deep copy with credential-bearing keys removed."""

    removed = 0

    def _scrub(nested: Any) -> Any:
        nonlocal removed
        if isinstance(nested, dict):
            result = {}
            for key, child in nested.items():
                if is_sensitive_config_key(key):
                    removed += 1
                    continue
                result[key] = _scrub(child)
            return result
        if isinstance(nested, list):
            return [_scrub(child) for child in nested]
        return deepcopy(nested)

    return _scrub(value), removed


def redact_sensitive_config(value: Any) -> Any:
    """Return a deep copy safe to expose through an API response."""

    if isinstance(value, dict):
        return {
            key: (
                "[REDACTED]"
                if is_sensitive_config_key(key)
                else redact_sensitive_config(nested)
            )
            for key, nested in value.items()
        }
    if isinstance(value, list):
        return [redact_sensitive_config(nested) for nested in value]
    return deepcopy(value)
