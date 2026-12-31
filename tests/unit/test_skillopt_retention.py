"""Evidence belongs to a particular tested draft on a particular working copy."""

import pytest

from packages.optimizers.skillopt_retention import selected_edits, selected_outcomes, sha


def trial_step():
    items = [{"instruction": "first"}, {"instruction": "second"}]

    def trial(i, answer):
        return {
            "proposal": items[i],
            "status": "measured",
            "draft": f"draft {i}",
            "answers": [answer],
            "development": {
                "net": 1 - i,
                "fixed": [] if i else ["D9"],
                "regressed": [],
                "restored_checks": [] if i else [["D9", "/b"]],
                "lost_checks": [["D9", "/a"]] if i else [],
            },
        }

    return {
        "working_development": {"examples": {"D9": {"reference": "right"}}},
        "merged_suggestions": items,
        "ranking": {"selected_indices": [1, 0]},
        "verification": {
            "parent_sha256": sha("working"),
            "trial_keys": ["D9"],
            "pool_witnesses": {},
            "trials": [trial(1, "wrong")],
            "pool_trials": [trial(0, "right")],
            "pool_evidence": [
                {"source": "pool_trials", "trial": 1, "index": 0, "status": "measured"},
                {"source": "trials", "trial": 1, "index": 1, "status": "measured"},
            ],
            "merged": {
                "development": {
                    "fixed": [],
                    "regressed": [],
                    "restored_checks": [],
                    "lost_checks": [["D9", "/a"], ["D9", "/c"]],
                }
            },
        },
    }


def test_pool_order_conflicts_and_lost_repairs():
    step = trial_step()
    view = selected_edits(step, "working")
    assert [r["index"] for r in view["items"]] == [1, 0]
    assert "+draft 1" in view["items"][0]["diff"]
    assert view["conflicts"]["D9"] == {
        "reference": "right",
        "by_pool_index": {"1": "wrong", "0": "right"},
    }
    result = selected_outcomes(step, "formal")
    assert result["items"][0]["shared_losses"] == [("D9", "/a")]
    assert result["items"][1]["not_preserved"] == [("D9", "$"), ("D9", "/b")]
    assert result["new_losses"] == [("D9", "/c")]


def test_different_parent_or_different_proposal_cannot_inherit_evidence():
    step = trial_step()
    with pytest.raises(ValueError, match="工作版本"):
        selected_edits(step, "changed")
    step["merged_suggestions"][0] = {"instruction": "third"}
    view = selected_edits(step, "working")
    assert view["items"][1]["status"] == "unmatched"
    assert "diff" not in view["items"][1] and "net" not in view["items"][1]
    assert selected_outcomes(step, "formal")["new_losses"] is None
