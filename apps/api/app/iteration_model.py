"""Use the confirmed workbench provider for both the editor and the answering model."""

from apps.api.app import access
from apps.api.app import evaluation_online as online
from apps.api.app import evaluation_text as text
from apps.api.app import personal_models as personal
from packages.evaluation.archives import require
from packages.evaluation.skill_bundle import encode
from packages.loop_core.budget import ResourceBudgetExhausted
from packages.loop_core.llm_client import (
    LLMConfig,
    LLMOutputError,
    LLMProviderError,
    LLMUsage,
    LLMUsageError,
)

EDITOR_MAX_TOKENS = 4096


def measured_usage(route, clients, total_tokens):
    """Estimate with confirmed rates only if the two provider counters reconcile."""
    usage = [getattr(client, "total_usage", None) for client in clients]
    if not all(isinstance(u, LLMUsage) and u.reported for u in usage):
        return {}
    inputs = sum(u.input_tokens for u in usage)
    outputs = sum(u.output_tokens for u in usage)
    if inputs + outputs != total_tokens:
        return {}
    return {
        "input_tokens": inputs,
        "output_tokens": outputs,
        "estimated_micro_cny": personal.estimate(
            inputs, outputs, route.get("input_cny"), route.get("output_cny")
        ),
    }


def provider(db, actor_id, snapshot, authorization_id=None, *, source_run_id=None):
    """Resolve an execution grant, never a replacement for the historical evidence."""
    original = snapshot["api"]
    if "owner" in snapshot:
        require(actor_id == snapshot["owner"], "credential_unavailable")
        api = personal.available(db, actor_id, source_run_id=source_run_id).get(
            authorization_id or original["id"]
        )
        require(api is not None, "credential_unavailable")
        if authorization_id is not None:
            api.check_request(original)
        else:
            require(api.scope == "personal" and api.model_dump() == original, "provider_changed")
        personal.unlock(db, actor_id, api, source_run_id=source_run_id)
    else:
        require(authorization_id is None, "provider_changed")
        api = text.providers().get(original["id"])
        require(api and api.ready(), "provider_disabled")
        require(api.model_dump(exclude={"key_env"}) == original, "provider_changed")
    return api


def workbench_model(factory, snapshot, *, target=False, on_dispatch=None, spending=None):
    """No legacy credential resolution or URL override. Recheck access before every call."""
    route = snapshot["api"]
    user = snapshot["requester"]
    private = "owner" in snapshot

    def credentials():
        with factory() as db:
            require(access.can_submit(db, user, snapshot["project_id"]), "permission_revoked")
            if private:
                require(user == snapshot["owner"], "credential_unavailable")
                api = personal.Personal.model_validate(route)
                return api, personal.unlock(db, user, api, iteration=snapshot)
            api = provider(db, user, snapshot)
            return api, api.key()

    if snapshot.get("max_micro_cny") is not None and spending is None:
        raise ValueError("缺少已确认的运行预算")

    def exchange(payload):
        reservation = None
        try:
            api, key = credentials()
            data = text.provider_payload(api, payload)
            require(data["model"] == api.model and key, "provider_changed")
            require(not online.gw.PATHS.search(encode(data)), "provider_stopped")
            # A timeout after handing the request to the provider may still
            # expose the question. Local permission failures above do not.

            def dispatch(question):
                nonlocal reservation
                if private:
                    # Address resolution can block while access is revoked.
                    require(credentials()[1] == key, "credential_unavailable")
                if spending is not None:
                    reservation = spending.reserve(api, data, target=target, dispatch=on_dispatch)
                elif on_dispatch is not None:
                    on_dispatch(question)

            if private:
                raw = personal.exchange(api.endpoint, key, data, on_dispatch=dispatch)
            else:
                dispatch(data["messages"][-1]["content"])
                raw = text.send(api, data)
        except ResourceBudgetExhausted:
            raise
        except Exception:  # noqa: BLE001 - hide response bodies, model inputs and credentials
            raise LLMProviderError("工作台模型调用失败，请核对权限、模型可用性与返回格式") from None
        usage = LLMUsage.from_response(raw, api.model)
        if not usage.reported:
            raise LLMUsageError()
        if spending is not None:
            if reservation is None:
                raise LLMUsageError()
            spending.settle(reservation, usage, data[api.token_param])
        _, error = text.read_text(raw, key, target=target)
        if error:
            if target:
                raise LLMOutputError(error, usage)
            raise LLMProviderError("工作台模型未返回有效的改稿文本")
        return raw

    return LLMConfig(
        model_name=route["model"],
        api_base=route["endpoint"].removesuffix("/chat/completions"),
        max_tokens=route["max_tokens"]
        if target
        else snapshot.get("max_optimizer_tokens", EDITOR_MAX_TOKENS),
        exchange=exchange,
    )
