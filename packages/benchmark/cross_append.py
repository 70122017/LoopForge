"""Isolated replay of the rejected media patch, then native SkillOpt on a new holdout."""

import argparse
import asyncio
import logging
import tempfile
from pathlib import Path

from packages.benchmark.cross_cases import DATA, media
from packages.benchmark.cross_skill import (
    ARCHIVE,
    OUT,
    ROOT,
    canonical,
    conduct,
    digest,
    load,
    plan,
    require,
    usage,
    write,
)

HISTORY = "6151752d9e41ca7e6b15a7514adac2f1b60002787fdbb3a7a409109f587527be"
DEST = ARCHIVE / "cross-media-official.json"
RUN = OUT / "media-official"


def prepare(final=False):
    old = load(ARCHIVE / "cross-media.json")
    p = plan("media")
    require(
        digest(old) == HISTORY
        and digest(p) == old["plan_hash"]
        and old["site"]["trace"]["attempts"][0]["decision"] == "unsafe_edit",
        "changed history",
    )
    seen = {c["question"] for c in p["cases"].values()}
    used = {c["family_id"] for c in p["cases"].values()}
    if final:
        old = load(DEST)
        require(
            digest(old) == "e29e08e943a0565a3460fbcdf78352b1e7b51b80326d84f4cefa90539ada3461",
            "invalid media prefix",
        )
        seen.update(c["question"] for c in old["plan"]["cases"].values())
        used.update(c["family_id"] for c in old["plan"]["cases"].values())
        p.update(
            prefix_size=old["cutoff"],
            protect_original_only=True,
            shared_and_test=old["plan"]["shared_and_test"],
            total_cap=old["plan"]["total_cap"],
        )
    lines = (
        (DATA / "media" / ("final.tsv" if final else "continuation.tsv")).read_text().splitlines()
    )
    require(len(lines) == 24, "size")
    for j, line in enumerate(lines, 1):
        family, spec = line.split("\t", 1)
        question, ref = media(spec)
        require(question not in seen and family not in used, "used holdout")
        seen.add(question)
        p["cases"][f"T{j:02}"] = {
            "question": question,
            "expected_answer": canonical(ref),
            "family_id": family,
            "partition": "locked_test",
        }
    p.update(
        allow_upstream_append=True,
        prior=digest(old),
        shared_and_test=p["shared_and_test"] - old["costs"]["test"]["micro_cny"],
        total_cap=p["total_cap"]
        - old["costs"]["test"]["micro_cny"]
        - (0 if final else old["costs"]["direct"]["micro_cny"]),
    )
    return p, old


async def execute(path, key, p, old, replay=None):
    r = await conduct(path, p, key, replay, continuation=old)
    prefix = p.get("prefix_size", 28)
    require(r["receipts"][:prefix] == old["receipts"][:prefix], "continuation drift")
    r["new_usage"] = usage(r["receipts"][prefix:])
    require(
        old["total"]["micro_cny"] + r["new_usage"]["micro_cny"] <= old["plan"]["total_cap"],
        "budget",
    )
    return r


def main():
    parser = argparse.ArgumentParser()
    g = parser.add_mutually_exclusive_group()
    g.add_argument("--live")
    g.add_argument("--replay", action="store_true")
    parser.add_argument("--final", action="store_true")
    args = parser.parse_args()
    p, old = prepare(args.final)
    run_path = OUT / "media-final" if args.final else RUN
    dest = ARCHIVE / "cross-media-final.json" if args.final else DEST
    if args.live:
        from dotenv import dotenv_values

        require(
            args.live == digest(p) and not run_path.exists() and not dest.exists(),
            "drift or already started",
        )
        key = (
            dotenv_values(ROOT / ".env", interpolate=False).get("LOOPFORGE_GEPA_MODEL_API_KEY")
            or ""
        ).strip()
        require(
            key.startswith("sk-") and not key.startswith(("sk-proj-", "sk-your-")),
            "missing credentials",
        )
        run_path.mkdir(mode=0o700, exist_ok=False)
        write(run_path / "plan.json", p)
        logging.disable(logging.CRITICAL)
        record = asyncio.run(execute(run_path, key, p, old))
        write(dest, record)
    elif args.replay:
        saved = load(dest)
        with tempfile.TemporaryDirectory() as tmp:
            record = asyncio.run(execute(Path(tmp), "offline", p, old, saved["receipts"]))
        require(digest(saved) == digest(record), "replay mismatch")
    else:
        print("Offline plan", digest(p))
        return
    print("Complete", digest(record), record["totals"], record["new_usage"])


if __name__ == "__main__":
    main()
