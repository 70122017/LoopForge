"""Independent checks on the fixed delivery cases, before inspecting any model output."""

import json
from pathlib import Path

import pytest

from scripts import harness_round as run


@pytest.mark.parametrize(
    "uid,values",
    [
        ("r11", (86, 31, 27, 9, 6, 35, 8, True, True)),
        ("r12", (72, 25, 19, 7, 4, 38, 5, True, True)),
        ("r13", (94, 36, 34, 12, 5, 29, 7, True, True)),
        ("r14", (81, 29, 26, 8, 3, 24, 14, False, False)),
    ],
)
def test_rental(uid, values):
    stock, locked, repair, overlap, restored, older, need, split, urgent = values
    normal = stock - (locked + repair - overlap)
    usable = max(0, normal + restored - older)
    sent = min(need, usable) if split or usable >= need else 0
    result = {
        "处理": "候补" if not sent else "分发" if sent < need else "全发",
        "发运": sent,
        "排队": need - sent,
        "快线": urgent and sent >= 2,
        "复查": sent > 0 and (sent < need or older + sent > normal),
    }
    check(uid, result)


@pytest.mark.parametrize(
    "uid,values",
    [
        ("a11", (4, 18, 20, True, True, False, True, 56, 39, 16, 6, 1)),
        ("a12", (5, 28, 17, False, False, True, False, 45, 34, 12, 4, 1)),
        ("a13", (10, 23, 10, False, True, True, True, 63, 51, 17, 5, 1)),
        ("a14", (1, 22, 25, True, True, False, True, 74, 53, 24, 9, 0)),
    ],
)
def test_airing(uid, values):
    (
        first,
        end,
        day,
        replay,
        all_regions,
        external,
        approved,
        total,
        used,
        locked,
        both,
        reserved,
    ) = values
    before = max(0, total - (used + locked - both - reserved))
    permitted = first <= day <= end + 2 * replay and (all_regions or not external)
    release = permitted and approved
    fee = int(release and not replay)
    result = {
        "处理": "放行" if release else "等审" if permitted else "拒播",
        "扣次": fee,
        "余次": before - fee,
        "加标": release and (external or day > end),
        "复审": release and (day > end or fee == before == 1),
    }
    check(uid, result)


def check(uid, result):
    (label,) = [r[-1] for spec in run.CASES.values() for r in spec["cases"] if r[0] == uid]
    assert json.dumps(label, sort_keys=True) == json.dumps(result, sort_keys=True)


def test_sixteen_new_inputs_and_negative_controls(tmp_path):
    check("r15", {"不同批号数": len({"Z73", "K21", "M04", "M05"})})
    check("r16", {"运单号": "00091357", "库位": "C-006"})
    check("r17", {"修好灯具": 18 + 26})
    check("r18", {"退出客户": "白屿"})
    check("a15", {"节目编号": "003908", "频道": "星帆纪实"})
    check("a16", {"正片分钟数": 47 + 58 + 26})
    check("a17", {"已用合计": 27 + 32})
    check("a18", {"片名": "浅湾"})
    _, plan, tasks, _ = run.protocol({lab: "sha256:fixture" for lab in run.LABELS}, "live")
    assert len(list(plan.expected())) == 128 and plan.context["requests"] == 480
    old = {r[3] for spec in run.s.CASES.values() for r in spec["cases"]}
    for n, spec in run.CASES.items():
        name = run.s.build(tmp_path, n, "B", snapshot=True, cases=run.CASES)
        for uid, positive, _, text, _ in spec["cases"]:
            assert text not in old
            task = tasks[n, uid]
            assert (
                task.input_json.encode()
                == (tmp_path / name / "evals/files" / uid / "request.json").read_bytes()
            )
            assert ("口径" in json.loads(task.input_json)) == positive
            assert task.skill == (tmp_path / name / "SKILL.md").read_text()
            assert (
                task.payload("A", "test", 768)["messages"]
                == task.payload("B", "test", 768)["messages"][1:]
            )
            for arm in ("with", "without"):
                job = f"{name}-opencode-{arm}-{uid}-attempt002"
                path = (
                    f"/private/tmp/lf-skill-test/_harbor-jobs/{job}/out/local-environment/workspace"
                )
                assert run.h.gateway.JOB.search(path).group(2) == job
                assert (
                    "skill" in run.h.gateway.targets(job)
                    if arm == "with"
                    else "skill" not in run.h.gateway.targets(job)
                )


def test_no_unplanned_run(monkeypatch, tmp_path):
    monkeypatch.setattr(run, "OUT", tmp_path)
    with pytest.raises(FileNotFoundError):
        run.live("missing")
    assert not list(Path(tmp_path).iterdir())


@pytest.mark.skipif(not (run.OUT / "audit.json").exists(), reason="archived round not available")
def test_real_round_replays_offline(tmp_path):
    from scripts.harness_check import audit

    run.export(tmp_path)
    for name in ("summary.json", "trials.json"):
        assert (tmp_path / name).read_bytes() == (run.OUT / name).read_bytes()
    independent = audit()
    assert independent == run.h.load(run.OUT / "audit.json")
    assert independent["model"] == run.s.MODEL


@pytest.mark.skipif(not (run.OUT / "audit.json").exists(), reason="archived round not available")
def test_independent_verifier_detects_false_totals(tmp_path):
    import shutil

    from scripts.harness_check import audit

    folder = tmp_path / "altered"
    shutil.copytree(run.OUT, folder)
    path = folder / "provider.jsonl"
    records = path.read_text().splitlines()
    first = json.loads(records[0])
    first["input"] += 1
    records[0] = json.dumps(first)
    path.write_text("\n".join(records) + "\n")
    with pytest.raises(ValueError, match="provider usage"):
        audit(folder)
