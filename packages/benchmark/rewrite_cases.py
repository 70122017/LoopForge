"""Fresh holdout families for the Patch / Rewrite comparison only."""

from packages.benchmark import failure_cases, sar_cases
from packages.benchmark.materials import canonical
from packages.benchmark.skillopt_refund import require

NEW = {
    "course": [
        (
            "暑校调剂申请，{0}，{3}。校方记录为{1}，{2}。本人{4}，{6}，{5}。",
            "01P44100 01P44101 01P44000 01P44001",
        ),
        (
            "夜校录入复查｜{6}｜课程{3}｜{4}｜{5}｜{1}｜{0}｜{2}。",
            "01P66110 01P66111 01P66010 01P66011",
        ),
        (
            "实践营回访资料：申请人{4}且{1}，课程表显示{3}，{2}。{6}，{0}，{5}。",
            "01P73111 01P73101 01P73011 01P73001",
        ),
        (
            "旁听名册同步，{5}；申请标记{0}。分班记录{3}，{2}，{1}；{6}，{4}。",
            "01P74110 01P74100 01E74110 01E74100",
        ),
        (
            "跨学科班报名核验。财务{5}。个人情况为{1}、{4}、{6}。{0}；{2}，班级{3}。",
            "01E99110 01E99111 01E99010 01E99011",
        ),
        (
            "技能认证班候选单。学员{2}，{1}，{6}。本期{3}。登记为{0}、{4}、{5}。",
            "01P86110 01E86110 01U86110 01F86110",
        ),
        (
            "讲习班预排表：{3}。状态依次核实为{0}、{2}、{1}。{5}且{4}。本人{6}。",
            "11P93100 00P93100 01U93100 01P93100",
        ),
        (
            "访学意向单，消息设置{6}，材料栏{1}，{5}。审核时{3}，{0}，{4}，{2}。",
            "01F72101 00F72101 11F72101 01E72101",
        ),
        (
            "联合课程分组前收到变动。{4}。{0}，{2}。当前{3}。{5}，{1}，{6}。",
            "01P11100 01P11110 01P11101 01P11111",
        ),
        (
            "院系选课回单，先核实{5}与{6}，再核实{2}、{4}。班内{3}，{1}，{0}。",
            "01P95001 01P95101 01P95000 01P95100",
        ),
    ],
    "print": [
        (
            "产品折页复核单，{0}，质检记录{1}。生产方式{2}，状态{3}，{4}。",
            "512/500/0/0/0/0/6/S/0 511/500/0/0/0/0/6/S/0 512/500/0/0/0/0/6/S/1 511/500/0/0/0/0/6/S/1",
        ),
        (
            "码单重算：物流档位{4}。车间{2}，订单{0}。返检{1}。业务确认{3}。",
            "528/520/3/2/1/4/8/S/1 527/520/3/2/1/4/8/S/1 528/520/3/2/1/3/8/S/1 527/520/3/2/1/3/8/S/1",
        ),
        (
            "包装腰封结算，承印{3}。抽查{1}。交期{4}；批量{2}；{0}。",
            "548/540/5/4/3/2/4/S/0 548/540/5/4/3/3/4/S/0 548/540/5/4/2/2/4/S/0 548/540/5/4/2/3/4/S/0",
        ),
        (
            "教材书签补货：{2}。总量{0}；品质{1}。签单{3}，调度{4}。",
            "567/560/0/0/0/0/7/S/0 566/560/0/0/0/0/7/S/0 566/560/0/0/0/0/1/S/0 566/560/0/0/0/0/7/W/0",
        ),
        (
            "展位桌牌待办：{4}，{3}。返修复点{1}，此前{0}，{2}。",
            "587/580/3/4/1/2/3/S/1 587/580/3/4/1/2/3/W/1 587/580/3/4/1/2/3/B/1 587/580/3/4/1/2/3/C/1",
        ),
        (
            "海报清点记录。生产{0}，{2}，{4}。销售确认{3}。质检数据为{1}。",
            "599/602/4/3/2/1/5/S/1 599/602/4/3/2/2/5/S/1 599/602/4/3/2/3/5/S/1 599/602/4/3/2/5/5/S/1",
        ),
        (
            "档案袋加工排班，工艺{2}。客户要求{4}，订单{3}。{0}，反馈{1}。",
            "626/620/2/1/1/2/3/S/1 626/620/2/1/1/2/3/W/1 626/620/2/1/1/2/3/C/1 626/620/2/1/1/2/3/B/1",
        ),
        (
            "封套质控交接，{1}；订单行{0}。合同栏{3}，采用{2}，{4}。",
            "647/640/6/3/2/3/1/S/0 647/640/6/3/2/3/1/S/1 647/640/6/3/2/3/5/S/0 647/640/6/3/2/3/5/S/1",
        ),
        (
            "讲义出库复点。{0}，{4}。车间报告{1}；工单要求{2}，目前{3}。",
            "660/660/0/0/0/0/8/S/1 660/660/4/2/2/4/8/S/1 660/660/4/2/2/3/8/S/1 660/660/4/2/2/3/8/W/1",
        ),
        (
            "采购卡片验货，登记为{3}。车间{2}，{0}。时限{4}，质量记录{1}。",
            "690/680/0/0/0/0/5/S/1 689/680/0/0/0/0/5/S/1 690/680/5/4/3/6/5/S/1 689/680/5/4/3/6/5/S/1",
        ),
    ],
}


def cases(name, *, families=None, prefix="rewrite", previous=()):
    base = sar_cases.base
    old = (
        (base.COURSE if name == "course" else base.PRINT)
        + sar_cases.epoch_repeat.NEW[name]
        + sar_cases.epoch_pairs.NEW[name]
        + sar_cases.NEW[name]
        + failure_cases.NEW[name]
        + list(previous)
    )
    used = {c for _, codes in old for c in codes.split()}
    templates = {fmt for fmt, _ in old}
    build = base.course if name == "course" else base.printing
    rows = {i: r for i, r in sar_cases.cases(name).items() if not i.startswith("T")}
    for j, (template, codes) in enumerate(NEW[name] if families is None else families):
        require(template not in templates and len(codes.split()) == 4, "repeated family")
        templates.add(template)
        for pos, code in enumerate(codes.split(), 1):
            require(code not in used, "duplicate " + code)
            used.add(code)
            fields, ref = build(code)
            rows[f"T{j * 4 + pos:02}"] = {
                "family_id": f"{prefix}-{name}-{j + 1}",
                "partition": "locked_test",
                "question": template.format(*fields),
                "expected_answer": canonical(ref),
            }
    return rows
