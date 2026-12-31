"""Read-only postmortem of the frozen custody run. No model calls or holdout inputs."""

from collections import Counter
from statistics import median

from pydantic import ValidationError

from packages.benchmark.g05_live import ROOT, require, usage
from packages.benchmark.g05_rules import alternatives, risky
from packages.benchmark.materials import canonical, digest, load
from packages.optimizers.instruction_evolution import PROPOSAL, _parse
from packages.optimizers.instruction_rules import Analysis, Proposals, screen

ARCHIVE = ROOT / "docs/checkpoints/2026-12-21/g05a-custody-live.json"
SEAL = "d8980d60989bf5aee3ac45a873668a87c7f113ef985e04e86b09f783c0b0834b"


def dev_projection(packet):
    """Search common conjunctions of up to three visible facts on D only."""
    require(all(row["id"].startswith("D") for row in packet["cases"]), "not development")
    groups = list(alternatives(packet))
    clean = []
    for group in groups:
        matches = [rule for rule in group if not any(risky(rule, row) for row in packet["cases"])]
        # Do not silently pick a winner if the data leave multiple explanations.
        require(len(matches) == 1, "no unique small rule for this group")
        clean.append(matches[0])
    require(0 < len(clean) <= 3, "unexpected number of groups")
    checked = screen(Proposals.model_validate({"rules": clean}), packet)
    return {
        "tested": sum(map(len, groups)),
        "safe_on_parent_branch": len(clean),
        "trials": checked["trials"],
    }


def audit(archive):
    result, receipts = archive["result"], archive["receipts"]
    require(digest(result) == archive["seal"]["sha256"] == SEAL, "changed result")
    require(digest(receipts) == result["ledger_hash"], "changed receipts")
    require(usage(receipts) == result["usage"], "changed usage")
    require(digest(archive["protocol"]) == result["protocol_hash"], "changed protocol")
    require(digest(archive["frozen"]) == result["freeze_hash"], "changed freeze")
    packet = archive["initial_feedback"]
    message = {"role": "user", "content": canonical(packet)}
    require(digest(message) == result["initial_feedback_hash"], "changed feedback")

    # Both analysis arms retained P0 throughout. Only in this case can their
    # proposals be screened against the same original developer answer sheet.
    for arm in ("B2", "C"):
        for attempt in result["methods"][arm]["attempts"]:
            require(attempt["parent"] == packet["parent_hash"], "different parent")
    errors, screened = {}, []
    for row in receipts:
        if row["arm"] not in ("B2", "C"):
            continue
        obj = _parse(row["content"])
        try:
            if row["role"] == "g05_edit":
                PROPOSAL.validate_python(obj)
            elif row["arm"] == "B2":
                Analysis.model_validate(obj)
            else:
                screened.extend(screen(Proposals.model_validate(obj), packet)["trials"])
        except ValidationError as exc:
            errors[str(row["n"])] = [
                {"field": err["loc"][-1], "error": err["type"]} for err in exc.errors()
            ]
    return {
        "schema_errors_by_request": errors,
        "C_rule_counts": dict(Counter(r["reason"] for r in screened)),
        "C_selected": [r for r in screened if r["reason"] == "selected"],
        "posthoc_D_only": dev_projection(packet),
        "median_request_ms": median(r["elapsed_ms"] for r in receipts),
        "sum_request_ms": sum(r["elapsed_ms"] for r in receipts),
    }


if __name__ == "__main__":
    data = load(ARCHIVE)
    computed = audit(data)
    require(computed == data["diagnosis"], "changed audit")
    print(canonical(computed))
