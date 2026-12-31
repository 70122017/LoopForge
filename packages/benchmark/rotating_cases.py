"""New fictional facts for the rotation comparison. All labels are local."""

from random import Random

from packages.benchmark import paired_cases as prior
from packages.benchmark.materials import canonical
from packages.benchmark.skillopt_refund import require


def fleet(i, blind, rng):
    need = rng.randint(2, 8)
    # Exact fit, insufficient (both split policies), spare capacity and old backlog.
    margin = [0, -1, 2, -2, 0, 1, -1, -9, 3, 0, 1, -3, 0, 2, -1, 1][i % 16]
    room = max(-1, need + margin)
    old = rng.randint(9, 13)
    shared, restored = rng.randint(1, 3), rng.randint(0, 3)
    repair = shared + restored + rng.randint(1, 4)
    locked = shared + rng.randint(1, 5)
    stock = old + room + repair + locked - shared - restored
    split = i % 16 in {1, 3, 4, 5, 7, 9, 10, 11, 12}
    if blind and i % 16 in {2, 6, 10}:
        split = not split
    urgent = rng.choice([False, True])
    payment = [
        "已付押金",
        "月结未付",
        "非月结未付",
        "已付押金",
        "已撤销且未付",
        "已付押金",
        "月结未付",
        "已付押金",
        "月结未付",
        "已付押金",
        "已撤销且已付",
        "已付押金",
        "月结未付",
        "非月结未付",
        "已付押金",
        "已付押金",
    ][i % 16]
    fleet = [False] * (stock - repair - locked + shared) + [True] * restored
    blocked = "关闭" if "撤销" in payment else "等款" if payment == "非月结未付" else None
    units = [] if blocked else fleet[old : old + need]
    if not split and len(units) < need:
        units = []
    sent = len(units)
    assert sent == (0 if blocked or (not split and room < need) else max(0, min(need, room)))
    action = blocked or ("全发" if sent == need else "分发" if sent else "候补")
    ans = {
        "处理": action,
        "发运": sent,
        "排队": 0 if blocked else need - sent,
        "快线": urgent and sent >= 2,
        "复查": any(units) or action == "分发",
    }
    if blind:
        text = [
            f"盘点实物{stock}台，维修登记{repair}台，外借锁定{locked}台。有{shared}台同时登记，另有维修机{restored}台已经修复可用",
            f"先前未结订单合计要{old}台，本次另订{need}台",
            "可以先交一部分" if split else "只接受一次交齐",
        ]
    else:
        text = [
            f"库中{stock}台，锁定{locked}，维修{repair}，二者交集{shared}，维修内另有已修好{restored}",
            f"本次申请{need}，须先处理旧单{old}",
            "可拆单" if split else "不可拆单",
        ]
    return text + [payment, "急件" if urgent else "普通件"], ans


def show(i, blind, rng):
    ix = i % 16
    start = rng.randint(1, 5)
    end = rng.randint(23, 26)
    kind = [
        "正片",
        "回看",
        "回看",
        "预告",
        "正片",
        "正片",
        "正片",
        "回看",
        "预告",
        "正片",
        "回看",
        "正片",
        "预告",
        "正片",
        "正片",
        "回看",
    ][ix]
    day = [
        end,
        end + 1,
        end + 3,
        start,
        start + 1,
        start - 1,
        end,
        end + 2,
        end,
        start,
        end + 1,
        end + 1,
        end + 1,
        end - 1,
        start,
        end,
    ][ix]
    area = ["全区，本地播放", "全区，外区播放", "仅限本地，申请外区"][
        [0, 1, 1, 1, 0, 0, 2, 0, 2, 1, 2, 0, 1, 0, 0, 1][ix]
    ]
    state = "已下架" if ix in (8, 11) else "待审" if ix in (4, 5) else "已审"
    left = [1, 2, 1, 0, 3, 0, 2, 0, 3, 2, 1, 3, 2, 0, 3, 1][ix]
    if blind and ix in {0, 1, 4, 7, 13, 14, 15}:
        area = "全区，外区播放" if area == "全区，本地播放" else "全区，本地播放"
    if blind and ix in {2, 5, 9, 11, 12}:
        left = (left + 1) % 4
    held = int(left > 0 and rng.random() < 0.65)
    used, lock, dup = rng.randint(9, 17), rng.randint(3, 7), rng.randint(1, 2)
    total = left + used + lock - dup - held
    quota = set(range(total)) - set(range(used)) - set(range(used - dup, used - dup + lock - held))
    assert len(quota) == left and lock >= held + dup
    grace = kind == "回看" and end < day <= end + 2
    legal = (start <= day <= end or grace) and "仅限" not in area
    action = (
        "撤播"
        if state == "已下架"
        else "拒播"
        if not legal
        else "等审"
        if state == "待审"
        else "等额"
        if not quota and kind == "正片"
        else "放行"
    )
    ok = action == "放行"
    cost = int(ok and kind == "正片")
    ans = {
        "处理": action,
        "扣次": cost,
        "余次": len(quota) - cost,
        "加标": ok and ("外区" in area or grace),
        "复审": ok and (grace or (cost == 1 and left == 1)),
    }
    if blind:
        text = [
            f"本月{start}号生效，{end}号为许可最后一天，拟播日为{day}号",
            f"合同共{total}次，播过{used}次，冻结锁定{lock}次，其中与已播重复{dup}次。申请自身预留在锁定中{held}次",
        ]
    else:
        text = [
            f"欲播{day}日，授权区间{start}日至{end}日",
            f"锁定{lock}次（本次占{held}），已用{used}次，重复统计{dup}次，合同总次数{total}",
        ]
    return text + [area, state, "首播在授权期内的回看" if kind == "回看" else kind], ans


def task(name):
    legacy = prior.task(name)
    rows = {k: v for k, v in legacy["cases"].items() if k.startswith(("D", "V"))}
    gen = fleet if name == "rental" else show
    facts = set()
    for blind, count in ((False, 48), (True, 32)):
        rng = Random(20261227 + int(blind))
        for i in range(count):
            while True:
                parts, ans = gen(i, blind, rng)
                if tuple(parts) not in facts:
                    break
            facts.add(tuple(parts))
            group = i // 4
            order = list(range(len(parts)))
            Random(120 * int(blind) + group).shuffle(order)
            label = (
                ("交班复核", "异地转办", "当日清单", "复核请求")[group % 4]
                if blind
                else ("值班报告", "申请详情", "工作记录", "登记情况")[group % 4]
            )
            q = label + "。" + ("。 " if blind else "；").join(parts[j] for j in order) + "。"
            key = f"T{i + 1:02}" if blind else f"D{i + 17:02}"
            rows[key] = {
                "question": q,
                "partition": "locked_test" if blind else "train",
                "family_id": f"{name}-rotation-{key[0]}-{group}",
                "expected_answer": canonical(ans),
            }
    require(len(rows) == 108 and len({r["question"] for r in rows.values()}) == 108, "duplicate")
    return {**legacy, "cases": rows}
