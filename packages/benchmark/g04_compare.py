"""Shared prefix and direct comparison, independent of transport and acceptance."""

from packages.benchmark.isolated import deferred_search
from packages.optimizers.search_value import direct_decision, fingerprint, rewrite_once


def counts(ledger):
    targets = sum(tag == "classifier" for tag, _ in ledger)
    return {
        "target_calls": targets,
        "optimizer_calls": len(ledger) - targets,
        "units": sum(n for _, n in ledger),
    }


async def compare_search(body, client, train, validation):
    """Share exactly one GEPA prefix, one baseline validation and one direct edit."""
    grader = body.grader
    original = body.prompt_content
    trace, prompts, winner, stop = await deferred_search(body, client)
    first = trace["first_proposal"]
    first_text = prompts[first["delivered_id"]]
    rounds = trace["attempts"]
    usage = counts(client.ledger)
    if (
        fingerprint(first_text) != first["delivered_sha256"]
        or usage != rounds[-1]["cumulative_usage"]
        or counts(
            client.ledger[: sum(first["usage"][k] for k in ("target_calls", "optimizer_calls"))]
        )
        != first["usage"]
    ):
        raise ValueError("搜索快照或用量核对失败")
    vals = {
        b["candidate_id"]: dict(zip(b["case_ids"], b["scores"], strict=True))
        for b in trace["batches"]
        if b["partition"] == "validation"
    }
    baseline = vals[None]
    if any(set(row) != {c.ident for c in validation} for row in vals.values()):
        raise ValueError("验证题不匹配")
    search_end = len(client.ledger)
    client.stage = "direct"
    answers = {c.ident: (await client.answer(original, c.question))[0] for c in train}
    proposal, misses = await rewrite_once(
        client, original, body.optimization_goal, train, answers, grader
    )
    reason = "no_change"
    selected = original
    scores = baseline
    if proposal != original:
        scores = {
            c.ident: grader.grade((await client.answer(proposal, c.question))[0], c.reference)[0]
            for c in validation
        }
        reason = direct_decision(baseline, scores)
        if reason == "accepted":
            selected = proposal
    direct_cost = counts(client.ledger[search_end:])
    shared = trace["baseline_usage"]
    standalone = {key: direct_cost[key] + shared[key] for key in direct_cost}
    versions = {"P0": original, "S": selected, "G1": first_text, "GK": prompts[winner]}
    return {
        "versions": versions,
        "trace": trace,
        "winner": winner,
        "prompts": prompts,
        "stop": stop,
        "validation": vals,
        "direct_scores": scores,
        "direct": {
            "misses": misses,
            "reason": reason,
            "proposal": proposal,
            "exclusive": direct_cost,
        },
        "costs": {"P0": counts([]), "S": standalone, "G1": first["usage"], "GK": usage},
    }
