"""Historical field and whole-case losses against the last accepted version."""

import asyncio
import csv
from collections import Counter

import httpx
import pytest

from packages.benchmark import rewrite_diagnosis as review


def read(suffix):
    with review.ROOT.with_name("rewrite-04" + suffix + ".tsv").open(encoding="utf-8") as stream:
        return list(csv.DictReader(stream, delimiter="\t"))


def test_archive_replay_cannot_call_provider(monkeypatch):
    pytest.importorskip("skillopt")

    async def forbid(*args, **kwargs):
        raise AssertionError("unexpected network request")

    monkeypatch.setattr(httpx.AsyncHTTPTransport, "handle_async_request", forbid)
    tables = asyncio.run(review.diagnose())
    for name, rows in tables.items():
        assert [dict(zip(rows[0], map(str, row), strict=True)) for row in rows[1:]] == read(
            "-" + name
        )
    assert Counter(row["结果"] for row in read("-steps")) == {
        "accepted": 13,
        "insufficient_gain": 10,
        "skip_no_rewrite": 1,
    }


def test_every_accepted_loss_matches_original_training_table():
    expected = []
    with (review.ROOT / "training-fields.tsv").open(encoding="utf-8") as stream:
        for r in csv.DictReader(stream, delimiter="\t"):
            path = r["入选步（0 为起点）"].split(" → ")
            errors = [
                set() if x == "全对" else {*x.split("、"), "整题"}
                for x in r["各步错误字段"].split(" → ")
            ]
            for i in range(1, len(path)):
                for key in errors[i] - errors[i - 1]:
                    fixed = next(
                        (path[j] for j in range(i + 1, len(path)) if key not in errors[j]), "未恢复"
                    )
                    expected.append(
                        (
                            r["业务"],
                            r["改法"],
                            r["分区"],
                            r["题号"],
                            path[i],
                            key,
                            fixed,
                            "是" if any(key in item for item in errors[: i - 1]) else "否",
                            "错" if key in errors[-1] else "对",
                        )
                    )
    names = [
        "业务",
        "改法",
        "分区",
        "题号",
        "步",
        "项目",
        "后续入选首次恢复步",
        "先前入选链已修复",
        "末稿",
    ]
    actual = [tuple(r[k] for k in names) for r in read("-losses") if r["结果"] == "accepted"]
    assert len(actual) == 157
    assert Counter(actual) == Counter(expected)


def test_later_losses_keep_joint_edits_and_unobserved_validation_separate():
    losses = [
        r
        for r in read("-losses")
        if r["结果"] == "accepted" and r["步"] != "1" and r["项目"] != "整题"
    ]
    train = [r for r in losses if r["分区"] == "开发"]
    assert Counter(r["首次可见于"] for r in train) == {
        "工作稿": 2,
        "候选（正文变）": 16,
        "候选（正文与附录同变）": 10,
    }
    assert [(r["题号"], r["项目"]) for r in train if r["首次可见于"] == "工作稿"] == [
        ("D09", "复核"),
        ("D12", "复核"),
    ]
    assert Counter(r["项目"] for r in train if r["后续入选首次恢复步"] == "未恢复") == {"复核": 8}
    assert all(r["工作稿"] == r["工作回执"] == "未测" for r in losses if r["分区"] == "验证")
