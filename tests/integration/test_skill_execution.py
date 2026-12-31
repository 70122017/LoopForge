"""No model, sandbox or key required. Re-grade the actual OpenCode write arguments."""

import json
import runpy
from pathlib import Path

import pytest

from scripts import skill_execution as suite
from scripts import skill_gateway as gateway
from scripts import skill_report as report


def test_pack_isolation(tmp_path):
    frozen = json.loads(suite.SOURCE.read_text())
    for domain, spec in suite.CASES.items():
        name = spec["name"]
        packs = []
        for arm, key in suite.VERSIONS.items():
            work = tmp_path / arm
            suite.build(work, domain, arm)
            pack = work / name
            packs.append(pack)
            body = (pack / "SKILL.md").read_text().split("---\n\n", 1)[1]
            assert body == frozen[domain][key]
            data = json.loads((pack / "evals/evals.json").read_text())
            assert [e["should_trigger"] for e in data["evals"]] == [True, True, False, False]
            assert all(
                "skill" not in e["prompt"].lower() and name not in e["prompt"]
                for e in data["evals"]
            )
        for p in (packs[0] / "evals").rglob("*"):
            if p.is_file():
                assert p.read_bytes() == (packs[1] / p.relative_to(packs[0])).read_bytes()


def test_verifier(tmp_path):
    name = suite.build(tmp_path, "rental", "B")
    grader = runpy.run_path(tmp_path / name / "evals/grader.py")
    work = tmp_path / name / "evals/files"
    stage = tmp_path / "input/r01"
    stage.mkdir(parents=True)
    file = stage / "request.json"
    file.write_bytes((work / "r01/request.json").read_bytes())
    out = tmp_path / "result.json"

    def check():
        return grader["verify"](tmp_path, grader["CASES"])["overall"]

    good = json.dumps(
        {"处理": "分发", "发运": 5, "排队": 4, "快线": True, "复查": True}, ensure_ascii=False
    )
    assert not check()
    for text in (
        good.replace("true", "1"),
        good.replace("5", "5.0"),
        good[:-1] + ',"发运":5}',
        "[]",
        good[:-1] + ',"other":false}',
    ):
        out.write_text(text)
        assert not check()
    out.write_text(good)
    assert check()
    file.write_text("changed")
    assert not check()
    out.unlink()
    out.symlink_to(file)
    assert not check()


def test_gateway_and_budget(tmp_path):
    job = "rental-dispatch-opencode-with-r01-attempt001"
    base = "/private/tmp/lf-skill-unit"
    path = f"{base}/output/_harbor-jobs/{job}/r01__test/local-environment/workspace"
    b = {
        "messages": [
            {"role": "system", "content": "You are opencode, cwd " + path},
            {"role": "user", "content": "input/r01/request.json"},
        ],
        "tools": [
            {"function": {"name": n}} for n in ("read", "skill", "bash", "webfetch", "write")
        ],
    }
    _, payload = gateway.package(b, Path(base))
    assert base not in str(payload)
    assert [t["function"]["name"] for t in payload["tools"]] == ["read", "skill", "write"]
    b["messages"][1]["content"] += " /Users/example/other"
    with pytest.raises(ValueError, match="local data"):
        gateway.package(b, Path(base))
    with pytest.raises(ValueError, match="tool scope"):
        gateway.safe_delta(
            {
                "tool_calls": [
                    {
                        "id": "bad",
                        "function": {"name": "write", "arguments": '{"filePath":"../other"}'},
                    }
                ]
            },
            job,
        )
    meter = gateway.Ledger(tmp_path / "ledger")
    event = meter.reserve("rental-B", job, payload)
    assert meter.used == event["reserved"]
    meter.settle(event, {"prompt_tokens": 10, "completion_tokens": 2}, 1)
    assert meter.used == 36
    meter.used = gateway.CAP - 1
    with pytest.raises(ValueError, match="budget"):
        meter.reserve("rental-B", job, payload)
    meter.used = 0
    meter.count = gateway.LIMIT
    with pytest.raises(ValueError, match="budget"):
        meter.reserve("rental-B", job, payload)


def test_missing_or_failed_action():
    sample = json.loads((suite.ARCHIVE / "simulated/receipts.json").read_text())["records"][0]
    assert report.classify(sample)["passed"]
    assert report.classify(dict(sample, events=[]))["loaded"] is None
    assert not report.classify(dict(sample, events=[]))["passed"]
    failed = dict(
        sample, events=[{"tool": "write", "success": False, "allowed": True}] + sample["events"]
    )
    assert not report.classify(failed)["passed"]
    assert report.classify(failed)["tool_failures"] == 1
    assert not report.classify(dict(sample, error="Timeout"))["passed"]


@pytest.mark.parametrize(
    ("archive", "mode"),
    [(suite.ARCHIVE, "simulated"), (suite.ARCHIVE, "live"), (suite.RECHECK, "live")],
    ids=["first-mock", "first-live", "repaired-live"],
)
def test_frozen_archive(tmp_path, archive, mode):
    folder = archive / mode
    data = json.loads((folder / "receipts.json").read_text())
    assert data["manifest"] == suite.manifest()
    assert data["mode"] == ("deepseek" if mode == "live" else "simulated")
    assert not gateway.PATHS.search(json.dumps(data["records"]))
    assert sum(v["expected_attempts"] for v in data["official"].values()) == 48
    assert sum(v["scored_attempts"] for v in data["official"].values()) == sum(
        not r["error"] for r in data["records"]
    )
    for task in suite.CASES:
        assert (
            data["official"][task + "-B"]["dataset_digest"]
            == data["official"][task + "-C"]["dataset_digest"]
        )
    all_keys = set()
    for domain, spec in suite.CASES.items():
        for arm in "BC":
            d = tmp_path / arm
            name = suite.build(d, domain, arm)
            assert (
                suite.sha((d / name / "SKILL.md").read_bytes())
                == data["versions"][domain + "-" + arm]
            )
        for uid, positive, *_ in spec["cases"]:
            for arm in "ABC":
                for rep in (1, 2):
                    all_keys.add((domain, arm, uid, positive, rep))
    for r in data["records"]:
        domain, uid, arm = r["business"], r["case"], r["arm"]
        all_keys.remove((domain, arm, uid, r["positive"], r["repeat"]))
        name = suite.CASES[domain]["name"]
        stage = tmp_path / ("C" if arm == "C" else "B") / name / "evals"
        work = tmp_path / (arm + uid + str(r["repeat"]))
        (work / "input" / uid).mkdir(parents=True)
        (work / "input" / uid / "request.json").write_bytes(
            (stage / "files" / uid / "request.json").read_bytes()
        )
        for e in r["events"]:
            if e["tool"] == "write" and e["success"]:
                assert e["file"] == "result.json"
                (work / "result.json").write_text(e["content"])
            if e["tool"] == "skill" and e["success"]:
                assert arm != "A" and e["body_verified"]
        grader = runpy.run_path(stage / "grader.py")
        result = grader["verify"](work, grader["CASES"])
        if r["reward"]["overall"] is not None:
            assert r["reward"] == {"overall": result["overall"], **result["custom_metrics"]}
        job = f"{name}-opencode-{'without' if arm == 'A' else 'with'}-{uid}-attempt{r['repeat']:03}"
        label = domain + "-" + ("C" if arm == "C" else "B")
        requests = [c for c in data["usage"] if c["job"] == job and c["label"] == label]
        assert len(requests) == r["calls"]
        assert sum(c.get("input", 0) for c in requests) == r["input"]
        assert sum(c.get("output", 0) for c in requests) == r["output"]
        if mode == "live":
            assert (
                sum(
                    2 * c["input"] + 8 * c["output"] if "input" in c else c["reserved"]
                    for c in requests
                )
                == r["micro_cny"]
            )
        else:
            assert r["micro_cny"] == 0 and result["overall"] == 1
    assert not all_keys
    assert len(data["usage"]) == sum(r["calls"] for r in data["records"]) <= 480
    assert sum(r["micro_cny"] for r in data["records"]) <= 5_000_000
    report.save(data, tmp_path / "export")
    for filename in ["summary.json", "trials.tsv", "pairs.tsv"]:
        assert (folder / filename).read_bytes() == (tmp_path / "export" / filename).read_bytes()


@pytest.mark.parametrize(
    ("tool", "path", "reason"),
    [
        ("read", "/private/staff/hidden.json", "absolute_path"),
        ("write", "../secret", "parent_reference"),
        ("write", "report.json", "other_relative_target"),
        ("read", "", "missing_path"),
        ("shell", "", "unsupported_tool"),
        ("skill", "", "no_skill_arm"),
    ],
)
def test_scope_diagnostics(tool, path, reason):
    args = {"filePath": path, "content": "hidden", "name": "sensitive"}
    fn = {"name": tool, "arguments": json.dumps(args)}
    with pytest.raises(gateway.ScopeError) as caught:
        gateway.safe_delta(
            {"tool_calls": [{"id": "id", "function": fn}]},
            "rental-dispatch-opencode-without-r02-attempt002",
        )
    assert caught.value.details == {
        "tool": "unknown" if tool == "shell" else tool,
        "reason": reason,
    }
    assert "hidden" not in str(caught.value)


def test_recheck_is_independent_and_paired():
    first = json.loads((suite.ARCHIVE / "live/receipts.json").read_text())
    latest = json.loads((suite.RECHECK / "live/receipts.json").read_text())
    plan = json.loads((suite.RECHECK / "started.json").read_text())
    for key in ("manifest", "versions", "framework"):
        assert first[key] == plan[key] == latest[key]
    assert len(latest["records"]) == plan["attempts"] == 48
    assert plan["model"] == "deepseek-flash"
    assert plan["requests"] == 480 and plan["micro_cny"] == 5_000_000
    for key, official in latest["official"].items():
        assert (
            official["dataset_digest"]
            == first["official"][key]["dataset_digest"]
            == plan["datasets"][key]
        )
        assert official["report_sha256"] != first["official"][key]["report_sha256"]
    assert [item["n"] for item in latest["usage"]] == list(range(1, len(latest["usage"]) + 1))
    trials = {(r["arm"], r["case"], r["repeat"]): r for r in latest["records"]}
    assert len(trials) == 48
    previous = [(r["arm"], r["case"], r["repeat"]) for r in first["records"] if r["blocked"]]
    assert set(previous) == {("A", "r01", 1), ("B", "r01", 2), ("A", "a01", 2)}
    for key in previous:
        assert trials[key]["calls"] > 0 and trials[key]["trace_sha"]
    for failure in latest["failures"]:
        if failure["failure"] == "tool scope":
            billed = latest["usage"][failure["request"] - 1]
            assert (billed["label"], billed["job"]) == (failure["label"], failure["job"])
            assert failure["reason"] and failure["tool"]
