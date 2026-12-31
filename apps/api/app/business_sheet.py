"""One offline comparison per row. Keep spreadsheet cell types and raw replies intact."""

import re

from fastapi import HTTPException

from packages.evaluation.comparison import fingerprint
from packages.evaluation.skill_bundle import encode, parse

BASE = ["题号", "题族", "题目", "输入", "遍次"]
RAW = ["参考答案", "原稿答卷", "第二稿答卷"]
ARMS = ("参考", "原稿", "第二稿")
PARTITIONS = {
    "开发": "train",
    "验证": "validation",
    "验收": "locked_test",
    "独立验收": "locked_test",
}


def reject(n, message):
    raise HTTPException(422, f"第 {n} 行{message}")


def field_names(header):
    if header[:5] != BASE:
        reject(1, "前五列应为 " + "、".join(BASE))
    if header[5:] == RAW:
        return []
    fields = []
    for i in range(5, len(header), 3):
        field = header[i].removeprefix("参考·").strip()
        if not field or field in fields or header[i : i + 3] != [a + "·" + field for a in ARMS]:
            reject(1, f"第 {i + 1} 列起请按参考·字段、原稿·字段、第二稿·字段分组，字段不可重复")
        fields.append(field)
    if not fields:
        reject(1, "缺少对比字段")
    return fields


def read_reference(value, n):
    try:
        ref = parse(value)
    except (ValueError, TypeError, RecursionError):
        reject(n, "参考答案不是合法 JSON")
    if (
        not isinstance(ref, dict)
        or not ref
        or any(not k.strip() or isinstance(v, (dict, list)) for k, v in ref.items())
    ):
        reject(n, "参考答案须为单层字段对象")
    return ref


def read_values(cells, fields, n):
    if fields:
        ref, a, b = ({} for _ in ARMS)
        for i, field in enumerate(fields):
            for j, group in enumerate((ref, a, b)):
                value = cells[5 + i * 3 + j]
                if value is None or value == "":
                    if j == 0:
                        reject(n, f"缺少参考值「{field}」")
                    continue
                group[field] = value
        answers = [encode(obj) if obj else "" for obj in (a, b)]
    else:
        ref = read_reference(cells[5], n)
        answers = cells[6:8]
    for arm, answer in zip(ARMS[1:], answers):
        if not isinstance(answer, str) or not answer.strip():
            reject(n, f"{arm}答卷为空或不是文本")
    return ref, answers


def reference_columns(header):
    if header[:4] != BASE[:4]:
        reject(1, "前四列应为 " + "、".join(BASE[:4]))
    if header[4:5] == ["遍次"]:
        # Allow a previous paired workbook without ever reading its answer columns.
        fields = field_names(header)
        if not fields:
            return {}
        return {k: 5 + 3 * i for i, k in enumerate(fields)}
    cols = {}
    start = 5 if header[4:5] == ["分区"] else 4
    for i, key in enumerate(header[start:], start):
        field = key.removeprefix("参考·").strip()
        if not key.startswith("参考·") or not field or field in cols:
            reject(1, f"第 {i + 1} 列请用参考·字段名，不能重复")
        cols[field] = i
    if not cols:
        reject(1, "请至少提供一个参考字段")
    return cols


def comparison_sheet(sheet, *, automatic=False):
    cases, pairs, seen, samples = {}, [], {}, {}
    partitions, assigned = {}, {}
    first_blank = None
    signatures = {}
    fields = None
    for n, row in enumerate(sheet.iter_rows(max_row=2050), 1):
        if not any(c.value is not None for c in row):
            reject(n, "为空，请去除空行")
        if n > 2049:
            reject(n, "超过 2048 对，请拆分")
        for j, c in enumerate(row, 1):
            if c.data_type in ("f", "e") or not isinstance(c.value, (str, int, float, type(None))):
                reject(n, f"第 {j} 列请使用文本、数字或布尔值，不接收公式、日期或错误")
        cells = [c.value for c in row]
        if n == 1:
            header = [str(v or "") for v in cells]
            fields = reference_columns(header) if automatic else field_names(header)
            width = len(cells)
            continue
        if any(x is not None for x in cells[width:]):
            reject(n, "存在没有表头的列")
        cells += [None] * (width - len(cells))
        uid, family, prompt, value, rep = [
            str(v).strip() if v is not None else "" for v in cells[:5]
        ]
        if automatic:
            rep = "1"
        if not re.fullmatch("[a-z0-9][a-z0-9_-]{0,179}", uid):
            reject(n, "题号请用小写字母、数字、短横线或下划线，以字母或数字开头")
        if not family or not prompt:
            reject(n, "请填写题族和题目")
        if automatic and header[4] == "分区":
            label = str(cells[4] if cells[4] is not None else "").strip()
            if label and label not in PARTITIONS:
                reject(n, "分区请填开发、验证或独立验收")
            if not label and first_blank is None:
                first_blank = n
            partition = PARTITIONS.get(label, "train")
            if assigned.setdefault(family.casefold(), partition) != partition:
                reject(n, "同一题族不能跨分区")
            partitions[family] = partition
        if not re.fullmatch("[1-9][0-9]{0,3}", rep) or int(rep) > 2048:
            reject(n, "遍次须为从 1 开始的正整数")
        rep = int(rep)
        if rep in seen.setdefault(uid, set()):
            reject(n, f"题号 {uid} 第 {rep} 遍重复")
        seen[uid].add(rep)
        if automatic:
            if fields:
                ref = {key: cells[i] for key, i in fields.items()}
                for key, v in ref.items():
                    if v is None or v == "":
                        reject(n, f"缺少参考值「{key}」")
            else:
                ref = read_reference(cells[5], n)
        else:
            ref, answers = read_values(cells, fields, n)
        payload = {"内容": value} if value else {}
        if value.startswith("{"):
            try:
                payload = parse(value)
            except (ValueError, RecursionError):
                reject(n, "输入以 { 开头时请填写合法的 JSON 对象")
        item = {
            "id": uid,
            "family": family,
            "prompt": prompt,
            "input": payload,
            "expected": ref,
            "should_trigger": True,
        }
        signature = fingerprint(item)
        cases.setdefault(
            uid,
            encode(item)
            .replace("\x85", "\\u0085")
            .replace("\u2028", "\\u2028")
            .replace("\u2029", "\\u2029"),
        )
        if signatures.setdefault(uid, signature) != signature:
            reject(n, f"题号 {uid} 的题族、题目、输入或参考答案与首遍不同")
        for k, v in ref.items():
            samples.setdefault(k, set()).add(encode(v))
        if not automatic:
            pairs.append({"case": uid, "repeat": rep, "V1": answers[0], "V2": answers[1]})
    if not cases:
        reject(1, "没有数据行")
    reserved = any(part != "train" for part in partitions.values())
    if reserved and first_blank:
        reject(first_blank, "分区为空。预留验证或独立验收时请明确每一行的用途")
    repeats = 1 if automatic else max(p["repeat"] for p in pairs)
    for uid, numbers in seen.items():
        if len(numbers) != repeats:
            missing = next(i for i in range(1, repeats + 1) if i not in numbers)
            raise HTTPException(422, f"题号 {uid} 缺少第 {missing} 遍，请检查遍次列")
    return {
        "dataset": "\n".join(cases.values()) + "\n",
        **({"partitions": partitions} if reserved else {}),
        "pairs": pairs,
        "cases": len(cases),
        "fields": {k: sorted(v) for k, v in samples.items()},
        "repeats": repeats,
    }
