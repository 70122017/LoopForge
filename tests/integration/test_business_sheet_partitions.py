"""Automatic worksheets retain optional family assignments without changing the tasks."""

import json
from io import BytesIO

import pytest
from openpyxl import Workbook

from apps.api.app.business_sheet import BASE
from tests.integration.test_evaluation_auto import EXCEL
from tests.integration.test_evaluation_jobs import site as site_fixture

site = site_fixture


def workbook(*rows):
    book = Workbook()
    book.active.append([*BASE[:4], "分区", "参考·金额"])
    for number, (family, group) in enumerate(rows):
        book.active.append([f"q{number}", family, "核算退款", f"第{number}笔", group, number])
    stream = BytesIO()
    book.save(stream)
    return stream.getvalue()


def test_import_partitions(site):
    client, _ = site
    data = workbook(("原票", "开发"), ("替补", "验证"), ("团体", "验收"), ("团体", "独立验收"))
    response = client.post(EXCEL, content=data)
    assert response.status_code == 200, response.text
    sheet = response.json()
    assert sheet["partitions"] == {"原票": "train", "替补": "validation", "团体": "locked_test"}
    assert sheet["cases"] == 4
    assert [json.loads(row)["expected"] for row in sheet["dataset"].splitlines()] == [
        {"金额": n} for n in range(4)
    ]
    assert client.post(EXCEL, content=workbook(("原票", None))).status_code == 200


@pytest.mark.parametrize(
    "rows, detail",
    [
        ([("Group", "开发"), (" group ", "验证")], "题族"),
        ([("退款", "审批")], "分区"),
        ([("退款", None), ("验票", "验收")], "分区"),
    ],
)
def test_reject_ambiguous_partitions(site, rows, detail):
    client, _ = site
    response = client.post(EXCEL, content=workbook(*rows))
    assert response.status_code == 422
    assert detail in response.json()["detail"]
