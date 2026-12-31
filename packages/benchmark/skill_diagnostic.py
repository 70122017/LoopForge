"""Development-only reference Skill diagnostic. Default is a local preflight."""

import argparse
import asyncio
import gzip
import json
import re
import time
from collections import Counter

import httpx

from packages.benchmark import epoch_study as site
from packages.benchmark.materials import canonical, digest
from packages.benchmark.skillopt_refund import ROOT, require, write
from packages.benchmark.skillopt_three_audit import rental_label

NAME = "skillopt-diagnostic-01"
ARCHIVE = ROOT / "docs/checkpoints/2026-12-28" / NAME
OUT = ROOT / "benchmark_runs" / NAME
PRIOR = ARCHIVE.with_name("skillopt-three-01")
CAP = 4_000_000
LIMIT = 1152
DEV = {
    "rental": "50073fa78e9d47f78e728bd60249adc1ef31c2df8b263eed939fcdf3523fe2c7",
    "airing": "0e337021abc9a1c9a5861f5dc080d667721deae059508f6f26f41ed835dc4a26",
}
SEED = {
    "rental": "e2565b99fd35709652d2975d1e24f00791dac929326434838a2ccb23a67976b0",
    "airing": "b0e3ae8d6cff6e9ad2b29792bea1a27d0acd2b34b676d4be9884f4509da61b51",
}


def airing_label(text):
    """Read only the two existing development templates, independently of their generator."""

    def numbers(pattern):
        return tuple(map(int, re.search(pattern, text).groups()))

    if "欲播" in text:
        day, start, end = numbers(r"欲播(\d+)日，授权区间(\d+)日至(\d+)日")
        locked, held, used, overlap, total = numbers(
            r"锁定(\d+)次（本次占(\d+)），已用(\d+)次，重复统计(\d+)次，合同总次数(\d+)"
        )
    else:
        start, end, day = numbers(r"授权(\d+)日至(\d+)日，申请(\d+)日")
        total, used, locked, overlap, held = numbers(
            r"总次(\d+)，已用(\d+)，锁定(\d+)，已用与锁定重合(\d+)，锁定中含本次预约(\d+)次"
        )
    require(
        1 <= start <= end <= 31 and 1 <= day <= 31 and overlap + held <= locked and overlap <= used,
        "invalid rights",
    )
    free = max(0, total - used - (locked - overlap - held))
    grace = bool(re.search(r"期内首播的回看|首播在授权期内的回看", text)) and day - end in (1, 2)
    external = "外区" in text
    feature = "正片" in text
    if "已下架" in text:
        action = "撤播"
    elif (external and "限本地" in text) or not (start <= day <= end or grace):
        action = "拒播"
    elif "待审" in text:
        action = "等审"
    elif feature and free == 0:
        action = "等额"
    else:
        action = "放行"
    allowed = action == "放行"
    cost = int(allowed and feature)
    return {
        "处理": action,
        "扣次": cost,
        "余次": free - cost,
        "加标": allowed and (external or grace),
        "复审": allowed and (grace or (feature and free == 1)),
    }


def plan():
    dev = json.loads((ARCHIVE / "dev.json").read_text())
    require(dev.keys() == DEV.keys(), "business drift")
    skills = {}
    for name, signature in DEV.items():
        rows = dev[name]
        require(
            digest(rows) == signature and set(rows) == {f"D{i:02}" for i in range(1, 65)},
            "development drift",
        )
        require(len({r["question"] for r in rows.values()}) == 64, "duplicate question")
        read = rental_label if name == "rental" else airing_label
        for k, r in rows.items():
            require(
                r["partition"] == "train"
                and canonical(read(r["question"])) == r["expected_answer"],
                name + k,
            )
        a = (PRIOR / f"{name}-original.txt").read_text()
        require(digest(a) == SEED[name], "seed drift")
        skills[name] = {"A": a}
        for arm in "BC":
            body = (ARCHIVE / "references" / name / f"{arm}.md").read_text().strip()
            require(
                body.endswith(a[a.index("## 输出格式") :]) and not re.search(r"[DVT]\d\d", body),
                "contract drift",
            )
            skills[name][arm] = body
    p = {
        "dev": dev,
        "skills": skills,
        "cap_micro_cny": CAP,
        "limit": LIMIT,
        "endpoint": site.ENDPOINT,
        "retry": 0,
    }
    p["order"] = []
    for rep in range(1, 4):
        for i in range(64):
            for j in range(3):
                for name in DEV:
                    k = f"D{i + 1:02}"
                    arm = "ABC"[(i + j + rep - 1) % 3]
                    data = site.post(skills[name][arm], dev[name][k]["question"])
                    require(not site.UNSAFE.search(canonical(data)), "unsafe payload")
                    p["order"].append((rep, name, k, arm, digest(data)))
    require(
        len(p["order"]) == LIMIT and set(Counter(x[-1] for x in p["order"]).values()) == {3},
        "invalid repeats",
    )
    return p


def payload(p, job):
    _, name, k, arm, h = job
    data = site.post(p["skills"][name][arm], p["dev"][name][k]["question"])
    require(digest(data) == h, "payload drift")
    return data


async def execute(p, path, client):
    """Reserve a full wave before dispatch. Never retry an ambiguous call."""
    path.mkdir()
    write(path / "plan.json", p)
    started = time.monotonic()
    rows = []
    used = 0

    async def send(n, req, reserve):
        folder = path / f"call-{n:04}"
        folder.mkdir()
        meter = site.Single(folder)
        meter.limit_micro_cny = reserve
        meter.limit_calls = 1
        job = p["order"][n - 1]
        try:
            await meter.send(job[3], "target", None, req, client.send)
        except site.StopSearch as exc:
            write(folder / "error.json", {"error": str(exc), "reserve": reserve})
            return {"error": str(exc), "cost": reserve, "request_sha256": job[-1]}
        return dict(meter.receipts[0], cost=meter.used)

    limit = min(LIMIT, p["limit"])
    require(len(p["order"]) == limit and p["retry"] == 0, "invalid diagnostic size")
    for offset in range(0, limit, 12):
        wave = []
        for n, job in enumerate(p["order"][offset : offset + 12], offset + 1):
            data = payload(p, job)
            req = client.build_request("POST", site.ENDPOINT, json=data)
            reserve = site.reservation(req.content, data)
            wave.append((n, req, reserve))
        if used + sum(r for _, _, r in wave) > min(CAP, p["cap_micro_cny"]):
            break
        batch = await site.drain(send(*args) for args in wave)
        rows.extend(batch)
        used += sum(r["cost"] for r in batch)
        if len(rows) % 96 == 0 or any("error" in r for r in batch):
            print(len(rows), used, Counter(r.get("error", "ok") for r in rows), flush=True)
        if any("error" in r for r in batch) and (
            all("error" in r for r in batch)
            or any(r.get("error", "").startswith("provider HTTP 4") for r in batch)
        ):
            break
    result = {
        "plan_sha": digest(p),
        "rows": rows,
        "elapsed_s": round(time.monotonic() - started, 2),
        "micro_cny": used,
    }
    write(path / "result.json", result)
    return result


async def live(p, *, out=OUT, archive=ARCHIVE):
    from dotenv import dotenv_values

    require(not out.exists() and not (archive / "receipts.json.gz").exists(), "already started")
    require(site.ENDPOINT == "https://api.deepseek.com/chat/completions", "wrong endpoint")
    key = dotenv_values(ROOT / ".env", interpolate=False).get("LOOPFORGE_GEPA_MODEL_API_KEY")
    require(bool(key), "missing project key")
    async with httpx.AsyncClient(
        headers={"Authorization": "Bearer " + key},
        timeout=120,
        trust_env=False,
        follow_redirects=False,
    ) as client:
        result = await execute(p, out, client)
    archive.mkdir(parents=True, exist_ok=True)
    with gzip.open(archive / "receipts.json.gz", "xt", encoding="utf-8") as f:
        f.write(canonical(result))
    print(len(result["rows"]), result["micro_cny"], result["elapsed_s"])


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--live-plan-sha")
    args = parser.parse_args()
    p = plan()
    print(digest(p))
    if args.live_plan_sha:
        require(args.live_plan_sha == digest(p), "plan drift")
        asyncio.run(live(p))
