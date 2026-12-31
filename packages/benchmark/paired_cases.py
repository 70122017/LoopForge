"""Two synthetic businesses. Only questions and seed skills go to the answering model."""

from itertools import product
from random import Random

from packages.benchmark.materials import canonical, digest
from packages.benchmark.skillopt_refund import require

RENT = """你是虚构的器材租赁履约专员，核算本次发运，库存、维修和订单均按台计。
## 发货
在库含维修机、外借锁定机，两者可能重叠，计一次即可。已修复数来自维修且不在锁定范围内，可用。优先履行旧单；有富余再按本单需求安排。可拆单时能发多少发多少，不可拆单必须满足全部需求。
## 路由
撤销单关闭。未交押金等款，月结客户可免等待。可正常处理的按实际发出量选全发、分发或候补。关闭或等款不安排发运也不排队；其余未满足数量进队。
## 跟单
急件优先。动用修复机要复查，普通机先发，旧单也先占普通机。分发要复查。只有真正安排出车的急件可获快线，快线至少发两台。
## 输出格式
仅返回五键 JSON，发运、排队为整数，处理为关闭、等款、候补、分发、全发之一，快线、复查为布尔值。只给建议。"""

AIR = """你是虚构节目库的排播专员，判断一次申请及其影响。日号是授权期所在月的自然日。
## 授权
已下架的撤播。授权期首尾都有效，过期或尚未生效通常拒播。首播已在期内完成的回看，期末后另有两天宽限。限本地权不可外区播。素材未审先等审，授权不符优先拒播。
## 次数
可用次数是合同总次减已用和锁定，再冲回两者重叠。锁定中含本次预约的一个名额时，可释放给本次，该名额不在重叠中。次数不能为负。正片扣一次，回看和预告免扣。需扣但无可用次数就等额。其余放行。提前退出不扣次数。
## 标记
余次填本次处理后可用次数（不论状态均按上述口径计入本次预约）。加标只针对放行的外区或宽限期播放。宽限放行或正片扣完最后一次需要复审，等审与等额只等处理。
## 输出格式
仅返回五键 JSON，处理为撤播、拒播、等审、等额、放行之一，扣次和余次为整数，加标和复审为布尔值。只给建议。"""

# Each line covers one dispatch profile. Relative capacity, contract status and priority
# are varied independently of the inventory facts. Physical units are never double counted.
RENT_ROWS = [
    # demand, surplus BEFORE current dispatch, split, payment, urgent, repaired
    (4, 0, 0, "押金已付", 1, 2),
    (6, -3, 1, "月结未付", 1, 1),
    (5, -1, 0, "押金已付", 1, 2),
    (2, 2, 0, "未付非月结", 0, 1),
    (3, 1, 1, "已撤销且未付", 1, 0),
    (3, -2, 1, "押金已付", 1, 2),
    (4, 2, 0, "月结未付", 0, 2),
    (5, -6, 1, "押金已付", 1, 1),
    (3, 0, 1, "月结未付", 0, 0),
    (1, 1, 0, "押金已付", 1, 2),
    (7, -2, 1, "押金已付", 0, 0),
    (3, -2, 0, "月结未付", 1, 1),
    (6, 1, 0, "押金已付", 0, 3),
    (2, 0, 1, "未付非月结", 1, 1),
    (4, -1, 1, "已撤销且已付", 1, 1),
    (4, 1, 1, "押金已付", 1, 0),
]


def rental(i):
    demand, margin, split, pay, rush, repaired = RENT_ROWS[i % 16]
    if i >= 16:
        demand += (i // 16) % 3
        split ^= i % 5 == 1
        rush ^= i % 3 == 0
        if i % 8 == 5:
            margin = 1 - demand
    capacity = demand + margin
    old = 4 + i % 5
    overlap = (i // 2) % 3
    repair = overlap + repaired + 1 + i % 2
    locked = overlap + 2 + i % 3
    stock = capacity + old + repair + locked - overlap - repaired
    available = stock - repair - locked + overlap + repaired
    regular = available - repaired
    require(regular >= 0 and overlap <= min(repair - repaired, locked), "inconsistent fleet")
    status = "关闭" if "撤销" in pay else "等款" if pay == "未付非月结" else None
    sent = 0 if status or (capacity < demand and not split) else min(demand, max(0, capacity))
    wait = 0 if status else demand - sent
    action = status or ("候补" if not sent else "分发" if wait else "全发")
    result = {
        "发运": sent,
        "排队": wait,
        "处理": action,
        "快线": bool(rush and sent >= 2),
        "复查": bool(sent and (wait or old + sent > regular)),
    }
    fields = [
        f"在库{stock}，维修{repair}，锁定{locked}，维修与锁定重叠{overlap}，维修中已修复{repaired}",
        f"旧单需{old}，本单要{demand}",
        "可拆单" if split else "不可拆单",
        pay,
        "加急" if rush else "普通时效",
    ]
    if i >= 28:
        fields[0] = (
            f"仓内总计{stock}台。锁定清单有{locked}台，其中{overlap}台也在维修册。维修册共{repair}台，含已修复可用{repaired}台"
        )
        fields[1] = f"新单申请{demand}台，排在它前面的订单需要{old}台"
        fields[2] = "允许部分履行" if split else "要求一次发齐"
    elif i >= 16:
        fields[1] = f"需先满足旧单{old}台，再处理新申请{demand}台"
        fields[0] = (
            f"合计{stock}台，锁定{locked}台，维修册{repair}台（两份名单交叉{overlap}台，另有{repaired}台修好）"
        )
    return fields, result


def broadcast(i, profile):
    kind, day, area, check, quota, held = profile
    day += i % 3
    end = 20 + i % 3
    start = 6 + i % 3
    used, locked, dup = 3 + i % 6, 2 + i % 4, i % 2
    total = quota + used + locked - dup - held
    require(total >= used + locked - dup and held <= locked - dup, "impossible reservation")
    left = total - used - locked + dup + held
    late = kind == "期内首播的回看" and end < day <= end + 2
    valid = (start <= day <= end or late) and area != "限本地申请外区"
    action = (
        "撤播"
        if check == "已下架"
        else "拒播"
        if not valid
        else "等审"
        if check == "待审"
        else "等额"
        if kind == "正片" and left == 0
        else "放行"
    )
    ok = action == "放行"
    cost = int(ok and kind == "正片")
    result = {
        "处理": action,
        "扣次": cost,
        "余次": left - cost,
        "加标": bool(ok and ("外区" in area or late)),
        "复审": bool(ok and (late or (cost and left == 1))),
    }
    return [
        kind,
        (
            f"授权{start}日至{end}日，申请{day}日"
            if i < 16
            else f"拟在{day}日排播，许可窗口{start}日至{end}日"
            if i < 28
            else f"想排在{day}号，权利自{start}号起，{end}号到期"
        ),
        area,
        check,
        (
            f"总次{total}，已用{used}，锁定{locked}，已用与锁定重合{dup}，锁定中含本次预约{held}次"
            if i < 28
            else f"已播记录{used}次、锁定记录{locked}次，两边同记{dup}次。合同上限{total}次，本申请在锁定中占{held}次"
        ),
    ], result


def schedule():
    # Cases are fictional. No contract, rights holder, real assets or external data.
    p, r, t = "正片", "期内首播的回看", "预告"
    a, b, c = "全区申请本地", "全区申请外区", "限本地申请外区"
    y, w, x = "已审", "待审", "已下架"
    core = [
        (p, 20, a, y, 1, 1),
        (p, 10, b, y, 0, 0),
        (r, 22, a, y, 0, 0),
        (r, 23, b, y, 2, 1),
        (p, 5, a, w, 1, 0),
        (t, 12, b, y, 0, 0),
        (p, 20, c, y, 1, 1),
        (p, 10, a, w, 2, 0),
        (r, 21, c, y, 0, 0),
        (p, 21, b, x, 3, 1),
        (t, 21, a, y, 1, 0),
        (p, 6, b, y, 2, 1),
        (r, 10, b, y, 0, 0),
        (p, 10, a, y, 1, 0),
        (r, 21, b, w, 2, 1),
        (p, 8, b, y, 3, 0),
    ]
    rng = Random(977)
    for j in range(3):
        variants = [
            (k, d, l, s, q, h)
            for k, d, l, s, q, h in product(
                [p, r, t], [5, 6, 15, 20, 21, 22, 23], [a, b, c], [y, w, x], [0, 1, 2, 3], [0, 1]
            )
            if q >= h
        ]
        for k, d, l, s, q, h in core[:16]:
            choices = [
                v
                for v in variants
                if v not in core
                and v[0] == k
                and v[3] == s
                and (v[2] == c) == (l == c)
                and (v[1] < 6, v[1] > 20, v[1] > 22) == (d < 6, d > 20, d > 22)
                and (k != p or min(v[4], 2) == min(q, 2))
            ]
            if not choices:
                choices = [
                    v for v in variants if v not in core and v[0] == k and v[3] == s and v[4] == q
                ]
            core.append(rng.choice(choices))
    return core


def task(name):
    require(name in ("rental", "airing"), "unknown business")
    seed = RENT if name == "rental" else AIR
    from skillopt.optimizer.appendix import inject_empty_appendix_field

    seed = inject_empty_appendix_field(seed).strip()
    goal = (
        "核对可发量、优先级、履约和复查" if name == "rental" else "核对排播授权、计次、加标和复审"
    ) + "，修复错误并保留已有正确行为。"
    cases = {}
    seen = set()
    profiles = schedule()
    i = 0
    for split, prefix, number in [
        ("train", "D", 16),
        ("validation", "V", 12),
        ("locked_test", "T", 32),
    ]:
        for j in range(number):
            values, answer = rental(i) if name == "rental" else broadcast(i, profiles[i])
            require(digest(values) not in seen, "duplicate facts")
            seen.add(digest(values))
            # Each template family has its own field order and wording, unique across partitions.
            family = i // 4
            order = list(values)
            order = order[family % 5 :] + order[: family % 5]
            if family // 5 == 1:
                order.reverse()
            if family // 5 == 2:
                order = order[::2] + order[1::2]
            heading = [
                "受理记录",
                "内部便签",
                "请复核申请",
                "处理清单",
                "交接单",
                "值班员收到",
                "待处理摘要",
                "早班留言",
                "分部转单",
                "批次资料",
                "晚班记录",
                "现场请求",
                "后台回单",
                "转交事项",
                "当日登记",
            ][family]
            prompt = (
                heading + "。" + ["；", " / ", "。", "，另有"][(family // 3) % 4].join(order) + "。"
            )
            cases[f"{prefix}{j + 1:02}"] = {
                "partition": split,
                "family_id": f"{name}-{family}",
                "question": prompt,
                "expected_answer": canonical(answer),
            }
            i += 1
    return {
        "seed": seed,
        "goal": goal,
        "protected": [],
        "cases": cases,
        "settings": {"target": [0, 192], "optimizer": [0.7, 4096]},
    }
