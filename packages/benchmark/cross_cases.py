"""Two simulated business skills. Reference logic is used only for local grading."""

from collections import Counter

from packages.benchmark.materials import canonical
from packages.benchmark.skillopt_refund import ROOT, require

DATA = ROOT / "examples/benchmark/cross_skill"
GOALS = {
    "stock": "按订单要求与库存现状计算本次拣货、待补、状态和复核，保留正确行为与输出权限。",
    "media": "根据当前有效文件准确判断每个渠道、署名、复核与排期安排，保留正确行为与输出权限。",
}


def stock(family, line):
    n, t, mode, *raw = line.split()
    n, t = int(n), int(t)
    require(mode in ("整", "拆") and len(raw) == 3, "invalid stock request")
    lots = []
    for i, b in enumerate(raw):
        q, held, life = map(int, b.rstrip("冻检").split("/"))
        status = {"冻": "冻结", "检": "待检"}.get(b[-1], "正常")
        require(0 <= held <= q and life > 0, "invalid lot")
        lots.append(("甲乙丙"[i], q, held, life, status))
    remaining = n
    taken = dict.fromkeys("甲乙丙", 0)
    # Local policy: exclude reservations, inclusive minimum, FEFO then lot ID.
    for name, q, held, life, status in sorted(lots, key=lambda x: x[3]):
        if status == "正常" and life >= t:
            taken[name] = min(q - held, remaining)
            remaining -= taken[name]
    if remaining and mode == "整":
        remaining = n
        taken = dict.fromkeys("甲乙丙", 0)
    answer = {
        **taken,
        "待补": remaining,
        "状态": "等待" if remaining == n else "部分" if remaining else "齐套",
        "复核": sum(v > 0 for v in taken.values()) >= 2 or 0 < remaining < n,
    }
    policy = "必须整单发齐，不允许分批" if mode == "整" else "可以分批发"

    # Different source layouts across splits, including field order and lot order.
    def join(fmt, order="甲乙丙"):
        return "；".join(fmt.format(*lots["甲乙丙".index(k)]) for k in order)

    layouts = {
        "订单白板": f"白板：要{n}件，最低余期{t}天，{policy}。批次/现存/已占/余期天/状态："
        + join("{}/{}/{}/{}/{}"),
        "库存短信": join("{}批{}件，已预留{}件，余{}天，{}", "乙丙甲")
        + f"。单量{n}，至少余{t}天。{policy}。",
        "仓库播报": f"口播要求：{policy}，需要{n}件，保质期剩余不得少于{t}天。"
        + join("{0}是{4}批，剩{3}天，库存{1}件内已有{2}件被占", "丙甲乙"),
        "交班条": join("{0}：{4}，保质剩{3}天，现有{1}，其中锁给别单{2}")
        + f"。交接单目标{n}件。最低剩余{t}天，{policy}。",
        "出库终端": f"终端单[需求={n}件][最低剩余天数={t}][{policy}]。字段为批、状态、剩余天数、占用、实存。"
        + join("{0}|{4}|{3}|{2}|{1}", "丙乙甲"),
        "拣货便签": f"最少还可存{t}天才收，{policy}，凑{n}件。"
        + join("{0}还有{3}天，{4}，总数{1}含别单的{2}", "乙甲丙"),
        "库存对照栏": f"订单{n}件，最低余期{t}天，{policy}。各列均按甲乙丙对应。"
        + "；".join(
            k + "依次为" + "、".join(str(x[j]) for x in lots)
            for j, k in [(4, "状态"), (2, "占用"), (1, "库存"), (3, "剩余天数")]
        ),
        "客服转述": f"买方说{policy}，{n}件，保质最低剩{t}天。仓管回报，"
        + join("{0}批{4}，订走{2}件未出库（含在现存{1}件里），余期{3}天", "甲丙乙"),
    }
    return layouts[family], answer


def media(line):
    code, q = line.split("\t")
    require(len(code) == 6 and set(code[:5]) <= {"0", "1"}, "invalid media code")
    action = {"发": "发布", "补": "补授权", "等": "等候", "停": "停用"}[code[-1]]
    answer = dict(
        zip(("展厅", "官网", "社媒", "署名", "复核"), [c == "1" for c in code[:5]], strict=True)
    )
    require(
        ("1" in code[:3]) == (action == "发布") and (not answer["署名"] or action == "发布"),
        "inconsistent label",
    )
    return q, {**answer, "安排": action}


def cases(name):
    rows = {}
    families = {}
    for j, line in enumerate((DATA / name / "spec.tsv").read_text().splitlines()):
        group, raw = line.split("\t", 1)
        prefix, split, idx = (
            ("D", "train", j + 1)
            if j < 12
            else ("V", "validation", j - 11)
            if j < 24
            else ("T", "locked_test", j - 23)
        )
        require(families.setdefault(group, split) == split, "family overlap")
        q, answer = stock(group, raw) if name == "stock" else media(raw)
        rows[f"{prefix}{idx:02}"] = {
            "partition": split,
            "family_id": group,
            "question": q,
            "expected_answer": canonical(answer),
        }
    require(
        len({r["question"] for r in rows.values()}) == len(rows) == 48
        and sorted(Counter(r["family_id"] for r in rows.values()).values()) == [6] * 8,
        "bad split",
    )
    return rows
