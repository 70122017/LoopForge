"""Offline accounting and reproducibility for the epoch study. Never calls a model."""

import argparse
import asyncio
import csv
import gzip
import hashlib
import io
import json
import tempfile
from collections import Counter
from pathlib import Path

import httpx

from packages.benchmark.epoch_study import (
    ARCHIVE,
    ARMS,
    ENDPOINT,
    GRADER,
    OUT,
    UNSAFE,
    Study,
    acceptance,
    checkpoints,
    digest,
    events,
    freeze,
    plan,
    post,
    require,
    reservation,
    score,
    summarize,
    train,
)
from packages.benchmark.materials import load
from packages.loop_core.budget import ResourceBudgetExhausted
from packages.optimizers.skillopt_bridge import IncompleteBatch


def collect(directory, expected=plan):
    protocol = load(directory / "plan.json")
    require(digest(protocol) == digest(expected()), "changed plan")
    frozen = load(directory / "freeze.json")
    output = {}
    for name in protocol["tasks"]:
        runs = {
            f"{seed}-{arm}": load(directory / name / f"{seed}-{arm}" / "search.json")
            for seed in protocol["seeds"]
            for arm in ARMS
        }
        output[name] = {
            "search": runs,
            "frozen": frozen[name],
            "test": load(directory / name / "test/test.json"),
        }
    return {"plan": protocol, "results": output}


def account(items):
    return {
        "requests": len(items),
        "tokens": sum(r["input"] + r["output"] for r in items),
        "hit": sum(r["cached"] for r in items),
        "micro": sum(r["cost"] for r in items),
        "request_ms": sum(r["elapsed_ms"] for r in items),
    }


def review(record, expected_plan=plan):
    protocol = record["plan"]
    require(digest(protocol) == digest(expected_plan()), "plan drift")
    require(record["results"].keys() == protocol["tasks"].keys(), "missing task")
    seeds = protocol["seeds"]
    reports = {}
    receipts = []
    retries = 0
    reserved = []
    for name, group in record["results"].items():
        p = protocol["tasks"][name]
        runs = group["search"]
        require(set(runs) == {f"{seed}-{arm}" for seed in seeds for arm in ARMS}, "missing run")
        frozen = freeze(runs, p, seeds)
        require(group["frozen"] == frozen, "frozen version mismatch")
        test = group["test"]
        by_hash = {digest(t): t for t in frozen["texts"].values()}
        expected = {(h, i) for h in by_hash for i in p["cases"] if i.startswith("T")}
        for row in test["receipts"]:
            h, idx = row["system_sha"], row["case"]
            expected.remove((h, idx))
            case = p["cases"][idx]
            require(
                row["request_sha256"] == digest(post(by_hash[h], case["question"])), "test hash"
            )
            require(
                test["rows"][h][idx] == score(GRADER, case, row["content"]), "test score mismatch"
            )
        require(not expected and set(test["rows"]) == set(by_hash), "incomplete holdout")
        receipts.extend(test["receipts"])
        report = summarize(runs, frozen, test, seeds)
        reports[name] = report
        report["test_usage"] = account(test["receipts"])
        require(report["test_usage"]["micro"] <= protocol["max_micro_per_test_task"], "test cap")
        for tag, r in runs.items():
            rows = r["receipts"]
            receipts.extend(rows)
            retries += len(r["retries"])
            require(
                len(r["retries"]) <= 2
                and sum(x["input"] + x["output"] for x in rows) == r["tokens"],
                "usage",
            )
            detail = report["runs"][tag]
            detail["seconds"] = r["seconds"]
            detail["usage"] = account(rows)
            extra = r.get("unconfirmed", [])
            if r.get("interrupted"):
                verify_interrupted(r, p)
            elif extra:
                last = events(r)[-1]
                require(
                    last["decision"] == "budget_exhausted"
                    and last["candidate_id"] != r["retained"]
                    and "positions" in last,
                    "incomplete candidate entered selection",
                )
                text = r["versions"][str(last["candidate_id"])]
                for i, pending in enumerate(extra, 1):
                    body = post(text, p["cases"][f"D{i:02}"]["question"])
                    body["temperature"] = 0.0
                    require(digest(body) == pending["request_sha256"], "unconfirmed request drift")
            reserved.extend(extra)
            detail["usage"]["unconfirmed"] = len(extra)
            detail["usage"]["requests"] += len(extra) + len(r["retries"])
            detail["usage"]["micro"] += sum(x["reserved_micro_cny"] for x in extra)
            require(detail["usage"]["micro"] == detail["cost"], "training cost")
            require(detail["usage"]["micro"] <= protocol["max_micro_per_training"], "arm cap")
            detail["stages"] = {
                k: account([x for x in rows if x.get("phase", "optimizer") == k])
                for k in ("train", "validation", "rollout_prev", "rollout_curr", "optimizer")
            }
            if r.get("interrupted"):
                detail["stages"]["incomplete"] = account(
                    [x for x in rows if x.get("phase") == "incomplete"]
                )
                detail["interrupted"] = r["interrupted"]
            completed = checkpoints(r, p)
            detail["accepted_at_micro"] = completed
            detail["matched_candidate"] = next(
                (
                    cid
                    for cost, cid in reversed(completed)
                    if cost <= frozen["common_micro"][tag.split("-")[0]]
                ),
                None,
            )
            detail["first_candidate"] = completed[0][1] if completed else None
            detail["final_candidate"] = r["retained"]
            detail["decisions"] = []
            by_cid = {
                x["candidate_id"]: int(sum(x["scores"]))
                for x in r["trace"]["batches"]
                if x["partition"] == "validation"
            }
            parent = None
            detail["baseline_validation"] = by_cid[None]
            for e in events(r):
                require(e["parent_candidate_id"] == parent, "incorrect parent")
                cid = e.get("candidate_id")
                if e.get("decision") == "accepted":
                    require(by_cid[cid] > by_cid[parent], "accepted without improvement")
                    parent = cid
                elif e["decision"] == "execution_error" and r.get("interrupted"):
                    require(cid not in by_cid, "partial candidate reached validation")
                elif cid is not None and e["decision"] != "budget_exhausted":
                    require(by_cid[cid] <= by_cid[parent], "improvement rejected")
                detail["decisions"].append(
                    {
                        "step": e["round"],
                        "kind": "slow" if "positions" in e else "step",
                        "candidate": cid,
                        "decision": e["decision"],
                        "gap": e.get("gap"),
                        "validation": by_cid.get(cid) if cid else None,
                        "retained_validation": by_cid[parent],
                        "categories": Counter(
                            x["category"]
                            for x in e.get("pairs", [])
                            if isinstance(x, dict) and "category" in x
                        ),
                    }
                )
            require(parent == r["retained"], "final retention")
        for key, s in frozen["texts"].items():
            counts = Counter()
            for i, r in test["rows"][digest(s)].items():
                counts[p["cases"][i]["family_id"]] += r["ok"]
            report.setdefault("families", {})[key] = counts
    totals = account(receipts)
    totals["retries"] = retries
    totals["requests"] += retries + len(reserved)
    totals["unconfirmed"] = len(reserved)
    totals["reserved_micro"] = sum(a["reserved_micro_cny"] for a in reserved)
    totals["micro"] += totals["reserved_micro"]
    require(
        totals["requests"] <= protocol["max_requests"] and totals["micro"] <= protocol["max_micro"],
        "total caps",
    )
    return {"protocol": digest(protocol), "totals": totals, "tasks": reports}


def verify_interrupted(r, p):
    """Account for the drained window without presenting any of it to the grader."""
    info = r["interrupted"]
    start, failed, end = info["start"], info["failed"], info["end"]
    last = events(r)[-1]
    require(
        last["decision"] == "execution_error"
        and r["stop"] == "incomplete_rollout"
        and last["candidate_id"] != r["retained"],
        "incomplete proposal retained",
    )
    require(
        start <= failed <= end and end - start < 20 and len(r["unconfirmed"]) == 1, "invalid window"
    )
    text = r["versions"][str(last["candidate_id"])]
    rows = iter(r["receipts"][start - 1 :])
    for n in range(start, end + 1):
        idx = f"D{n - start + 1:02}"
        body = post(text, p["cases"][idx]["question"])
        body["temperature"] = 0.0
        if n == failed:
            item = r["unconfirmed"][0]
            req = httpx.Request("POST", ENDPOINT, json=body)
            require(item["reserved_micro_cny"] == reservation(req.content, body), "reserve drift")
        else:
            item = next(rows)
            require(
                item["n"] == n and item["case"] == idx and item["system_sha"] == digest(text),
                "partial case drift",
            )
        require(
            item["role"] == "target" and item["request_sha256"] == digest(body),
            "partial request drift",
        )
    require(next(rows, None) is None, "unexpected follow-up after failure")


class Replay(Study):
    # Preserve the original stopping points for exact historical comparisons.
    archive_adapter = True
    replay_original = True
    interrupted = None

    async def target_batch(self, jobs, payload, execute, width):
        if self.interrupted and len(self.rows) + 1 == self.interrupted["start"]:
            require(
                digest(payload(jobs[0])) == self.source[len(self.rows)]["request_sha256"],
                "partial boundary drift",
            )
            raise IncompleteBatch("开发批次中一条回复不完整或用量无效，整批未评分")
        return await super().target_batch(jobs, payload, execute, width)

    async def send(self, arm, role, allowed, request, send):
        if len(self.rows) == len(self.source) and getattr(self, "unconfirmed", None):
            raise ResourceBudgetExhausted("CNY")
        item = self.source[len(self.rows)]
        require(
            item["request_sha256"] == digest(json.loads(request.content)), "recorded request drift"
        )

        async def offline(req):
            return httpx.Response(
                200,
                request=req,
                json={
                    "model": item["model"],
                    "usage": {
                        "prompt_tokens": item["input"],
                        "completion_tokens": item["output"],
                        "prompt_cache_hit_tokens": item["cached"],
                    },
                    "choices": [{"finish_reason": "stop", "message": {"content": item["content"]}}],
                },
            )

        return await super().send(arm, role, allowed, request, offline)


class BoundaryReplay(Replay):
    """Run today's adapter on the observed prefix. Never invent the next answer."""

    replay_original = False
    boundary = None

    async def send(self, arm, role, allowed, request, send):
        if len(self.rows) == len(self.source):
            # Stop the offline probe when the trainer asks for new evidence.
            data = json.loads(request.content)
            self.scope(data, role, allowed)
            require(digest(data) != self.source[-1]["request_sha256"], "repeated failed request")
            self.boundary = role
            raise ResourceBudgetExhausted("end_of_receipts")
        return await super().send(arm, role, allowed, request, send)


async def check_p0(record):
    """Check the six format failures and the interrupted slow-update batch."""
    results = {}
    with tempfile.TemporaryDirectory() as tmp:
        for name, group in record["results"].items():
            p = record["plan"]["tasks"][name]
            for tag, old in group["search"].items():
                last = events(old)[-1]
                seed, arm = tag.split("-")
                m = BoundaryReplay(
                    Path(tmp) / name / tag, p, arm, int(seed), "replay", asyncio.Semaphore(1)
                )
                m.source = old["receipts"]
                got = await train(m, "offline")
                require(len(m.rows) == len(m.source) and not m.retries, "prefix changed")
                require(got["retained"] == old["retained"], "selected version changed")
                require(got["tokens"] == old["tokens"], "usage changed")
                require(got["trace"]["batches"] == old["trace"]["batches"], "changed scores")
                key = f"{name}-{tag}"
                summary = {"confirmed": len(m.rows), "retained": got["retained"]}
                if last["decision"] == "invalid_response":
                    require(
                        m.boundary and got["stop"] == "budget_exhausted:end_of_receipts",
                        "no continuation",
                    )
                    step = got["trace"]["attempts"][last["round"] - 1]
                    call = step["calls"][-1]
                    issue = call["response_issue"]
                    require(
                        issue["sha256"]
                        == hashlib.sha256(m.source[-1]["content"].encode()).hexdigest(),
                        "wrong reply",
                    )
                    summary.update(stage=call["stage"], issue=issue, next_request=m.boundary)
                    if call["stage"] == "ranking":
                        rank = step["ranking"]
                        require(rank["mode"] == "fallback", "expected official ranking fallback")
                        summary["indices"] = rank["selected_indices"]
                elif last["decision"] == "budget_exhausted":
                    require(
                        got["stop"] == "budget_exhausted:CNY" and not m.boundary, "missed preflight"
                    )
                    require(
                        got["trace"] == old["trace"] and got["versions"] == old["versions"],
                        "budget changed gate",
                    )
                    extra = old["unconfirmed"]
                    require(
                        m.used + sum(a["reserved_micro_cny"] for a in extra)
                        == old["peak_uncached_micro_cny"],
                        "unconfirmed cost",
                    )
                    summary.update(avoided=len(extra), used_micro=m.used, **got["blocked_batch"])
                else:
                    require(not m.boundary and got["stop"] == old["stop"], "stop changed")
                    require(
                        got["trace"] == old["trace"] and got["versions"] == old["versions"],
                        "unrelated run changed",
                    )
                    summary["unchanged"] = True
                results[key] = summary
    return results


async def replay(record, *, original=True):
    """Exercise the real isolated SkillOpt trainer with recorded HTTP responses."""
    with tempfile.TemporaryDirectory() as tmp:
        for n, g in record["results"].items():
            p = record["plan"]["tasks"][n]
            for tag, baseline in g["search"].items():
                seed, arm = tag.split("-")
                m = Replay(Path(tmp) / n / tag, p, arm, int(seed), "replay", asyncio.Semaphore(1))
                m.archive_adapter = "adapter_protocol" not in baseline["trace"]
                m.replay_original = original and m.archive_adapter
                m.cap = record["plan"]["max_micro_per_training"]
                m.source = baseline["receipts"]
                m.interrupted = baseline.get("interrupted")
                m.retries = baseline["retries"]
                m.used = sum(i["reserve"] for i in m.retries)
                m.unconfirmed = baseline.get("unconfirmed", [])
                got = await train(m, "offline")
                if m.interrupted:
                    verify_interrupted(baseline, p)
                    tail = m.source[len(m.rows) :]
                    got["peak_uncached_micro_cny"] += sum(x["cost"] for x in tail)
                    got["tokens"] += sum(x["input"] + x["output"] for x in tail)
                got["peak_uncached_micro_cny"] += sum(
                    r["reserved_micro_cny"] for r in m.unconfirmed
                )
                for k in (
                    "trace",
                    "versions",
                    "retained",
                    "stop",
                    "tokens",
                    "peak_uncached_micro_cny",
                ):
                    require(digest(got[k]) == digest(baseline[k]), f"{tag}: {k} changed")
            m = Replay(
                Path(tmp) / n / "test",
                p,
                "test",
                None,
                "replay",
                asyncio.Semaphore(1),
                frozen=g["frozen"]["texts"],
            )
            m.replay_original = original
            m.cap = record["plan"]["max_micro_per_test_task"]
            m.limits["max_target_calls"] = 20 * len(g["frozen"]["texts"])
            m.source = g["test"]["receipts"]
            test = await acceptance(m, "offline")
            require(test["rows"] == g["test"]["rows"], "acceptance changed")


def export(record, report, archive=ARCHIVE):
    data = json.dumps(record, ensure_ascii=False, separators=(",", ":"))
    require(not UNSAFE.search(data), "unsafe archive")
    archive.mkdir(exist_ok=False, parents=True)
    (archive / "receipts.json.gz").write_bytes(gzip.compress(data.encode(), mtime=0))
    (archive / "summary.json").write_text(json.dumps(report, ensure_ascii=False, indent=2) + "\n")
    for name, group in record["results"].items():
        stream = io.StringIO()
        w = csv.writer(stream, delimiter="\t", lineterminator="\n")
        texts = group["frozen"]["texts"]
        w.writerow(["题号", "题族", "题面", "标准答案", *texts])
        for i, c in record["plan"]["tasks"][name]["cases"].items():
            if i.startswith("T"):
                w.writerow(
                    [
                        i,
                        c["family_id"],
                        c["question"],
                        c["expected_answer"],
                        *[group["test"]["rows"][digest(t)][i]["actual"] for t in texts.values()],
                    ]
                )
        (archive / f"{name}.tsv").write_text(stream.getvalue())
        (archive / f"{name}-versions.json").write_text(
            json.dumps(texts, ensure_ascii=False, indent=2) + "\n"
        )


def main():
    parser = argparse.ArgumentParser()
    parser.add_argument("--export", action="store_true")
    parser.add_argument("--replay", action="store_true")
    parser.add_argument("--check-p0", action="store_true")
    args = parser.parse_args()
    record = (
        collect(OUT)
        if args.export
        else json.loads(gzip.decompress((ARCHIVE / "receipts.json.gz").read_bytes()))
    )
    report = review(record)
    if args.export:
        export(record, report)
    else:
        require(digest(report) == digest(load(ARCHIVE / "summary.json")), "summary changed")
    if args.replay:
        asyncio.run(replay(record))
    if args.check_p0:
        print(json.dumps(asyncio.run(check_p0(record)), ensure_ascii=False, indent=2))
    print(report["totals"])


if __name__ == "__main__":
    main()
