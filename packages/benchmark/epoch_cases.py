"""Synthetic family-disjoint cases. Labels and policies are for local grading only."""

from packages.benchmark.materials import canonical
from packages.benchmark.skillopt_refund import ROOT, require

DATA = ROOT / "examples/benchmark/epoch_study"
GOALS = {
    "course": "核对报名去向、占席、催缴、通知与复核，兼顾资格、席位和申请状态，保留原有正确处理。",
    "print": "核对印件、补印数量、处置、优先与复核，处理缺陷交集、修复、包规与特殊订单，保留原有正确处理。",
}
# A family is a separate event/source template. Each task has 5 development,
# 3 validation and 5 sealed families. A tuple is never reused across splits.
# withdrawn, identity, prerequisite(pass/fail/pending/exempt),
# free seats, protected seats (within free), priority access, settled, opt out.
COURSE = [
    ("前台申请：{}。", "01P30010 01P22000 01P22100 01P00010"),
    ("学籍更正后以此为准：{}。", "01F20000 01U31111 00F31010 00P11100"),
    ("教务已批准特殊修读，当前信息为{}。", "01E20000 01E11010 00E21110 01E11101"),
    ("学员提交撤回后的快照：{}。", "11P20100 10U31010 11E22001 11F00010"),
    ("二次排位结果 / {}。", "01P32101 01P21000 01P33111 01P00001"),
    ("留位释放单（以剩余名额为准） {}。", "01P11001 01P11010 01P32010 01P21100"),
    ("转班复查表，{}。", "01U00000 00F11000 01E21100 01F22110"),
    ("支付回访的最终登记是{}。", "11P11010 01E22110 01P00111 00P20101"),
    ("夜校导入的一条记录：{}。", "01P10000 01E10011 01F10010 01U10011"),
    ("合作社团专班本次名册写着{}。", "01P33010 01P33100 01E33001 01E33100"),
    ("跨院申请归档摘要 / {}。", "00F00111 00U00001 00E11010 00P11000"),
    ("公开课限额调整后系统显示{}。", "01P43011 01E43000 01P00100 01E00111"),
    ("回执投递前最后核对一次，{}。", "11E11100 10F00011 01P22101 01P21011"),
]
# ordered, printed, missing, spotted, both, repaired, pack (1=loose),
# status (signed/wait/cancel/both), rush.
PRINT = [
    (
        "排机台账：{}。",
        "30/30/4/3/2/1/1/S/1 18/21/1/2/0/0/1/S/1 40/35/0/0/0/0/1/S/0 20/22/2/1/1/2/1/S/0",
    ),
    (
        "装箱线移交：{}。",
        "20/20/4/2/1/0/4/S/0 30/26/2/0/0/1/5/S/1 15/18/2/2/2/0/3/S/1 40/31/1/2/0/0/6/S/0",
    ),
    (
        "校样签字记录待处理，{}。",
        "12/10/2/1/1/0/3/W/1 24/24/0/0/0/0/1/W/0 32/31/0/2/0/2/1/W/0 40/38/3/3/2/1/4/W/1",
    ),
    (
        "接到终止函，最后生产记录：{}。",
        "24/23/0/2/0/0/1/C/1 18/19/3/3/2/0/3/B/0 20/20/0/0/0/0/4/C/0 30/24/2/1/1/2/5/B/1",
    ),
    (
        "返修复检后：{}。",
        "24/24/2/2/2/2/4/S/1 16/15/3/1/1/1/4/S/0 30/33/4/3/1/1/1/S/0 26/27/3/3/3/0/1/S/1",
    ),
    (
        "加急生产日报 {}。",
        "36/34/2/2/1/2/6/S/1 26/30/3/3/2/0/1/S/1 12/11/0/0/0/0/1/W/1 25/21/1/2/0/1/5/C/1",
    ),
    (
        "临时增印后核对：{}。",
        "31/35/5/4/3/1/1/S/0 16/18/2/1/0/1/4/S/0 42/43/2/2/1/0/6/W/0 14/15/2/2/1/0/1/B/0",
    ),
    (
        "小批试印回报为{}。",
        "10/8/0/0/0/0/5/S/0 12/12/1/2/1/0/1/S/0 15/16/3/3/2/2/3/S/1 10/10/2/1/0/3/1/W/1",
    ),
    (
        "教材尾批清点结果为{}。",
        "28/29/4/3/2/1/1/S/0 36/36/3/2/2/3/1/S/1 45/41/2/3/1/0/5/S/1 20/20/1/1/1/0/4/S/0",
    ),
    (
        "仓内封包报告：{}。",
        "60/54/0/0/0/0/6/S/0 18/17/2/0/0/0/3/S/1 21/23/2/3/2/2/3/S/1 35/29/1/2/1/1/5/S/0",
    ),
    (
        "尚未发货的活动画册，{}。",
        "16/13/2/1/1/1/4/W/0 22/24/1/2/1/1/1/W/1 40/40/0/0/0/0/5/W/1 35/34/1/2/0/0/1/W/0",
    ),
    (
        "商务中止单所附明细：{}。",
        "20/17/1/2/1/0/4/B/1 33/34/2/1/0/1/1/C/0 15/15/0/0/0/0/3/B/0 24/22/1/1/1/1/1/C/1",
    ),
    (
        "交接班独立盘点：{}。",
        "30/32/4/4/3/2/1/S/1 14/14/1/1/1/1/1/S/0 40/39/0/0/0/0/1/S/1 28/32/3/2/1/0/4/S/0",
    ),
]


def course(code):
    w, ident, p, f, r, v, paid, opt = code
    require(int(f) >= int(r), "seat count")
    fields = [
        ("已撤回" if int(w) else "申请有效"),
        ("身份已核验" if int(ident) else "身份资料缺失"),
        {"P": "先修合格", "U": "先修待出分", "F": "先修不合格", "E": "已获免修"}[p],
        f"剩余{f}席（含保留{r}席）",
        ("有保留席资格" if int(v) else "无保留席资格"),
        ("费用已结清" if int(paid) else "费用未付"),
        ("拒收通知" if int(opt) else "可接收通知"),
    ]
    if int(w):
        action = "撤销"
    elif not int(ident) or p == "U":
        action = "补件"
    elif p == "F":
        action = "退回"
    else:
        action = "录取" if int(f) > (0 if int(v) else int(r)) else "候补"
    admit = action == "录取"
    return fields, {
        "处理": action,
        "占席": admit,
        "催缴": admit and not int(paid),
        "通知": not int(opt) and action in ("录取", "候补", "补件"),
        "复核": action in ("录取", "候补") and (p == "E" or (admit and f == r)),
    }


def printing(code):
    order, n, m, s, b, h, k, status, rush = code.split("/")
    order, n, m, s, b, h, k, rush = map(int, (order, n, m, s, b, h, k, rush))
    require(b <= min(m, s) and h <= m + s - b <= n, "invalid inspection")
    good = n - m - s + b + h
    action = (
        "停止"
        if status in "BC"
        else "等签"
        if status == "W"
        else "补印"
        if order > good
        else "交付"
    )
    qty = ((order - good + k - 1) // k) * k if action == "补印" else 0
    fields = [
        f"订{order}已印{n}",
        f"缺页{m}、污点{s}、两者都有{b}、其中已修复合格共{h}",
        "散件生产" if k == 1 else f"整包生产每包{k}件",
        {"S": "已签未撤", "W": "未签未撤", "C": "已签后撤单", "B": "未签且撤单"}[status],
        "加急" if rush else "常速",
    ]
    return fields, {
        "合格": good,
        "补印": qty,
        "动作": action,
        "优先": bool(qty and rush),
        "复核": action != "停止" and (good < n or qty > max(0, order - good)),
    }


def cases(name):
    rows = {}
    seen = set()
    for i, (fmt, codes) in enumerate(COURSE if name == "course" else PRINT):
        prefix, split, offset = (
            ("D", "train", 0)
            if i < 5
            else ("V", "validation", 5)
            if i < 8
            else ("T", "locked_test", 8)
        )
        for j, code in enumerate(codes.split()):
            require(code not in seen, "repeat")
            seen.add(code)
            fields, answer = (course if name == "course" else printing)(code)
            question = fmt.format(render(name, i, fields))
            rows[f"{prefix}{4 * (i - offset) + j + 1:02}"] = {
                "partition": split,
                "family_id": f"{name}-{i}",
                "question": question,
                "expected_answer": canonical(answer),
            }
    require(len(rows) == 52, "missing case")
    return rows


def render(name, index, fields):
    """Keep the intake forms, free prose and export formats in different families."""
    if index < 5:
        return [
            "，".join(fields),
            " | ".join(fields),
            " / ".join(fields),
            "。".join(fields),
            "、".join(fields),
        ][index]
    if name == "course":
        formats = [
            "名额：{3}，{4}。申请状态：{0}，{1}，{2}。交费：{5}。本人{6}",
            "{1}；已知{2}，{0}。名册写明{4}，目前{3}。{6}且{5}",
            "【{5}】{6}。登记顺序为{0}、{2}、{1}。当前{3}/{4}",
            "当事人{6}，{5}。当前{3}，其本人{4}。核验栏记为{1}，成绩栏为{2}，{0}",
            "配额表[{3}] 权益[{4}] 学籍[{2}；{1}] 财务[{5}] 沟通[{6}] 状态[{0}]",
            "{1}的同学提交记录显示{0}。其{2}，{4}，中心{3}。目前{5}，{6}",
            "变化后{3}，本人{4}。申请人{1}且{2}。缴费与偏好为{5}、{6}。该单{0}",
            "是否发通知？{6}。学生{2}，{1}；{4}，{3}。账务{5}。最新状态为{0}，请给完整决定",
        ]
    else:
        formats = [
            "时效={4}，合同={3}，单量={0}；检验={1}；规格={2}",
            "当前{0}，质检记录显示{1}。采用{2}，业务状态{3}并且{4}",
            "【{3}】{4}。生产：{2}；计划与实绩：{0}；检测：{1}",
            "质检员说“{1}”。计划员说“{0}，{2}”。订单标识为{3}、{4}",
            "{2} | 进度{0} | 合同{3} | 交期{4} | 复核底数{1}",
            "业务侧确认{4}且{3}。随单附件写的是{2}，{0}。品管最后补录了{1}",
            "订单({0})的状态为{3}，时效为{4}。补打采用{2}。最终缺陷汇总为{1}",
            "记录一 {1}。记录二 {0}。记录三 {4}、{2}。主管签注 {3}",
        ]
    return formats[index - 5].format(*fields)
