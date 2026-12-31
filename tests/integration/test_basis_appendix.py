"""Offline provenance and field attribution for the four archived basis-01 trajectories."""

import asyncio
import csv
from collections import Counter

import httpx
import pytest

from packages.benchmark import basis_appendix as audit
from packages.benchmark.materials import load


def rows(name):
    with (audit.ROOT.parent / f"basis-01-{name}.tsv").open(encoding="utf-8") as file:
        return list(csv.DictReader(file, delimiter="\t"))


def test_replay_and_exports_without_network(monkeypatch):
    pytest.importorskip("skillopt")

    def deny(*args, **kwargs):
        raise AssertionError("unexpected external request")

    monkeypatch.setattr(httpx.HTTPTransport, "handle_request", deny)
    monkeypatch.setattr(httpx.AsyncHTTPTransport, "handle_async_request", deny)
    tables = asyncio.run(audit.diagnose())
    for name, table in tables.items():
        assert audit.render(table) == (audit.ROOT.parent / f"basis-01-{name}.tsv").read_bytes()


def test_flush_follows_selection_and_rejection_can_supply_later_notes():
    notes = rows("notes")
    fresh = [r for r in notes if r["本条处理"] == "新增"]
    assert (len(notes), len(fresh)) == (164, 138)
    assert all(
        r["首次进入工作步"] == ("无" if r["产生步"] == "6" else str(int(r["产生步"]) + 1))
        for r in fresh
    )
    carried = [r for r in fresh if r["末稿含该提醒"] == "是"]
    assert len(carried) == 55
    assert all(int(r["首次进入入选步"]) > int(r["产生步"]) for r in carried)
    assert Counter((r["业务"], r["反馈"]) for r in carried if r["官方决定"] == "reject") == {
        ("报名", "plain"): 9,
        ("印刷", "basis"): 17,
    }
    (seat,) = [r for r in carried if r["提醒"].startswith("有效席位必须按")]
    assert seat["反思回执"] == "43" and seat["来源"] == "success"
    assert "D22" in seat["反思可见开发题"].split(",")
    assert seat["首次进入入选步"] == "2"
    steps = rows("steps")
    assert len(steps) == 24
    assert [(r["业务"], r["反馈"], r["步"]) for r in steps if r["工作作答"] == "复用"] == [
        ("印刷", "basis", "2")
    ]


def test_accepted_losses_and_independent_holdout_snapshots():
    losses = [
        r
        for r in rows("losses")
        if r["结果"] == "accepted" and r["分区"] == "开发" and r["项目"] != "整题"
    ]
    assert Counter(r["首次可见于"] for r in losses) == {"工作稿": 5, "候选（正文变）": 17}
    assert sum(r["后续入选首次恢复步"] != "未恢复" for r in losses) == 15
    printing = [r for r in losses if r["业务"] == "印刷" and r["反馈"] == "basis"]
    assert [
        (r["题号"], r["步"], r["首次可见于"]) for r in printing if r["题号"] in ("D22", "D09")
    ] == [("D09", "1", "候选（正文变）"), ("D22", "5", "候选（正文变）"), ("D09", "6", "工作稿")]

    report = load(audit.ROOT / "summary.json")
    for name, label in (("course", "报名"), ("print", "印刷")):
        for arm, summary in report["businesses"][name]["acceptance"]["arms"].items():
            pairs = [r for r in rows("holdout") if r["业务"] == label and r["反馈"] == arm]
            for key, col in (("final", "相对原稿误伤"), ("after_first", "相对首稿误伤")):
                actual = {(r["题号"], r["项目"]) for r in pairs if r[col] == "True"}
                expected = {(i, f) for i, fields in summary[key]["lost"].items() for f in fields}
                expected.update((i, "整题") for i in summary[key]["regressed"])
                assert actual == expected
            assert (
                sorted(
                    r["题号"] + "/" + r["项目"]
                    for r in pairs
                    if r["首稿修好后复发"] == "True" and r["项目"] != "整题"
                )
                == summary["snapshot_followup"]["relapsed"]
            )
