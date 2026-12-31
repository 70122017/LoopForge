"""Probe SDK skill delivery with scripted local completions; never run a real model."""

import argparse
import hashlib
import json
import os
import tempfile
import threading
from http.server import BaseHTTPRequestHandler, HTTPServer
from importlib.metadata import version
from pathlib import Path


def trial(arm, root):
    text = (root / "skills" / ("v2" if arm == "E" else "v1") / "SKILL.md").read_text()
    body = text.split("---", 2)[2].strip()
    prompt = (root / "p0.md").read_text()
    task = json.loads((root / "minutes_study" / "dev.json").read_text())
    if arm == "F":
        prompt += "\n" + body
    prompt += "\n" + task["rules"] + "\n" + task["cases"]["dev02"]
    return run_scripted(arm, text, prompt, "local_probe_finished")


def run_scripted(arm, text, prompt, reply, *, installed_workspace=None):
    """Only serve a scripted reply on loopback. Never install over an external runner's files."""
    return run_harness(arm, text, prompt, reply, installed_workspace=installed_workspace)


def run_harness(arm, text, prompt, reply=None, *, installed_workspace=None, after_load=None):
    """Force a local skill call. Optional callback sees only verified task and Skill text."""
    from deepseek_harness import DeepSeekHarness

    skillname = "check-evidence"
    body = text.split("---", 2)[2].strip()
    observed = []
    answers = []

    class Handler(BaseHTTPRequestHandler):
        def log_message(self, *args):
            pass

        def do_POST(self):
            payload = json.loads(self.rfile.read(int(self.headers["Content-Length"])))
            msgs = payload["messages"]

            def contents(x):
                if isinstance(x, str):
                    yield x
                if isinstance(x, list):
                    for e in x:
                        yield from contents(e)
                if isinstance(x, dict):
                    for v in x.values():
                        yield from contents(v)

            spec = next((t for t in payload["tools"] if t.get("name") == "skill"), None)
            texts = list(contents(msgs))
            hit = any(body in t for t in texts)
            observed.append(
                {
                    "listed": any(" `" + skillname + "`:" in t for t in texts),
                    "tool_offered": bool(spec),
                    "body_visible": hit,
                    "tool_returned_body": any(
                        body in t
                        for m in msgs
                        for b in m["content"]
                        if isinstance(b, dict) and b.get("type") == "tool_result"
                        for t in contents(b)
                    ),
                }
            )
            call = len(observed) == 1 and arm in ("D", "E") and spec
            if not call and after_load is not None:
                if (
                    len(observed) != 2
                    or not observed[0]["listed"]
                    or not observed[1]["tool_returned_body"]
                    or not any(prompt in s for s in texts)
                ):
                    self.send_error(400)
                    return
                answers.append(after_load(prompt, body))
            self.send_response(200)
            self.send_header("Content-Type", "text/event-stream")
            self.send_header("Connection", "close")
            self.end_headers()

            def event(kind, **fields):
                data = json.dumps({"type": kind, **fields})
                self.wfile.write(f"event: {kind}\ndata: {data}\n\n".encode())

            event(
                "message_start",
                message={
                    "id": f"msg_{len(observed)}",
                    "type": "message",
                    "role": "assistant",
                    "content": [],
                    "model": "deepseek-flash",
                    "stop_reason": None,
                    "stop_sequence": None,
                    "usage": {"input_tokens": 30, "output_tokens": 0},
                },
            )
            if call:
                name = next(iter(spec["input_schema"]["properties"]))
                event(
                    "content_block_start",
                    index=0,
                    content_block={
                        "type": "tool_use",
                        "id": "call_1",
                        "name": "skill",
                        "input": {},
                    },
                )
                event(
                    "content_block_delta",
                    index=0,
                    delta={
                        "type": "input_json_delta",
                        "partial_json": json.dumps({name: skillname}),
                    },
                )
            else:
                event("content_block_start", index=0, content_block={"type": "text", "text": ""})
                event(
                    "content_block_delta",
                    index=0,
                    delta={"type": "text_delta", "text": answers[-1] if answers else reply},
                )
            event("content_block_stop", index=0)
            event(
                "message_delta",
                delta={"stop_reason": "tool_use" if call else "end_turn", "stop_sequence": None},
                usage={"output_tokens": 8},
            )
            event("message_stop")

    with tempfile.TemporaryDirectory() as temp, HTTPServer(("127.0.0.1", 0), Handler) as server:
        work = installed_workspace or Path(temp) / "workspace"
        home = Path(temp) / "home"
        home.mkdir()
        work.mkdir(exist_ok=True)
        (work / ".git").mkdir(exist_ok=True)
        if installed_workspace is None and arm in ("D", "E", "D-skip"):
            path = work / ".dsh" / "skills" / skillname
            path.mkdir(parents=True)
            (path / "SKILL.md").write_text(text)
        thread = threading.Thread(target=server.serve_forever, daemon=True)
        thread.start()
        try:
            with DeepSeekHarness(
                profile="sdk",
                cwd=str(work),
                dsh_home=str(home),
                provider="deepseek-official",
                model="deepseek-flash",
                api_key="local-scripted-placeholder",
                base_url="http://127.0.0.1:" + str(server.server_port),
                env={
                    "DSH_PERMISSION_MODE": "read-only",
                    "DSH_TELEMETRY_MODE": "DISABLED",
                    "HOME": str(home),
                },
                initialize_timeout_seconds=12,
                request_timeout_seconds=75 if after_load else 12,
            ) as harness:
                result = harness.run(prompt, session_id="probe-" + arm.lower())
            return {
                "arm": arm,
                "sdk": version("deepseek-harness-sdk"),
                "source": "forced_load_callback" if after_load else "local_scripted_model",
                "skill_sha256": hashlib.sha256(text.encode()).hexdigest() if arm != "C" else None,
                "finished": result.final_response == (answers[-1] if answers else reply),
                **({"response": result.final_response} if after_load else {}),
                "requests": observed,
            }
        finally:
            server.shutdown()
            thread.join()


def check(row):
    arm = row["arm"]
    events = row["requests"]
    if not row["finished"] or not events or not events[0]["tool_offered"]:
        return False
    if events[0]["listed"] != (arm in {"D", "E", "D-skip"}):
        return False
    if events[0]["body_visible"] != (arm == "F"):
        return False
    if arm in ("D", "E"):
        return len(events) == 2 and events[1]["tool_returned_body"]
    return len(events) == 1 and not events[0]["tool_returned_body"]


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument(
        "--materials",
        type=Path,
        default=Path(__file__).resolve().parents[1] / "examples" / "benchmark",
    )
    parser.add_argument("--out", type=Path, required=True)
    args = parser.parse_args()
    if version("deepseek-harness-sdk") != "0.3.0rc2":
        parser.error("This protocol fixture targets deepseek-harness-sdk==0.3.0rc2")
    # SDK subprocesses inherit the environment. Never forward credentials or proxies.
    keep = {k: os.environ[k] for k in ("TMPDIR", "SYSTEMROOT") if k in os.environ}
    os.environ.clear()
    os.environ.update(keep, PATH=os.defpath)
    with args.out.open("x", encoding="utf-8") as stream:
        for arm in ["C", "D", "E", "F", "D-skip"]:
            row = trial(arm, args.materials)
            row["verified"] = check(row)
            print(json.dumps(row), file=stream, flush=True)
            print(arm, row["verified"], flush=True)
            if not row["verified"]:
                return 1
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
