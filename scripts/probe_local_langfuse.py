"""Replay a verified scripted probe in an empty, disposable local Langfuse project."""

import argparse
import base64
import hashlib
import json
import os
import secrets
import time
from pathlib import Path

import httpx

from scripts.probe_skill_up import (
    ARMS,
    CASES,
    DATA,
    judge,
    prompt,
    read,
    scripted_reply,
    verify_comparison,
)

NAME = "check-evidence"


def register(request, files):
    """Only create sample skills in an empty project. Never touch production labels."""
    if request("skills")["meta"]["totalItems"]:
        raise ValueError("Use a disposable project with an empty Skill list")
    for v, text in files.items():
        result = request("skills", {"files": [{"path": "SKILL.md", "content": text}]})
        if result["name"] != NAME or result["version"] != v:
            raise ValueError("Unexpected Skill identity")
    for v in (1, 2, 1):
        request(f"skills/{NAME}/versions/{v}", {"labels": ["fixture-release"]}, "PATCH")
        result = request(f"skills/{NAME}?label=fixture-release&includeContent=true")
        (file,) = result["files"]
        if (
            result["version"] != v
            or file["path"] != "SKILL.md"
            or file["content"] != files[v]
            or base64.b64decode(file["sha256Hash"], validate=True)
            != hashlib.sha256(files[v].encode()).digest()
        ):
            raise ValueError("Skill label, content or digest mismatch")


def replay_payload(run, files):
    summary = read(run / "verified.json")
    if summary["source"] != "local_scripted_model":
        raise ValueError("Expected the scripted minutes probe")
    verify_comparison(read(run / "compare.json"))
    spans, scores = [], []
    for arm, tag in ARMS.items():
        version = int(tag[1:]) if tag else None
        rows = read(run / arm / "report/iteration-1/result.json")["case_results"]
        if sorted(row["case_id"] for row in rows) != list(CASES):
            raise ValueError("Missing or duplicated case")
        for cid in CASES:
            row = next(row for row in rows if row["case_id"] == cid)
            passed = judge(cid, row["response"])["passed"]
            if (
                row["prompt"] != prompt(cid)
                or row["response"] != scripted_reply(cid, arm)
                or row["status"] != ("PASS" if passed else "FAIL")
                or row["status"] != summary["statuses"][arm][cid]
            ):
                raise ValueError("Refusing to replay altered data")
            record = read(run / arm / "evidence" / f"{cid}.json")
            text = files.get(version)
            sha = hashlib.sha256(text.encode()).hexdigest() if text else None
            if (
                not record["verified"]
                or record["arm"] != arm
                or record["skill_sha256"] != sha
                or record["requests"][-1]["tool_returned_body"] != bool(version)
            ):
                raise ValueError("Skill-up evidence differs from registered Skill")
            tid, sid = secrets.token_hex(16), secrets.token_hex(8)
            key = f"{arm}-{cid}"
            # Reconstruct only public fixture data. Timestamps represent replay, not model latency.
            now = str(time.time_ns())
            calls = [("generation", "scripted-" + key, row["prompt"], row["response"])]
            if version:
                calls.append(("tool", "skill", json.dumps({"name": NAME}), text))
            for kind, name, inp, out in calls:
                attrs = {
                    "type": kind,
                    "input": inp,
                    "output": out,
                    "metadata.fixture": key,
                    "metadata.source": "loopforge-scripted-replay",
                }
                if version:
                    attrs["skills_available"] = json.dumps([{"name": NAME, "version": version}])
                spans.append(
                    {
                        "traceId": tid,
                        "spanId": sid if kind == "generation" else secrets.token_hex(8),
                        **({"parentSpanId": sid} if kind == "tool" else {}),
                        "name": name,
                        "kind": 1,
                        "startTimeUnixNano": now,
                        "endTimeUnixNano": now,
                        "status": {"code": 1},
                        "attributes": [
                            {"key": "langfuse.observation." + k, "value": {"stringValue": v}}
                            for k, v in attrs.items()
                        ],
                    }
                )
            scores.append(
                {
                    "name": "scripted-minutes",
                    "traceId": tid,
                    "observationId": sid,
                    "dataType": "BOOLEAN",
                    "value": int(passed),
                    "comment": key,
                }
            )
    return spans, scores


def verify_replay(spans, scores, observations, returned):
    by_id = {row["id"]: row for row in observations}
    by_subject = {s["subject"]["id"]: s for s in returned if s["subject"]["kind"] == "observation"}
    for span in spans:
        obs = by_id.get(span["spanId"])
        if not obs:
            return False
        attrs = {a["key"]: a["value"]["stringValue"] for a in span["attributes"]}
        if (
            obs["traceId"] != span["traceId"]
            or obs["name"] != span["name"]
            or obs["type"].lower() != attrs["langfuse.observation.type"]
            or obs["parentObservationId"] != span.get("parentSpanId")
            or obs["input"] != attrs["langfuse.observation.input"]
            or obs["output"] != attrs["langfuse.observation.output"]
        ):
            raise ValueError("Unexpected trace content")
    for expected in scores:
        score = by_subject.get(expected["observationId"])
        if not score:
            return False
        if (
            score["subject"]["traceId"] != expected["traceId"]
            or score["value"] != expected["value"]
            or score["comment"] != expected["comment"]
            or score["name"] != expected["name"]
        ):
            raise ValueError("Unexpected score")
    return True


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--port", type=int, required=True)
    parser.add_argument("--run", type=Path, required=True)
    args = parser.parse_args()
    headers = {
        "Authorization": "Bearer " + os.environ["LF_PROBE_SECRET_KEY"],
        "langfuse-project-id": os.environ["LF_PROBE_PROJECT_ID"],
        "x-langfuse-ingestion-version": "4",
    }
    with httpx.Client(
        base_url=f"http://127.0.0.1:{args.port}/api/public/",
        headers=headers,
        trust_env=False,
        timeout=30,
    ) as client:

        def request(path, data=None, method=None):
            r = client.request(method or ("POST" if data is not None else "GET"), path, json=data)
            r.raise_for_status()
            return r.json() if r.content else None

        files = {v: (DATA / f"skills/v{v}/SKILL.md").read_text() for v in (1, 2)}
        spans, scores = replay_payload(args.run, files)
        register(request, files)
        batch = {"scope": {"name": "loopforge.scripted"}, "spans": spans}
        request("otel/v1/traces", {"resourceSpans": [{"resource": {}, "scopeSpans": [batch]}]})
        request("scores", scores)
        for _ in range(30):
            observations = request("v2/observations?fields=core,basic,io&limit=100")["data"]
            returned = request("v3/scores?fields=details,subject&limit=100")["data"]
            if verify_replay(spans, scores, observations, returned):
                print(f"Verified v1 → v2 → v1, {len(spans)} observations, {len(scores)} scores")
                return
            time.sleep(2)
        raise RuntimeError("Timed out waiting for Langfuse readback")


if __name__ == "__main__":
    main()
