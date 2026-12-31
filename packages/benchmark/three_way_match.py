"""Synthetic three-way matching fixtures and a deterministic, model-free oracle."""

from collections import Counter
from pathlib import Path

from packages.benchmark.materials import canonical, digest, load

DATA = Path(__file__).resolve().parents[2] / "examples/benchmark/skillopt_matching"
SPLITS = {"train": ("D", 16), "validation": ("V", 16), "acceptance": ("H", 24)}
ACTIONS = {"收": "收货", "退": "退货", "核": "核销", "撤": "撤销", "草": "草稿"}


def pieces(value, pack):
    if type(value) is int and value >= 0:
        return value
    if isinstance(value, str) and value.endswith("箱") and int(value[:-1]) > 0:
        return int(value[:-1]) * pack
    raise ValueError("bad quantity")


def oracle(record):
    """Reconstruct the as-of snapshot, then allocate the invoice sequentially."""
    _, cutoff, orders, ledger, invoice = record
    order = {line: (limit, price, pack) for line, limit, price, pack in orders}
    if len(order) != len(orders) or not all(min(row) > 0 for row in orders):
        raise ValueError("bad order")
    latest = {}
    seen = set()
    for day, event, action, line, quantity in ledger:
        if (event, day) in seen or line not in order or action not in ACTIONS:
            raise ValueError("invalid ledger")
        seen.add((event, day))
        if day > cutoff or action == "草":
            continue
        if event not in latest or latest[event][0] < day:
            latest[event] = (day, action, line, pieces(quantity, order[line][2]))
    stock, used = Counter(), Counter()
    for _, action, line, qty in latest.values():
        if action == "收":
            stock[line] += qty
        elif action == "退":
            stock[line] -= qty
        elif action == "核":
            used[line] += qty
    balance = {k: max(0, min(v[0], stock[k]) - used[k]) for k, v in order.items()}
    answers = {}
    for i, (line, quantity, price) in enumerate(invoice, 1):
        if line not in order:
            qty, payable, reason = 0, 0, "missing"
            requested = pieces(quantity, 1)
        else:
            _, ceiling, pack = order[line]
            requested = pieces(quantity, pack)
            qty = min(requested, balance[line])
            balance[line] -= qty
            payable = qty * min(ceiling, price)
            reason = {
                (False, False): "ok",
                (False, True): "price",
                (True, False): "qty",
                (True, True): "both",
            }[qty < requested, price > ceiling]
        answers[f"F{i}"] = {"units": qty, "gap": requested * price - payable, "reason": reason}
    return answers


def render(record):
    """Show the original documents in source order, never the computed snapshot."""
    family, cutoff, orders, ledger, invoice = record
    rows = [
        f"本次发票和下列单据均属订单 {family}，截止本月{cutoff}日。以下按原档案顺序列示。",
        "采购订单（行号 / 订购件数 / 元每件 / 每箱件数）",
        *[" / ".join(map(str, row)) for row in orders],
        "流水（日 / 流水号 / 类型 / 订单行号 / 数量）",
        *[f"{d} / {e} / {ACTIONS[a]} / {line} / {q}" for d, e, a, line, q in ledger],
        "本次发票（发票行号 / 订单行号 / 申请数量 / 元每件）",
        *[f"F{i} / {line} / {q} / {price}" for i, (line, q, price) in enumerate(invoice, 1)],
    ]
    return "\n".join(rows)


def cases(split):
    prefix, count = SPLITS[split]
    raw = load(DATA / f"{split}.json")
    if len(raw) != count:
        raise ValueError("unexpected partition size")
    return [
        {
            "id": f"{prefix}{i:02}",
            "partition": split,
            "family": row[0],
            "question": render(row),
            "expected_answer": canonical(oracle(row)),
        }
        for i, row in enumerate(raw, 1)
    ]


def manifest():
    """Bind all raw materials before generation. Training sees only the held-out digest."""
    return {
        f: digest((DATA / f).read_bytes()) for f in ["baseline.txt", *(f"{s}.json" for s in SPLITS)]
    }


def audit():
    families, questions, signatures = {}, set(), {}
    for split in SPLITS:
        for row in load(DATA / f"{split}.json"):
            family, cutoff, orders, ledger, invoice = row
            if families.setdefault(family, split) != split or render(row) in questions:
                raise ValueError("leaked order or duplicate question")
            questions.add(render(row))
            oracle(row)
            # Ignore absolute identifiers, prices and dates when comparing workflow templates.
            names = {line: i for i, (line, *_) in enumerate(orders)}
            ids = {}
            structure = (
                len(orders),
                tuple(
                    (ids.setdefault(ref, len(ids)), a, names[line], d <= cutoff, isinstance(q, str))
                    for d, ref, a, line, q in sorted(ledger)
                ),
                tuple((names.get(line, -1), isinstance(q, str)) for line, q, _ in invoice),
            )
            if signatures.setdefault(structure, split) != split:
                raise ValueError("repeated scenario structure across partitions")
    return len(families), len(questions)


def invoice_diagnostics(split, outputs):
    """Describe a finished run. Never use partial credit or this slice to select a version."""
    prefix, size = SPLITS[split]
    if split == "acceptance" or len(outputs) != size:
        raise ValueError("expected one complete development or validation batch")
    stats = Counter(
        correct_fields=0,
        fields=0,
        invalid=0,
        linked_rows=0,
        linked_units_correct=0,
        linked_gap_correct=0,
        priced_rows=0,
        inconsistent_gap=0,
    )
    for i, raw in enumerate(load(DATA / f"{split}.json"), 1):
        order = {k: (price, pack) for k, _, price, pack in raw[2]}
        expected = oracle(raw)
        result = outputs[f"{prefix}{i:02}"]
        previous = Counter()
        for j, (k, q, rate) in enumerate(raw[-1], 1):
            name = f"F{j}"
            ref = expected[name]
            got = result.get(name) if isinstance(result, dict) else None
            if not isinstance(got, dict):
                got = {}
            stats["fields"] += len(ref)
            stats["correct_fields"] += sum(
                type(got.get(field)) is type(value) and got[field] == value
                for field, value in ref.items()
            )
            if k not in order:
                continue
            price, pack = order[k]
            requested = pieces(q, pack)
            units, gap = got.get("units"), got.get("gap")
            if previous[k] and requested > ref["units"]:
                stats["linked_rows"] += 1
                stats["linked_units_correct"] += type(units) is int and units == ref["units"]
                stats["linked_gap_correct"] += type(gap) is int and gap == ref["gap"]
            previous[k] += ref["units"]
            if type(units) is not int or type(gap) is not int:
                stats["invalid"] += 1
                continue
            stats["priced_rows"] += 1
            stats["inconsistent_gap"] += gap != requested * rate - units * min(price, rate)
    return dict(stats)
