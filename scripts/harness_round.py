"""New fixed cases for the second harness comparison. No training or historical answers."""

from pathlib import Path

from scripts import harness_evaluation as h

s = h.suite
OUT = h.BASE / "harness-matrix-02"
INPUT = s.DATA / "matrix-02.json"
CASES = {n: {**s.CASES[n], "cases": rows} for n, rows in h.load(INPUT).items()}
LABELS = [n + "-B" for n in CASES]


def mock(data):
    return {
        "choices": [{"message": s.simulate(data, CASES)}],
        "usage": {"prompt_tokens": 20, "completion_tokens": 3, "total_tokens": 23},
    }


def preflight(root: Path):
    s.execute(root, mock, labels=LABELS, cases=CASES)
    data = h.report.collect(root, False, arms="AB", cases=CASES)
    replies = h.delivery.capture(root, data)
    if (
        len(data["records"]) != 64
        or len(replies) != 64
        or data["failures"]
        or any(r["error"] or r["reward"]["overall"] != 1 for r in data["records"])
        or any(not x["file_sha256"] for x in replies.values())
    ):
        raise ValueError("sandbox fixture failed")
    print(data["official"], flush=True)
    h.save(root / "agent.json", data)
    h.save(root / "replies.json", replies)


def source(datasets):
    from dataclasses import replace

    from packages.evaluation.comparison import Case

    old = h.report.suite_plan(("A", "B"))
    if set(datasets) != set(LABELS) or any(not d.startswith("sha256:") for d in datasets.values()):
        raise ValueError("bad datasets")
    manifest = old.context["manifest"].copy()
    for path in (INPUT, s.DATA / "reply.py", s.DATA / "snapshot.py"):
        manifest[str(path.relative_to(s.ROOT))] = s.sha(path.read_bytes())
    cases = []
    for name, spec in CASES.items():
        for uid, pos, prompt, text, gold in spec["cases"]:
            cases.append(
                Case(
                    name,
                    "execution",
                    uid,
                    uid,
                    h.fingerprint([prompt, text, spec["policy"] if pos else None]),
                    h.fingerprint(gold),
                    old.cases[0].grader,
                    pos,
                )
            )
    if (
        len(cases) != 16
        or len({c.case for c in cases}) != 16
        or {c.input_sha for c in cases} & {c.input_sha for c in old.cases}
        or any(sum(c.positive for c in cases if c.business == name) != 4 for name in CASES)
    ):
        raise ValueError("unexpected case allocation")
    return replace(
        old,
        cases=tuple(cases),
        context={
            **old.context,
            "manifest": manifest,
            "datasets": datasets,
            "price_micro": h.asdict(h.gateway.PRICE),
            "endpoint": h.gateway.ENDPOINT,
            "cohort": "matrix-02",
        },
    )


def protocol(datasets, mode):
    return h.prepare(mode, cases=CASES, source=source(datasets))


def freeze(root):
    import tempfile

    data = h.load(root / "agent.json")
    replies = h.load(root / "replies.json")
    datasets = {k: v["dataset_digest"] for k, v in data["official"].items()}
    ref, plan, tasks, gold = protocol(datasets, "simulation")
    data.update(manifest=plan.context["manifest"], framework=plan.context["framework"])
    files, tools = h.file_results(ref, plan, data, replies, cases=CASES)
    fixtures = {}
    with tempfile.TemporaryDirectory() as tmp:
        for name in CASES:
            base = Path(tmp) / name
            target = base / s.build(base, name, "B", snapshot=True, cases=CASES)
            staged = root / (name + "-B") / target.name
            for fp in target.rglob("*"):
                if (
                    fp.is_file()
                    and fp.read_bytes() != (staged / fp.relative_to(target)).read_bytes()
                ):
                    raise ValueError("different staged dataset")
            for uid, *_ in CASES[name]["cases"]:
                task = tasks[name, uid]
                if (
                    task.input_json.encode()
                    != (target / "evals/files" / uid / "request.json").read_bytes()
                    or task.skill != (target / "SKILL.md").read_text()
                ):
                    raise ValueError("different inputs")
                fixtures[
                    task.payload("A", s.MODEL, h.gateway.MAX_OUT)["messages"][-1]["content"]
                ] = gold[name, uid]
        ledger = h.gateway.Ledger(Path(tmp) / "ledger")

        def reply(payload):
            return {
                "choices": [
                    {
                        "message": {
                            "content": h.json.dumps(
                                fixtures[payload["messages"][-1]["content"]], ensure_ascii=False
                            )
                        }
                    }
                ],
                "usage": {"prompt_tokens": 20, "completion_tokens": 3},
            }

        rows = h.direct(plan, tasks, ledger, reply)
        text = h.read_direct(plan, tasks, gold, rows, h.report.ledger(ledger.path)[0])
    checked, metrics = h.combine(plan, text, files, tools)
    if (
        checked.issues
        or metrics["passed"] != 128
        or metrics["candidates"]["D"]["routing"]["accuracy"] != 1
    ):
        raise ValueError(f"failed fixture: {checked.issues[:2]}")
    live = protocol(datasets, "live")[1]
    OUT.mkdir(exist_ok=False)
    h.save(
        OUT / "preflight.json",
        {
            "datasets": datasets,
            "valid": metrics["valid"],
            "mode": "simulation",
            "action_count": metrics["usage"]["calls"],
            "plan_sha": h.fingerprint(h.asdict(live)),
        },
    )
    h.save(OUT / "plan.json", h.asdict(live))
    print(h.fingerprint(h.asdict(live)))


def frozen():
    pre = h.load(OUT / "preflight.json")
    ref, plan, tasks, _ = protocol(pre["datasets"], "live")
    digest = h.fingerprint(h.asdict(plan))
    if not (
        pre["mode"] == "simulation"
        and pre["valid"] == 128
        and digest == pre["plan_sha"] == h.fingerprint(h.load(OUT / "plan.json"))
    ):
        raise ValueError("scope drift")
    return ref, plan, tasks, digest


def live(approval):
    from threading import Lock

    import httpx
    from dotenv import dotenv_values

    ref, plan, tasks, digest = frozen()
    work = Path("/private/tmp/lf-skill-matrix-02-live")
    if approval != digest or work.exists() or (OUT / "started.json").exists():
        raise ValueError("mismatched plan or previously started")
    key = dotenv_values(s.ROOT / ".env", interpolate=False).get("LOOPFORGE_GEPA_MODEL_API_KEY")
    if not key:
        raise ValueError("missing credential")
    h.save(
        OUT / "started.json",
        {"plan_sha": digest, "requests": h.LIMITS.requests, "micro_cny": h.LIMITS.micro_cny},
    )
    lock = Lock()
    with (
        httpx.Client(trust_env=False, timeout=65, follow_redirects=False) as client,
        (OUT / "provider.jsonl").open("x") as records,
    ):

        def answer(payload):
            raw = h.json.dumps(payload, ensure_ascii=False)
            if (
                payload["model"] != s.MODEL
                or key in raw
                or h.gateway.PATHS.search(raw)
                or str(s.ROOT) in raw
                or str(work) in raw
                or "expected_output" in raw
            ):
                raise ValueError("local data")
            try:
                response = client.post(
                    s.ENDPOINT, json=payload, headers={"Authorization": "Bearer " + key}
                )
                response.raise_for_status()
                result = response.json()
                usage = result["usage"]
                record = {
                    "channel": "agent" if "tools" in payload else "direct",
                    "id_sha": h.fingerprint(result.get("id")),
                    "payload_sha": h.fingerprint(payload),
                    "model": result.get("model"),
                    "finish": result["choices"][0].get("finish_reason"),
                    "input": usage["prompt_tokens"],
                    "output": usage["completion_tokens"],
                    "cached": usage.get("prompt_cache_hit_tokens"),
                }
                with lock:
                    records.write(h.json.dumps(record) + "\n")
                    records.flush()
                return result
            except httpx.HTTPStatusError as exc:
                raise RuntimeError(f"provider status {exc.response.status_code}") from None
            except httpx.RequestError as exc:
                raise ConnectionError(type(exc).__name__) from None

        h.run_matrix(OUT, plan, tasks, answer, cases=CASES, source=ref, work=work)
    export(OUT)


def export(target):
    ref, _, _, _ = frozen()
    checked, summary = h.evaluate(OUT, cases=CASES, source=ref)
    target.mkdir(parents=True, exist_ok=True)
    h.save(target / "summary.json", summary)
    h.save(target / "trials.json", [h.asdict(r) for r in checked.observations])
    print(summary["valid"], summary["usage"], summary["issues"][:3])
    if checked.issues:
        raise SystemExit("incomplete comparison")


if __name__ == "__main__":
    import argparse

    parser = argparse.ArgumentParser(description=__doc__)
    sub = parser.add_mutually_exclusive_group(required=True)
    sub.add_argument("--freeze", type=Path)
    sub.add_argument("--live-sha")
    sub.add_argument("--replay", type=Path)
    args = parser.parse_args()
    if args.freeze:
        freeze(args.freeze)
    elif args.live_sha:
        live(args.live_sha)
    else:
        export(args.replay)
