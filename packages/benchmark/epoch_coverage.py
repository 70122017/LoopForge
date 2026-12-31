"""Read-only audit of the two archived skills. No runner, optimizer or model imports."""

import gzip
import hashlib
import json
import re
from itertools import product
from pathlib import Path

ROOT = Path(__file__).resolve().parents[2]
BASE = ROOT / "docs/checkpoints/2026-12-25"
REPORT = BASE / "skill-coverage.json"
ARCHIVES = ("epoch-study", "epoch-repeat", "epoch-pairs")
SPLITS = {"D": ("train", 20), "V": ("validation", 12)}
# The annotations below refer to these exact revisions of the Chinese instructions.
SKILLS = {
    "course": "e987629c881c9c4cfc90a70e61c7b62fcfa1530a5be548c8cc7c5ba6ff297196",
    "print": "cfa13dcf275dd43eb3518079768ade2f6f59e06becf6526c3676ad4253c1f1ff",
}


def require(condition, reason):
    if not condition:
        raise ValueError(reason)


def canonical(x):
    return json.dumps(x, ensure_ascii=False, sort_keys=True, separators=(",", ":"))


def digest(x):
    return hashlib.sha256(canonical(x).encode()).hexdigest()


def extract(record, name):
    task = record["plan"]["tasks"][name]
    require(digest(task["seed"]) == SKILLS[name], "unreviewed skill revision")
    cases = {}
    for prefix, (partition, size) in SPLITS.items():
        for i in range(1, size + 1):
            key = f"{prefix}{i:02}"
            row = task["cases"][key]
            require(row["partition"] == partition, f"{key}: wrong partition")
            cases[key] = row
    families = [{r["family_id"] for k, r in cases.items() if k.startswith(p)} for p in SPLITS]
    require(families[0].isdisjoint(families[1]), "family reused")
    require(len(families[0]) == 5 and len(families[1]) == 3, "family count")
    require(len({c["question"] for c in cases.values()}) == len(cases), "duplicate question")
    return cases


def original_outputs(record, name, cases):
    runs = record["results"][name]["search"]
    require(
        set(runs) == {f"{i}-{arm}" for i, arm in product((17, 41), "ABC")}, "incomplete archive"
    )
    for run in runs.values():
        # First 12 validation and 20 development receipts, before the first edit.
        batch = run["receipts"][: len(cases)]
        require({r["case"] for r in batch} == set(cases), "missing baseline")
        for r in batch:
            k = r["case"]
            require(
                r["role"] == "target"
                and r["phase"] == cases[k]["partition"]
                and r["system_sha"] == SKILLS[name],
                "wrong baseline",
            )
            # Reconcile the archived adapter's exact JSON types locally.
            request = {
                "model": "deepseek-flash",
                "temperature": 0.0,
                "max_tokens": 192,
                "thinking": {"type": "disabled"},
                "response_format": {"type": "json_object"},
                "messages": [
                    {"role": "system", "content": record["plan"]["tasks"][name]["seed"]},
                    {"role": "user", "content": cases[k]["question"]},
                ],
            }
            require(digest(request) == r["request_sha256"], f"{name} {k}: wrong original request")
            yield k, json.loads(r["content"])


def one(pattern, text):
    matches = re.findall(pattern, text)
    require(len(matches) == 1, f"ambiguous input for {pattern}")
    return matches[0]


def course(text, *, reasons=None):
    active = one("申请有效|已撤回", text) == "申请有效"
    ident = one("身份已核验|身份资料缺失", text) == "身份已核验"
    study = one("先修合格|先修不合格|先修待出分|已获免修", text)
    free, held = map(int, one(r"剩余(\d+)席（含保留(\d+)席）", text))
    access = one("有保留席资格|无保留席资格", text) == "有保留席资格"
    paid = one("费用已结清|费用未付", text) == "费用已结清"
    notify = one("拒收通知|可接收通知", text) == "可接收通知"
    facts = (active, ident, study, free, held, access, paid, notify)
    require(free >= held, "invalid capacity")
    exempt = study == "已获免修"
    eligible = active and ident and study in ("先修合格", "已获免修")
    ordinary = free - held
    uses_reserved = eligible and ordinary == 0 and held > 0 and access
    admit = eligible and (ordinary > 0 or uses_reserved)
    needs_info = active and (not ident or study == "先修待出分")
    action = (
        ("录取" if admit else "候补")
        if eligible
        else ("撤销" if not active else "补件" if needs_info else "退回")
    )
    ref = {
        "处理": action,
        "占席": admit,
        "催缴": admit and not paid,
        "通知": notify and (eligible or needs_info),
        "复核": (eligible and exempt) or uses_reserved,
    }
    if reasons is not None:
        # Render this case's evaluated branches, never the audit hypotheses below.
        if not active:
            decision = "申请已撤回"
        elif not ident:
            decision = "身份资料缺失"
        elif not eligible:
            decision = study
        else:
            decision = (
                f"已核验且{study}，普通余席={free}−{held}={ordinary}，"
                f"保留席资格={'有' if access else '无'}，实际占用保留席={'是' if uses_reserved else '否'}"
            )
        base = f"{decision}，处理={action}"
        reasons.update(
            {
                "处理": (base,),
                "占席": (base, "仅录取占席"),
                "催缴": (base, f"费用{'已结清' if paid else '未付'}，仅录取且未付时催缴"),
                "通知": (
                    base,
                    f"{'可接收通知' if notify else '拒收通知'}，通知限可接收的录取、候补或补件",
                ),
                "复核": (base, "复核看录取或候补时的免修、实际占用保留席"),
            }
        )
    # Tuple: reading, field, scope, prediction within the scope, kind.
    # Only 原文明示 is counted as a literal conflict. Other rows test interpretations.
    only_reserved = eligible and free > 0 and not ordinary
    rules = [
        ("资格满足且有余位就录取，含保留席", "处理", eligible and free > 0, "录取", "原文明示"),
        ("录取、候补都通知", "通知", eligible, True, "原文明示"),
        ("免修就复核，含补件和撤销", "复核", exempt, True, "适用范围"),
        ("仅剩保留席时一律录取", "处理", only_reserved, "录取", "资格对照"),
        (
            "有保留席资格就复核，排除免修且确有席位",
            "复核",
            eligible and not exempt and access and free > 0,
            True,
            "歧义",
        ),
        (
            "有资格但未免修就不复核，限有席位",
            "复核",
            eligible and not exempt and access and free > 0,
            False,
            "归因对照",
        ),
        ("有效申请先修不合格就退回", "处理", active and study == "先修不合格", "退回", "优先级"),
        ("未核验身份就补件，含撤销", "处理", not ident, "补件", "优先级"),
        (
            "撤回后仍按先修未通过退回",
            "处理",
            not active and study == "先修不合格",
            "退回",
            "优先级",
        ),
        ("补件不发通知", "通知", needs_info, False, "漏写"),
        ("补件都发通知", "通知", needs_info, True, "漏写"),
        ("录取都发通知", "通知", admit, True, "子情形"),
        ("候补都发通知", "通知", action == "候补", True, "子情形"),
        ("所有录取都催缴", "催缴", admit, True, "条件对照"),
        ("费用未付都催缴", "催缴", not paid, True, "条件对照"),
        ("录取和候补均占席", "占席", eligible, True, "漏写"),
        ("无余位但有保留席资格也录取", "处理", eligible and access and free == 0, "录取", "边界"),
        (
            "免修且录取或候补但未占保留席，无需复核",
            "复核",
            eligible and exempt and not uses_reserved,
            False,
            "边界",
        ),
        ("免修候补无需复核", "复核", action == "候补" and exempt, False, "边界"),
        ("只复核已进入录取或候补的免修生", "复核", True, eligible and exempt, "整区辨别"),
        ("录取一定通知，其他按偏好和状态", "通知", True, admit or ref["通知"], "整区辨别"),
        (
            "有保留席资格且录取即复核，免修另计",
            "复核",
            True,
            (eligible and exempt) or (admit and access),
            "整区辨别",
        ),
        (
            "已核验且先修待出分时直接退回",
            "处理",
            active and ident and study == "先修待出分",
            "退回",
            "条件对照",
        ),
    ]
    return facts, ref, rules


def printing(text, *, reasons=None):
    order, n = map(int, one(r"订(\d+)已印(\d+)", text))
    m, s, b, h = map(int, one(r"缺页(\d+)、污点(\d+)、两者都有(\d+)、其中已修复合格共(\d+)", text))
    pack = one(r"散件生产|整包生产每包\d+件", text)
    k = 1 if pack == "散件生产" else int(one(r"每包(\d+)件", pack))
    state = one("已签未撤|未签未撤|已签后撤单|未签且撤单", text)
    rush = one("加急|常速", text.replace("加急生产日报", "")) == "加急"
    facts = (order, n, m, s, b, h, k, state, rush)
    stop = "撤单" in state
    wait = state == "未签未撤"
    signed = state == "已签未撤"
    defects = (m - b) + (s - b) + b
    require(b <= min(m, s) and h <= defects <= n and k > 0, "invalid inspection")
    net = defects - h
    good = n - net
    gap = max(order - good, 0)
    qty = gap + (-gap) % k if signed else 0
    review = not stop and (net > 0 or qty > gap)
    action = "停止" if stop else "等签" if wait else "补印" if qty else "交付"
    ref = {"合格": good, "补印": qty, "动作": action, "优先": rush and qty > 0, "复核": review}
    if reasons is not None:
        inspection = f"去重缺陷={m}+{s}−{b}={defects}，净缺陷={defects}−{h}={net}"
        production = f"{state}，缺口={gap}，每包{k}件，补印={qty}"
        reasons.update(
            {
                "合格": (f"{inspection}，合格={n}−{net}={good}",),
                "动作": (f"{state}，订单{order}，合格{good}，动作={action}",),
                "补印": (production, "按包规向上取整" if signed else "撤单或等签不补印"),
                "优先": (production, f"{'加急' if rush else '常速'}，仅加急且补印时优先"),
                "复核": (
                    production,
                    f"净缺陷={net}，多印={max(0, qty - gap)}",
                    "撤单不复核" if stop else "未撤单，净缺陷或多印大于零时复核",
                ),
            }
        )
    rules = [
        ("直接扣缺页数加污点数，再加回已修复", "合格", True, n - m - s + h, "原文明示"),
        ("加急就优先", "优先", rush, True, "原文明示"),
        ("发生补印就复核", "复核", qty > 0, True, "原文明示"),
        ("存在净缺陷就复核，含撤单", "复核", net > 0, True, "适用范围"),
        (
            "只要原来有缺陷就复核，排除撤单和补印",
            "复核",
            not stop and not qty and defects > 0,
            True,
            "歧义",
        ),
        ("存在缺口都补印", "补印", gap > 0, gap + (-gap) % k, "优先级"),
        ("未签就等签，含撤单", "动作", "未签" in state, "等签", "优先级"),
        ("加急交付也优先", "优先", rush and action == "交付", True, "子情形"),
        ("常速补印也优先", "优先", not rush and qty > 0, True, "子情形"),
        ("补印且净缺陷为零也都复核", "复核", qty > 0 and net == 0, True, "边界"),
        ("没有净缺陷一律不复核", "复核", qty > 0 and net == 0, False, "边界"),
        (
            "无净缺陷且整包刚好补足也复核",
            "复核",
            qty > 0 and k > 1 and qty == gap and net == 0,
            True,
            "边界",
        ),
        ("等签均无需复核", "复核", wait, False, "条件对照"),
        ("交付均无需复核", "复核", action == "交付", False, "条件对照"),
        ("撤单后仍有净缺陷就复核", "复核", stop and net > 0, True, "子情形"),
        ("整包补印按原缺口，不向上取整", "补印", qty > 0 and k > 1, gap, "条件对照"),
        ("整包补印一定超出原缺口", "补印", qty > 0 and k > 1, gap + (k - gap % k), "边界"),
        ("已修复数量不加回", "合格", h > 0, n - defects, "条件对照"),
        (
            "未撤单时，有净缺陷或补印就复核",
            "复核",
            True,
            not stop and (net > 0 or qty > 0),
            "整区辨别",
        ),
        ("未撤单时仅净缺陷触发复核", "复核", True, not stop and net > 0, "整区辨别"),
        (
            "未撤单时，有净缺陷或整包补印就复核",
            "复核",
            True,
            not stop and (net > 0 or (k > 1 and qty > 0)),
            "整区辨别",
        ),
        (
            "原有缺陷全部修复仍需复核，排除撤单与补印",
            "复核",
            not stop and not qty and defects > 0 and not net,
            True,
            "子情形",
        ),
    ]
    return facts, ref, rules


def summarize(name, cases, observations):
    read = course if name == "course" else printing
    features = (
        ["状态", "身份", "先修", "总席", "保留", "资格", "缴费", "通知偏好"]
        if name == "course"
        else ["订量", "已印", "缺页", "污点", "交集", "修复", "包规", "签撤状态", "加急"]
    )
    signatures = {}
    rows = {}
    rules = {}
    for key, c in cases.items():
        facts, ref, probes = read(c["question"])
        require(facts not in signatures.values(), "duplicate input combination")
        signatures[key] = facts
        require(canonical(ref) == c["expected_answer"], f"{name} {key}: reference drift")
        outputs = observations[key]
        require(len(outputs) == 18, "missing original receipt")
        rows[key] = {
            "family": c["family_id"],
            "question": c["question"],
            "reference": ref,
            "original_matches": {
                k: sum(canonical(v) == canonical(o.get(k)) for o in outputs) for k, v in ref.items()
            },
            "original_unanimous": {
                k: outputs[0][k]
                for k in ref
                if k in outputs[0]
                and all(canonical(o.get(k)) == canonical(outputs[0][k]) for o in outputs)
            },
            "original_distinct_outputs": len({canonical(x) for x in outputs}),
        }
        for label, field, scope, pred, kind in probes:
            r = rules.setdefault(
                label,
                {
                    "field": field,
                    "kind": kind,
                    **{p: {"consistent": [], "counter": []} for p in SPLITS},
                },
            )
            if scope:
                side = "consistent" if ref[field] == pred else "counter"
                r[key[0]][side].append(key)
    for r in rules.values():
        for prefix in SPLITS:
            split = r[prefix]
            split["counter_families"] = sorted({rows[k]["family"] for k in split["counter"]})
            pairs = []
            for i, j in product(split["consistent"], split["counter"]):
                diff = [
                    a
                    for a, x, y in zip(features, signatures[i], signatures[j], strict=True)
                    if x != y
                ]
                if len(diff) == 1:
                    pairs.append([i, j, diff[0]])
            split["single_input_pairs"] = pairs
    literal = {}
    for prefix in SPLITS:
        counters = [r[prefix]["counter"] for r in rules.values() if r["kind"] == "原文明示"]
        literal[prefix] = sorted({k for group in counters for k in group})
    return {
        "seed_sha256": SKILLS[name],
        "literal_conflicts": literal,
        "rules": rules,
        "cases": rows,
    }


def audit():
    data = {}
    observations = {n: {} for n in SKILLS}
    for name, sha in SKILLS.items():
        seed = (ROOT / "examples/benchmark/epoch_study" / f"{name}.md").read_text().strip()
        require(digest(seed) == sha, "skill revision changed")
    for archive in ARCHIVES:
        with gzip.open(BASE / archive / "receipts.json.gz") as f:
            record = json.load(f)
        for name in SKILLS:
            cases = extract(record, name)
            require(cases == data.setdefault(name, cases), "split or reference changed")
            for key, output in original_outputs(record, name, cases):
                observations[name].setdefault(key, []).append(output)
    return {
        "archives": ARCHIVES,
        "original_receipts_per_case": 18,
        "tasks": {name: summarize(name, rows, observations[name]) for name, rows in data.items()},
    }


if __name__ == "__main__":
    report = audit()
    if REPORT.exists():
        require(
            canonical(report) == canonical(json.loads(REPORT.read_text())),
            "coverage report changed",
        )
    else:
        with REPORT.open("x") as f:
            json.dump(report, f, ensure_ascii=False, indent=2)
            f.write("\n")
    for name, d in report["tasks"].items():
        print(name, len(d["cases"]), len(d["rules"]))
