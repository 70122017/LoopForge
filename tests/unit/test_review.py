"""No network, credentials, paid calls, or ignored historical run folders required."""

from copy import deepcopy

import pytest
from fastapi import FastAPI
from fastapi.testclient import TestClient
from pydantic import ValidationError

from apps.api.app.api.routes.evaluations import router
from packages.benchmark.__main__ import main
from packages.benchmark.materials import canonical, load
from packages.benchmark.review import Review, evaluate
from packages.benchmark.review_io import SIZE, imported, render
from packages.benchmark.review_sources import TEMPLATE, catalog


def sample():
    return {
        "title": "单位换算",
        "kind": "Skill",
        "model": "frozen",
        "baseline": "v1",
        "candidate": "v2",
        "cases": [
            {
                "id": "q",
                "family": "one",
                "expected": 1,
                "split": "holdout",
                "baseline": [{"answer": 0}],
                "candidate": [{"answer": 1}],
            }
        ],
    }


def assess(data):
    return imported(canonical(data).encode())


def test_historical_groups_and_cache_accounting():
    skill, prompt, finance, agent = catalog()
    assert [x["verdict"] for x in (skill, prompt, finance, agent)] == [
        "keep",
        "keep",
        "diagnostic",
        "demo",
    ]
    assert skill["splits"]["holdout"]["kept"] == 10
    assert skill["splits"]["dev"]["fixed"] == 1
    assert skill["splits"]["holdout"]["candidate"]["cost_cny"] == pytest.approx(0.0050452)
    assert sum(skill["splits"]["all"][k]["cost_cny"] for k in ("baseline", "candidate")) + skill[
        "extra"
    ]["rewrite"]["peak_estimate_cny"] == pytest.approx(0.02344104)
    p = prompt["splits"]["dev"]
    assert (p["planned"], p["paired"], p["kept"], p["regressed"], p["missing"]) == (6, 5, 5, 0, 1)
    assert p["candidate"]["cost_cny"] is None and p["candidate"]["known_cny"] > 0
    assert p["candidate"]["p95_ms"] == 30104 and p["baseline"]["flip_rate"] is None
    f = finance["splits"]["all"]
    assert (f["baseline"]["correct"], f["candidate"]["correct"], f["failed"]) == (28, 29, 1)
    assert agent["splits"]["all"]["planned"] == 36 and agent["repeats"] == 3


def test_only_complete_holdout_wins_can_be_reviewed():
    d = sample()
    assert assess(d)["verdict"] == "review"
    d["cases"][0]["split"] = "dev"
    assert assess(d)["verdict"] == "keep"
    d = sample()
    d["cases"].append(
        {
            "id": "older",
            "family": "other",
            "split": "regression",
            "expected": 1,
            "baseline": [{"answer": 1}],
            "candidate": [{"answer": 0}],
        }
    )
    assert assess(d)["verdict"] == "keep"
    d["cases"][1]["baseline"] = [{"answer": 0}]
    assert assess(d)["verdict"] == "review"
    d["cases"][1]["critical"] = True
    assert assess(d)["verdict"] == "keep"
    for mode in ("simulation", "diagnostic"):
        assert evaluate(Review.model_validate(sample()), source=mode)["verdict"] != "review"


def test_pair_by_repeat_and_not_by_file_order():
    d = sample()
    d["repeats"] = 2
    row = d["cases"][0]
    row["baseline"].append({"repeat": 2, "answer": 0})
    row["candidate"].insert(0, {"repeat": 2, "answer": 0})
    r = assess(d)
    m = r["splits"]["holdout"]
    assert [x["outcome"] for x in r["rows"]] == ["fixed", "failed"]
    assert m["net_pp"] == 50 and m["candidate"]["flip_rate"] == 1 and m["families"] == 1
    assert m["baseline"]["flip_rate"] == 0
    for policy in (
        {"min_fixed_families": 2},
        {"min_holdout_families": 2},
        {"min_gain_pp": 51},
        {"max_flip_rate": 0.5},
        {"max_p95_ms": 50},
        {"max_candidate_cny": 1},
    ):
        assert assess({**d, "policy": policy})["verdict"] == "keep"
    row["candidate"].pop()
    assert assess(d)["verdict"] == "keep"
    row["candidate"].clear()
    m = assess(d)["splits"]["all"]
    assert m["paired"] == 0 and m["missing"] == 2 and m["net_pp"] is None


def test_tool_checks_and_template_regression():
    d = load(TEMPLATE)
    result = assess(d)
    assert result["verdict"] == "keep"
    hold = result["splits"]["holdout"]
    assert (hold["fixed"], hold["regressed"], hold["net_pp"]) == (1, 1, 0)
    c = d["cases"][1]["candidate"][0]
    c["checks"] = {}
    assert assess(d)["splits"]["holdout"]["missing"] == 1
    c["checks"] = {"核对附件": True}
    d["policy"]["min_fixed_families"] = 1
    assert assess(d)["verdict"] == "review"
    d["policy"]["max_candidate_cny"] = 0.005
    assert assess(d)["verdict"] == "keep"


def test_reference_exact_and_numeric():
    d = sample()
    case = d["cases"][0]
    for value in [True, 1.0, "1"]:
        case["candidate"] = [{"answer": value}]
        assert assess(d)["verdict"] == "keep"
    case["expected"] = "yes"
    case["candidate"] = [{"answer": " yes "}]
    assert assess(d)["verdict"] == "keep"
    case["expected"] = 1
    d.update(grader="numeric", rel_tol=0.001)
    for value, verdict in [(True, "keep"), (1.0005, "review"), (100, "keep")]:
        case["candidate"] = [{"answer": value}]
        assert assess(d)["verdict"] == verdict


def test_reject_leaks_and_invalid_trials():
    d = sample()
    for invalid in (
        {"id": "q", "family": "new"},
        {"id": "other", "split": "dev"},
        {"id": "other", "candidate": [{"answer": 1}, {"answer": 2}]},
        {"id": "other", "candidate": [{"repeat": 2, "answer": 1}]},
        {"id": "other", "candidate": [{"passed": True}]},
    ):
        with pytest.raises(ValidationError):
            assess({**d, "cases": [*d["cases"], {**d["cases"][0], **invalid}]})
    with pytest.raises(ValueError):
        imported(b'{"input":1,"input":2}')


def test_cli_gate_lock_and_standalone(tmp_path):
    data = sample()
    src = tmp_path / "pair.json"
    src.write_text(canonical(data))
    original = assess(data)

    def run(name):
        return main(
            [
                "review",
                "--input",
                str(src),
                "--out",
                str(tmp_path / name),
                "--expect-plan",
                original["plan_sha256"],
                "--check",
            ]
        )

    assert run("ok") == 0 and run("ok") == 1
    assert '"online":false' in (tmp_path / "ok" / "index.html").read_text()
    data["cases"][0]["candidate"][0]["answer"] = 2
    src.write_text(canonical(data))
    assert run("no") == 3
    assert original["sha256"] != assess(data)["sha256"]
    data["cases"][0]["expected"] = 2
    src.write_text(canonical(data))
    assert run("changed") == 1 and not (tmp_path / "changed").exists()


def test_stateless_api_and_html_escaping():
    app = FastAPI()
    app.include_router(router)
    client = TestClient(app)
    assert client.get("/evaluations", follow_redirects=False).headers["location"] == "/#report"
    assert client.get("/api/evaluations/template").json() == load(TEMPLATE)
    old = client.get("/api/evaluations").json()
    d = deepcopy(sample())
    d["title"] = "</script><script>alert(123)</script>"
    endpoint = "/api/evaluations/review"
    result = client.post(endpoint, json=d)
    assert result.status_code == 200 and result.json()["source"] == "import"
    assert d["title"] not in render([result.json()])
    assert client.get("/api/evaluations").json() == old
    assert client.post(endpoint, json={"source": "live"}).status_code == 422
    assert client.post(endpoint, content=b"bad").status_code == 415
    assert (
        client.post(
            endpoint, content=b"x" * (SIZE + 1), headers={"Content-Type": "application/json"}
        ).status_code
        == 413
    )
