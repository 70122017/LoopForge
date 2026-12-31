"""Exercise real framework hooks with archived answers and scripted edits only."""

import asyncio
import shutil
import socket
from dataclasses import replace
from pathlib import Path

import pytest

from apps.api.app.iteration_offline import verify_trace
from packages.evaluation.comparison import EvaluationResult, TrialKey
from packages.evaluation.iteration import development_progress, first_repairs, measure
from packages.evaluation.skill_bundle import encode, parse
from scripts.iteration_offline import EXAMPLE, simulate
from scripts.iteration_progress_replay import replay


@pytest.fixture(autouse=True)
def offline(monkeypatch):
    def blocked(*args, **kwargs):
        pytest.fail("unexpected network call")

    monkeypatch.setattr(socket.socket, "connect", blocked)


def sample(body, *fields):
    key = TrialKey("demo", "development", "one", 1, body)
    grades = {name: "correct" if name in fields else "wrong_value" for name in "abc"}
    return {("one", 1): EvaluationResult(key, "contract", len(fields) == 3, grades)}


def test_partial_losses_and_cached_streaks():
    base = sample("a", "a", "b")
    change = sample("b", "a", "c")
    fixed = sample("c", "a", "b", "c")
    report = development_progress([base, base, change, change], ["b"])
    assert report["by_case"]["one"] == {
        "lost_fields": ["b"],
        "critical_losses": ["b"],
        "gained_fields": ["c"],
        "consecutive_failures": 2,
    }
    assert report["vs_original"] == measure(base, change, ["b"])
    assert report["vs_original"]["harm_rate"] is None
    assert report["vs_original"]["harmed_both_failed"] == 1
    assert report["first_repairs"] is None
    assert first_repairs(base, change, change)["relapse_rate"] is None
    assert development_progress([fixed, change], ["b"])["vs_original"]["repair_rate"] is None
    # First admitted to the pool, yet never selected as parent.
    pooled = development_progress([base, base, change], ["b"], fixed)
    assert pooled["first_repairs"]["relapse_rate"] == 1
    assert pooled["consecutive_failures"] == 1


@pytest.mark.parametrize(
    "issue", ["validation", "locked_test", "repeat", "failed", "schema", "missing", "reference"]
)
def test_reject_unpaired_development(issue):
    before = sample("seed", "b")
    after = sample("draft", "a")
    item = after["one", 1]
    if issue in ("validation", "locked_test"):
        item.key = replace(item.key, partition=issue)
    elif issue == "repeat":
        item.key = replace(item.key, repeat=2)
    elif issue == "failed":
        item.status = "failed"
    elif issue == "schema":
        del item.fields["c"]
    elif issue == "reference":
        item.answer_sha = "changed"
    else:
        after.clear()
    with pytest.raises(ValueError):
        development_progress([before, after], ["b"])


def test_relapse_reaches_native_reflections_without_veto(tmp_path):
    pack = shutil.copytree(EXAMPLE, tmp_path / "library")
    spec = parse((pack / "simulation.json").read_text())
    spec["outputs"][spec["edits"][1]] = {"可领取": "放", "已过期": "取", "排队中": "等", "*": "取"}
    spec["rounds"] = 4
    spec["edits"].append(spec["edits"][-1])
    spec["target_limit"] = 100
    (pack / "simulation.json").write_text(encode(spec))
    data = pack / "dataset.jsonl"
    rows = [parse(line) for line in data.read_text().splitlines()]
    # More queue requests make draft 2 win on hard accuracy despite two regressions.
    for index in (2, 2, 5):
        rows.append({**rows[index], "id": f"extra{len(rows)}", "prompt": f"排队询问 {len(rows)}"})
    data.write_text("".join(encode(r) + "\n" for r in rows))
    out = tmp_path / "out"
    preview = asyncio.run(simulate(pack))
    asyncio.run(simulate(pack, out, preview["seal"]))
    result = parse((out / "training.json").read_text())
    for arms in result.values():
        for name, run in arms.items():
            step = run["steps"][2]
            assert step["parent"] == 2
            progress = step["development_progress"]
            assert progress["first_repairs"] == {"fixed": 1, "relapsed": 1, "relapse_rate": 1}
            assert progress["by_case"]["q01"]["harmed"]
            assert progress["by_case"]["q01"]["critical_losses"] == ["通知"]
            assert progress["by_case"]["q02"]["first_repair_relapsed"]
            assert progress["by_case"]["q02"]["vs_previous"]["harmed"]
            assert progress["vs_previous"]["net"] == 1
            messages = [
                e["messages"]
                for e in run["edits"]
                if e["round"] == 3 and e["stage"] in ("analyst", "direct", "gepa")
            ]
            text = "\n".join(m if isinstance(m, str) else m[1] for m in messages)
            for change in progress["by_case"].values():
                assert encode(change) in text
            if name == "gepa":
                assert "### development_progress" in text
            if name == "skillopt":
                assert "Failure reason: json_mismatch" in text
                assert any(
                    "Successful Trajectories" in m[1] and '"fixed": true' in m[1] for m in messages
                )
            assert run["final_development"]["first_repairs"]["relapsed"] == 0
            assert run["final_development"]["by_case"]["q02"]["recovered_after_relapse"]
            step["development_progress"]["by_case"].clear()
            with pytest.raises(ValueError, match="development evidence"):
                verify_trace(run, step["development_ids"])


def test_real_development_receipts():
    evidence = replay()
    rows = [r for business in evidence.values() for arm in business.values() for r in arm]
    assert len(rows) == 16
    assert [
        sum(r[key] for r in rows)
        for key in ("paired", "fixed", "harmed", "lost_fields", "lost_while_wrong")
    ] == [640, 88, 26, 135, 66]
    later = [r for r in rows if r["candidate_first_repairs"] is not None]
    assert len(later) == 9
    assert sum(r["candidate_first_repairs"]["relapsed"] for r in later) == 5
    assert sum(r["retained_first_repairs"]["relapsed"] for r in later) == 0
    saved = (
        Path(__file__).resolve().parents[2]
        / "docs/checkpoints/2026-12-29/iteration-adapter-p1/development.json"
    )
    assert parse(saved.read_text()) == evidence
