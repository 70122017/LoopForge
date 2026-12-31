"""Offline reviewer workflow. The site fixture denies sockets and subprocesses."""

import json
from io import BytesIO
from zipfile import ZipFile

import pytest
from openpyxl import Workbook

from apps.api.app import models as m
from apps.api.app.business_sheet import BASE, RAW
from apps.worker import evaluations as worker
from packages.evaluation import archives as ar
from tests.integration.test_evaluation_access import grant
from tests.integration.test_evaluation_access import team as team_fixture
from tests.integration.test_evaluation_jobs import PREVIEW, START
from tests.integration.test_evaluation_jobs import site as site_fixture
from tests.integration.test_evaluation_schedules import SOURCE, schedule

site = site_fixture
team = team_fixture
SHEET = "/api/evaluations/excel/review"
APPROVAL = "/api/evaluations/reviews/"
RULES = [
    {"name": "超发", "field": "发运", "kind": "high", "priority": "watch"},
    {"name": "少发", "field": "发运", "kind": "low", "priority": "watch"},
    {
        "name": "等款错误排队",
        "field": "排队",
        "kind": "high",
        "priority": "critical",
        "where": "处理",
        "equals": '"等款"',
    },
]
ROW = ["q1", "申请", "核算", "脱敏输入", 1, '{"发运": 2}', '{"发运": 1}', '{"发运": 2}']


def book(*rows):
    wb = Workbook()
    wb.active.append(BASE + RAW)
    for row in rows:
        wb.active.append(row)
    out = BytesIO()
    wb.save(out)
    return out.getvalue()


def execute(c, factory, data, rules, skills=None):
    result = c.post(SHEET, content=data)
    assert result.status_code == 200, result.text
    sheet = result.json()
    front = "---\nname: workbook-review\ndescription: 对照已有业务答卷\n---\n\n"
    files = {
        "SKILL.md": front + "原稿",
        "SKILL.v2.md": front + "第二稿",
        **(skills or {}),
        "config.yaml": f"version: 1\nbusiness: workbook\nmodel: imported\nrepeats: {sheet['repeats']}\ngrader: strict_json\n",
        "dataset.jsonl": sheet["dataset"],
    }
    result = c.post(
        PREVIEW,
        json={"project_id": 1, "name": "换稿", "mode": "imported", "files": files, "risks": rules},
    )
    assert result.status_code == 200, result.text
    p = result.json()
    assert p["preview"]["limits"] == {"requests": 0, "micro_cny": 0}
    lookup = {(r["case"], r["repeat"]): r for r in sheet["pairs"]}
    rows = [
        json.dumps({**t, "answer": lookup[t["case"], t["repeat"]][t["candidate"]]})
        for t in reversed(p["template"])
    ]
    result = c.post(
        START, json={"plan_id": p["plan_id"], "seal": p["seal"], "evidence_jsonl": "\n".join(rows)}
    )
    assert result.status_code == 202, result.text
    assert worker.work_once(factory) == "completed"
    return result.json()["run_id"]


def test_rental_review(team, monkeypatch):
    c, other, factory = team
    archive = ar.ROOT / "docs/checkpoints/2026-12-29/business-review/rental-review.zip"
    with ZipFile(archive) as z:
        data = z.read("review.xlsx")
        skills = {k: z.read(k).decode() for k in ("SKILL.md", "SKILL.v2.md")}
    rid = execute(c, factory, data, RULES, skills)
    url = APPROVAL + str(rid)
    assert other.post(url, json={}).status_code in (403, 404)
    assert grant(c, "viewer").status_code == 200
    assert other.post(url, json={}).status_code in (403, 404)
    export = other.get(f"/api/runs/{rid}/evaluation/export")
    assert export.status_code == 200
    assert all(
        s not in export.text for s in ('"references"', '"expected"', "等款错误排队", '"risk_rules"')
    )
    assert len(export.json()["trials"]) == 128
    assert all(
        export.json()["report"]["skill_sha"][k] == ar.digest(skills[f].encode())
        for k, f in (("V1", "SKILL.md"), ("V2", "SKILL.v2.md"))
    )
    assert grant(c, "reviewer").status_code == 200
    monkeypatch.setenv(
        "LOOPFORGE_EVAL_REVIEWERS",
        json.dumps({"member": {"projects": [1], "token": "temporary-test"}}),
    )
    assert other.post(url, json={}).status_code == 403
    report = other.post(url, json={"token": "temporary-test"}).json()
    assert [
        report["metrics"][k]
        for k in ("comparable", "fixed", "harmed", "fixed_fields", "harmed_fields")
    ] == [64, 10, 7, 38, 34]
    details = report["comparison"]
    pairs = details["pairs"]
    assert len(pairs) == 64
    assert [sum(p[s]["passed"] for p in pairs) for s in ("before", "after")] == [20, 23]
    assert [
        sum(list(p[s]["status"].values()).count("correct") for p in pairs)
        for s in ("before", "after")
    ] == [184, 188]
    for rule, expected in zip(RULES, [(64, 23, 5, 0, 18), (64, 14, 23, 12, 3), (8, 0, 4, 4, 0)]):
        hits = [
            (h["before"], h["after"]) for p in pairs for h in p["hits"] if h["name"] == rule["name"]
        ]
        assert (
            len(hits),
            sum(x for x, y in hits),
            sum(y for x, y in hits),
            hits.count((False, True)),
            hits.count((True, False)),
        ) == expected
    assert {
        (p["case"], p["repeat"])
        for p in pairs
        if any(h["name"] == "等款错误排队" and h["after"] for h in p["hits"])
    } == {(q, r) for q in ("q19", "q30") for r in (1, 2)}
    q7 = next(p for p in pairs if p["case"] == "q07")
    assert not q7["before"]["passed"] and not q7["after"]["passed"]
    assert q7["before"]["status"]["发运"] == "high" and q7["after"]["status"]["发运"] == "low"
    assert details["references"]["q07"]["发运"] == "2"
    assert {
        k
        for k, v in q7["before"]["status"].items()
        if v == "correct" and q7["after"]["status"][k] != "correct"
    } == {"复查", "快线", "处理"}
    monkeypatch.delenv("LOOPFORGE_EVAL_REVIEWERS")
    schedule(
        c,
        {
            "baseline_sha": c.get(SOURCE).json()["baseline_sha"],
            "interval_minutes": 60,
            "immediate": True,
        },
    )
    assert worker.work_once(factory) == "completed"
    assert c.post(APPROVAL + "2", json={}).json()["comparison"] == details
    with factory() as db:
        assert not db.query(m.EvaluationCharge).count()


def test_errors_and_invalid_direction(site):
    c, factory = site
    data = book(
        ROW[:6] + ['{"发运":"2","备注":0}', "不是 JSON"], ["q2", *ROW[1:6], "{}", '{"发运":2}']
    )
    rid = execute(c, factory, data, [RULES[0], {**RULES[0], "name": "发运有误", "kind": "error"}])
    a, b = c.post(APPROVAL + str(rid), json={}).json()["comparison"]["pairs"]
    assert a["before"]["status"] == {"发运": "wrong_type", "备注": "extra"}
    assert a["after"]["invalid"] == "不是 JSON"
    assert b["before"]["status"]["发运"] == "missing"
    assert a["hits"][0] == {"name": "超发", "before": None, "after": None}
    assert b["hits"][0] == {"name": "超发", "before": None, "after": False}
    assert b["hits"][1] == {"name": "发运有误", "before": True, "after": False}


def test_template_and_bad_rules(site):
    c, _ = site
    sheet = c.post(SHEET, content=c.get(SHEET).content).json()
    assert json.loads(sheet["pairs"][0]["V1"]) == {"数量": 5, "状态": "齐全"}
    files = {
        "SKILL.md": "---\nname: sample\ndescription: 核对\n---\n原稿",
        "dataset.jsonl": sheet["dataset"],
        "config.yaml": "version: 1\nbusiness: workbook\nmodel: imported\nrepeats: 1\ngrader: strict_json\n",
    }
    files["SKILL.v2.md"] = files["SKILL.md"] + "更新"
    for rules in ([RULES[0]], [{**RULES[0], "field": "状态"}], [{**RULES[0], "field": "数量"}] * 2):
        response = c.post(
            PREVIEW,
            json={
                "new_project": "测试",
                "name": "核对",
                "mode": "imported",
                "files": files,
                "risks": rules,
            },
        )
        assert response.status_code == 422
        message = response.json()["detail"]
        assert "风险" in message or message.startswith("偏高")
    assert len(c.get("/api/projects").json()) == 1


@pytest.mark.parametrize(
    ("row", "hint"),
    [
        (ROW, "重复"),
        (ROW[:4] + [3] + ROW[5:], "缺少第 2 遍"),
        (ROW[:4] + [2, '{"发运":3}'] + ROW[6:], "参考答案"),
        (["q2", *ROW[1:-1], None], "第二稿"),
        (["q2", *ROW[1:-1], "=3+1"], "第 8 列"),
        (["q2", *ROW[1:5], "[]", *ROW[6:]], "单层"),
    ],
)
def test_bad_sheet(site, row, hint):
    c, _ = site
    response = c.post(SHEET, content=book(ROW, row))
    assert response.status_code == 422 and hint in response.json()["detail"]


def test_spreadsheet_types_and_unicode(site):
    c, _ = site
    wb = Workbook()
    wb.active.append(
        BASE + ["参考·数量", "原稿·数量", "第二稿·数量", "参考·快线", "原稿·快线", "第二稿·快线"]
    )
    wb.active.append(["a", "单据", "多行\u2028问题", "金额", 1, 0, "0", None, True, False, True])
    out = BytesIO()
    wb.save(out)
    sheet = c.post(SHEET, content=out.getvalue()).json()
    assert len(sheet["dataset"].splitlines()) == 1
    assert sheet["fields"] == {"数量": ["0"], "快线": ["true"]}
    assert json.loads(sheet["pairs"][0]["V1"]) == {"数量": "0", "快线": False}
    assert json.loads(sheet["pairs"][0]["V2"]) == {"快线": True}
    # Order changes are harmless but bool and int must never compare equal.
    a = ROW[:5] + ['{"a":1,"b":2}'] + ROW[6:]
    b = ROW[:4] + [2, '{"b":2,"a":1}'] + ROW[6:]
    assert c.post(SHEET, content=book(a, b)).status_code == 200
    b[5] = '{"a":true,"b":2}'
    assert c.post(SHEET, content=book(a, b)).status_code == 422
