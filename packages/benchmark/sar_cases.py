"""Frozen synthetic tasks for the paired single-epoch SAR study."""

from collections import Counter

from packages.benchmark import epoch_cases as base
from packages.benchmark import epoch_coverage, epoch_pairs, epoch_repeat
from packages.benchmark.materials import canonical, digest
from packages.benchmark.skillopt_refund import require

SPLITS = {"train": 24, "validation": 16, "locked_test": 40}

# Each template is one family. The first two supplement D and V respectively.
# T has new inputs and sources, never copied from an earlier acceptance.
NEW = {
    "course": [
        (
            "增额抽签登记。{0}，{1}，{2}。池内{3}，申请人{4}，{5}，{6}。",
            "01P44110 01P44111 01P44011 01P43111",
        ),
        (
            "现场候场核验｜资格卡 {4}｜班额 {3}｜{1}｜{6}｜{5}｜当前{0}，{2}",
            "01P66100 01P66101 01P66001 01P65101",
        ),
        (
            "学分银行对账单。{5}，{1}，学生{4}。教务记录{2}。{0}，现{3}，{6}。",
            "01P99010 01P99110 01P99111 01P98111",
        ),
        (
            "研学团名单变动：{0}。班主任核实{1}、{2}。班内{3}。{4}，{6}，{5}。",
            "01P88000 01P88100 01P88101 01P87101",
        ),
        (
            "外校旁听凭条，{2} / {1} / {0}。申请人{6}、{4}。费用栏为{5}，旁听班{3}。",
            "01E99000 01E99101 01E96100 01E96011",
        ),
        (
            "线上异步班答疑记录，学籍{1}，课程门槛一栏为{2}，申请人{4}。财务{5}。{0}，{6}，{3}。",
            "00F92000 00P93111 01U95110 01F99111",
        ),
        (
            "学员服务台变更日志。事项状态为{0}，联系授权为{6}。档案为{1}。课务处记录{3}、{4}、{2}。{5}。",
            "11P99011 10F94011 11U93100 11E97101",
        ),
        (
            "定向培训线上复审。先记录偏好与付款：{6}、{5}；学生{4}，教室名册{3}。{2}。最终{1}，{0}。",
            "01P94000 01P94001 01P94101 01P97110",
        ),
        (
            "暑校凭证：课程状态{2}。可用名额表显示{3}。核验项{1}，申请项{0}。{5}，{4}，{6}。",
            "00E99110 00U95101 01U99001 01U99000",
        ),
        (
            "实践课冲突排查。人数栏{3}。联系记录{6}，请按{0}、{1}、{2}办理，另有{5}、{4}两项信息。",
            "01P00011 01P00110 01E00101 01E00010",
        ),
        (
            "调研团录入摘要 {4}，{6}。原缴费单{5}。{1}，{3}。选课系统里{0}且{2}。",
            "01P55111 01P55110 01P55011 01P54111",
        ),
        (
            "双学位课程抽查。校验结果：{1}。现场登记{3}，学员{4}，申请状态为{0}。缴费{5}。补充：{6}、{2}。",
            "01E87111 00E87111 11E87111 01F87111",
        ),
    ],
    "print": [
        (
            "包装工段计数卡。{0}，{1}，按{2}处理，状态{3}，{4}。",
            "95/90/0/0/0/0/5/S/0 94/90/0/0/0/0/5/S/0 95/90/1/1/1/1/5/S/0 95/90/1/1/1/0/5/S/0",
        ),
        (
            "驻厂检验登记：合同{3}。实物记录{1}，{0}。工艺单标为{4}，采用{2}。",
            "108/100/2/1/1/2/4/S/1 107/100/2/1/1/2/4/S/1 107/100/0/0/0/0/4/S/1 108/100/0/0/0/0/4/S/1",
        ),
        (
            "影集接收单：{0}。质检报告为{1}。配送时限标{4}，客户{3}，班组用{2}。",
            "126/120/0/0/0/0/6/S/1 125/120/0/0/0/0/6/S/1 126/120/0/0/0/0/1/S/1 120/120/0/0/0/0/6/S/1",
        ),
        (
            "物料厂会议纪要。装订师确认{2}，品管员确认{1}，跟单员确认{3}和{4}。账本为{0}。",
            "140/130/3/2/1/4/5/S/0 139/130/3/2/1/4/5/S/0 140/130/3/2/1/3/5/S/0 140/130/3/2/1/4/1/S/0",
        ),
        (
            "样书柜台录入：处置前{3}，交期{4}。生产数栏{0}，记录{1}。装订规格为{2}。",
            "152/150/2/1/1/0/3/W/1 152/150/2/1/1/2/3/W/1 150/150/0/0/0/0/1/W/0 154/150/2/1/1/1/3/W/0",
        ),
        (
            "外包终止明细｜检验 {1}｜产能 {2}｜签约 {3}｜催办 {4}｜任务量 {0}",
            "165/160/2/3/2/1/4/C/1 165/160/2/3/2/1/4/B/1 165/160/2/3/2/3/4/B/0 160/160/0/0/0/0/1/C/0",
        ),
        (
            "票册验货：{4}。现场检查得{1}。作业记录{0}，{2}。确认页写着{3}。",
            "170/173/4/3/2/1/1/S/0 170/173/4/3/2/2/1/S/0 170/173/4/3/2/5/1/S/1 170/173/4/3/0/1/1/S/1",
        ),
        (
            "海报复点便笺。件数{0}。复核产线为{2}。{3}。单上写{4}。缺陷统计为{1}。",
            "194/180/0/0/0/0/7/S/0 193/180/0/0/0/0/7/S/0 195/180/0/0/0/0/7/S/0 194/180/0/0/0/0/7/W/0",
        ),
        (
            "相册补货：时效为{4}，{3}。按{2}计。质量签附{1}，数量签附{0}。",
            "202/200/3/3/3/0/4/S/1 202/200/3/3/3/1/4/S/1 202/200/3/3/3/3/4/S/1 204/200/3/3/3/3/4/S/1",
        ),
        (
            "培训手册车间。本班生产{0}。截止交班时{3}，采用{2}，时效{4}，统计缺页等结果为{1}。",
            "215/213/2/3/1/2/1/S/1 215/213/2/3/1/2/1/W/1 215/213/2/3/1/2/1/B/1 215/213/2/3/1/2/1/C/1",
        ),
        (
            "快件归档表：合同量与入库数 {0}，排产优先级 {4}。瑕疵清点 {1}。工单状态 {3}；采用{2}。",
            "228/224/2/3/0/5/4/S/0 228/224/2/3/0/5/4/S/1 228/224/2/3/0/4/4/S/0 228/224/2/3/0/4/4/S/1",
        ),
        (
            "宣传页尾单。客户目前{3}。工艺{2}，出货要求{4}。仓管实录{0}，检验汇总{1}。",
            "240/242/3/3/2/2/6/S/1 240/242/3/3/2/1/6/S/1 240/242/3/3/2/4/6/S/1 240/242/3/3/2/2/6/W/1",
        ),
    ],
}


def cases(name):
    groups = base.COURSE if name == "course" else base.PRINT
    used = {
        code
        for _, codes in groups + epoch_repeat.NEW[name] + epoch_pairs.NEW[name]
        for code in codes.split()
    }
    rows = {k: v for k, v in base.cases(name).items() if not k.startswith("T")}
    build = base.course if name == "course" else base.printing
    for i, (template, codes) in enumerate(NEW[name]):
        prefix, partition, offset = (
            ("D", "train", 20)
            if i == 0
            else ("V", "validation", 12)
            if i == 1
            else ("T", "locked_test", 4 * (i - 2))
        )
        require(len(codes.split()) == 4, "family size")
        for j, code in enumerate(codes.split(), 1):
            require(code not in used, f"case reused: {name} family {i} row {j}")
            used.add(code)
            fields, ref = build(code)
            rows[f"{prefix}{offset + j:02}"] = {
                "family_id": f"sar-{name}-{i}",
                "partition": partition,
                "question": template.format(*fields),
                "expected_answer": canonical(ref),
            }
    return dict(sorted(rows.items(), key=lambda kv: ("DVT".index(kv[0][0]), kv[0])))


def contrasts(name, facts, ref):
    if name == "course":
        checks = {
            "reserved_non_exempt": ref["占席"] and ref["复核"] and facts[2] == "先修合格",
            "admitted_opt_out": ref["占席"] and not facts[-1],
            "ordinary_with_access": ref["占席"] and facts[5] and not ref["复核"],
        }
    else:
        gap = facts[0] - facts[1]
        clean = ref["补印"] > 0 and facts[6] > 1 and ref["合格"] == facts[1]
        checks = {
            "exact_pack": clean and ref["补印"] == gap and not ref["复核"],
            "extra_pack": clean and ref["补印"] > gap and ref["复核"],
        }
    return checks


def audit(name, rows):
    read = epoch_coverage.course if name == "course" else epoch_coverage.printing
    require(Counter(r["partition"] for r in rows.values()) == SPLITS, "split changed")
    families, seen, coverage = {}, set(), {}
    for key, row in rows.items():
        part, family = row["partition"], row["family_id"]
        require(dict(zip("DVT", SPLITS))[key[0]] == part, "incorrect partition")
        require(families.setdefault(family, part) == part, "family overlap")
        facts, ref, _ = read(row["question"])
        require(
            facts not in seen and canonical(ref) == row["expected_answer"], "input or label drift"
        )
        seen.add(facts)
        checks = contrasts(name, facts, ref)
        coverage.setdefault(part, Counter()).update({k: int(v) for k, v in checks.items()})
    require(all(min(c.values()) > 0 for c in coverage.values()), "missing contrast")
    require(Counter(families.values()) == {k: v // 4 for k, v in SPLITS.items()}, "family count")
    return {
        "sha256": digest(rows),
        "families": dict(Counter(families.values())),
        "coverage": coverage,
    }
