"""Restricted JSON import and self-contained, network-free review exports."""

import json
from pathlib import Path

from .materials import canonical, load, unique_object
from .review import Review, evaluate
from .review_sources import TEMPLATE, catalog, offline_plan, simulation

SIZE = 2 * 1024 * 1024


def imported(data: bytes):
    if len(data) > SIZE:
        raise ValueError("文件不能超过 2 MiB")
    plan = Review.model_validate(
        json.loads(data.decode("utf-8-sig"), object_pairs_hook=unique_object)
    )
    return evaluate(plan, note="根据导入的结果重新评分，题目来源和过程检查由提供方负责。")


def render(reports):
    template = Path(__file__).with_name("review_template.html").read_text(encoding="utf-8")
    payload = canonical({"reports": reports, "online": False, "template": load(TEMPLATE)})
    return template.replace("/*__DATA__*/", payload.replace("<", r"\u003c"))


def export(out: Path, *, input_file=None, run_dir=None, pair="C-A", expected_plan=None):
    if input_file:
        with input_file.open("rb") as stream:
            reports = [imported(stream.read(SIZE + 1))]
        if expected_plan is not None and expected_plan != reports[0]["plan_sha256"]:
            raise ValueError("评测计划与预先锁定的摘要不符")
    elif run_dir:
        reports = [simulation(offline_plan(run_dir, pair))]
    else:
        reports = catalog()
    html = render(reports)
    out.mkdir(parents=True, exist_ok=False)
    (out / "index.html").write_text(html, encoding="utf-8")
    (out / "review.json").write_text(
        json.dumps(reports, ensure_ascii=False, indent=2, allow_nan=False) + "\n", encoding="utf-8"
    )
    return reports
