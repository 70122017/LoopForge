"""No provider calls. Freeze denominators as well as the reported outcomes."""

import pytest

from packages.benchmark import skillopt_three_audit as audit
from packages.optimizers.skillopt_runtime import ARCHIVE


def test_rental_boundary():
    q = (
        "库房异步复核。已付押金；前单还缺9台，本次计划租7台；"
        "共登记21台，送修7台中已有2台恢复。另有4台被借出，其中1台也列入送修；普通件；可以先交一部分。"
    )
    assert audit.rental_label(q) == {
        "发运": 4,
        "排队": 3,
        "处理": "分发",
        "快线": False,
        "复查": True,
    }
    assert audit.rental_label(q.replace("可以先交一部分", "只接受一次交齐"))["处理"] == "候补"
    assert audit.rental_label(q.replace("前单还缺9台", "前单还缺13台"))["处理"] == "候补"


@pytest.mark.skipif(
    not ARCHIVE.exists()
    or not all((audit.DATA / d / "receipts.json.gz").exists() for d in audit.SERIES),
    reason="requires pinned SkillOpt and six local receipt archives",
)
def test_archived_decisions_and_cases():
    pytest.importorskip("skillopt")
    tables, total = audit.review()
    assert total == 1607
    assert len(tables["gates"][1]) == 87
    admissions = [r for r in tables["gates"][1] if r[2] != "direct" and r[4].startswith("accept")]
    assert (len(admissions), sum(r[7] > 0 for r in admissions)) == (24, 19)
    paths = [r for r in tables["paths"][1] if r[3] == "-r2"]
    assert len(paths) == 22 and sum(r[4] for r in paths) == sum(r[6] > 0 for r in paths) == 7
    answers = [r for r in tables["partial"][1] if r[1] == "test"]
    assert len({(r[0], r[2]) for r in answers}) == 39
    assert len(answers) == 203 and not any(r[-1] for r in answers)
    assert sum(r[6] == r[8] for r in answers) == 1
    assert len(tables["same_seed"][1]) == 96
    assert sum(r[4] for r in tables["same_seed"][1]) == 6
    assert any(
        r[0] == audit.SERIES[-1] and r[2] == "official" and r[4:6] == [285, 0]
        for r in tables["parse"][1]
    )
