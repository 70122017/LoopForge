"""Process-local secret references for active optimization runs.

API credentials must not be persisted in ``Run.run_config``.  The web API
stores only opaque references there and keeps the corresponding values in this
short-lived, process-local registry for the lifetime of the background run.

The registry intentionally does not survive a process restart.  Durable jobs
must use an environment-backed secret reference (for example
``LOOPFORGE_GEPA_MODEL_API_KEY``) or an external secret manager.
"""

from __future__ import annotations

import os
import threading


_LOCK = threading.RLock()
_SECRETS: dict[str, str] = {}
_EXPIRY_TIMERS: dict[str, threading.Timer] = {}
_DEFAULT_TTL_SECONDS = 3600.0


def _expire_secret(reference: str) -> None:
    """Remove a secret after its bounded process-local lifetime."""

    with _LOCK:
        _SECRETS.pop(reference, None)
        _EXPIRY_TIMERS.pop(reference, None)


def _secret_ttl_seconds() -> float:
    raw_value = os.environ.get("LOOPFORGE_RUNTIME_SECRET_TTL_SECONDS", "")
    try:
        value = float(raw_value) if raw_value else _DEFAULT_TTL_SECONDS
    except ValueError:
        value = _DEFAULT_TTL_SECONDS
    return max(1.0, value)


def make_run_secret_ref(run_id: int, purpose: str) -> str:
    """Return an opaque, non-secret reference for one run credential."""

    if purpose not in {"optimizer", "target"}:
        raise ValueError("Unsupported run secret purpose")
    return f"run:{int(run_id)}:{purpose}"


def register_secret(reference: str, value: str) -> None:
    """Register a credential without logging or returning its value."""

    if not reference:
        raise ValueError("Secret reference cannot be empty")
    if not value:
        return
    with _LOCK:
        previous_timer = _EXPIRY_TIMERS.pop(reference, None)
        if previous_timer is not None:
            previous_timer.cancel()
        _SECRETS[reference] = value
        timer = threading.Timer(_secret_ttl_seconds(), _expire_secret, args=(reference,))
        timer.daemon = True
        _EXPIRY_TIMERS[reference] = timer
        timer.start()


def resolve_model_api_key(model_config: dict, *, default_env: str | None = None) -> str:
    """Resolve a model credential from an opaque reference or environment.

    Plaintext ``api_key`` fields are intentionally ignored. Legacy databases
    must be cleaned with ``scripts/scrub_persisted_secrets.py`` and resumed
    with an environment-backed credential.
    """

    reference = model_config.get("api_key_ref")
    if reference:
        with _LOCK:
            value = _SECRETS.get(str(reference), "")
        if value:
            return value

    env_name = model_config.get("api_key_env") or default_env
    if env_name:
        value = os.environ.get(str(env_name), "")
        if value:
            return value

    return ""


def clear_run_secrets(run_id: int) -> None:
    """Forget all process-local credentials associated with a finished run."""

    prefix = f"run:{int(run_id)}:"
    with _LOCK:
        for reference in [key for key in _SECRETS if key.startswith(prefix)]:
            _SECRETS.pop(reference, None)
            timer = _EXPIRY_TIMERS.pop(reference, None)
            if timer is not None:
                timer.cancel()

