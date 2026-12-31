"""Re-run the local Harbor integration with simulated Chat Completions only.

Use an isolated venv with skillevaluator[tier3]==1.5.0, the adjacent
nvidia_local_gateway module installed there, and OpenCode 1.19.5 on PATH.
This smoke test deliberately has no credential lookup or paid mode.
"""

import json
import secrets
import shutil
import subprocess
import sys
from http.server import BaseHTTPRequestHandler, HTTPServer
from pathlib import Path
from tempfile import TemporaryDirectory
from threading import Thread

SKILL = Path(__file__).resolve().parents[1] / "examples/benchmark/receipt-check"


def simulate(body):
    messages = body["messages"]
    used = {call["function"]["name"] for m in messages for call in m.get("tool_calls", [])}
    available = {tool["function"]["name"] for tool in body.get("tools", [])}
    steps = []
    if "<name>receipt-check</name>" in str(messages) + str(body.get("tools", [])):
        steps.append(("skill", {"name": "receipt-check"}))
    steps.extend(
        [
            ("read", {"filePath": "input/one/rows.json"}),
            ("write", {"filePath": "result.json", "content": '{"total_cents":200}'}),
        ]
    )
    for index, (name, args) in enumerate(steps):
        if name in available and name not in used:
            function = {"name": name, "arguments": json.dumps(args)}
            return {
                "tool_calls": [
                    {
                        "index": 0,
                        "id": f"call_{len(messages)}_{index}",
                        "type": "function",
                        "function": function,
                    }
                ]
            }
    return {"content": "Completed."}


class MockGateway(BaseHTTPRequestHandler):
    def log_message(self, *args):
        pass

    def do_POST(self):
        if (
            self.path != "/v1/chat/completions"
            or self.headers.get("Authorization") != "Bearer " + self.server.token
        ):
            self.send_error(403)
            return
        body = json.loads(self.rfile.read(int(self.headers["Content-Length"])))
        if not body.get("stream") or body["model"] != "deepseek-flash":
            # Do not produce a prose diagnosis or run a second judge.
            self.send_error(403)
            return
        delta = simulate(body)
        finish = "tool_calls" if "tool_calls" in delta else "stop"
        wire = []
        chunk_id = "chatcmpl-" + secrets.token_hex(8)
        for data, reason in [({"role": "assistant", **delta}, None), ({}, finish)]:
            chunk = {
                "id": chunk_id,
                "model": body["model"],
                "object": "chat.completion.chunk",
                "created": 1,
                "choices": [{"index": 0, "delta": data, "finish_reason": reason}],
            }
            if reason:
                chunk["usage"] = {"prompt_tokens": 20, "completion_tokens": 3, "total_tokens": 23}
            wire.append("data: " + json.dumps(chunk) + "\n\n")
        raw = ("".join(wire) + "data: [DONE]\n\n").encode()
        self.send_response(200)
        self.send_header("Content-Type", "text/event-stream")
        self.send_header("Content-Length", str(len(raw)))
        self.end_headers()
        self.wfile.write(raw)


def local_env(root, server):
    binary = shutil.which("opencode")
    if not binary or sys.platform != "darwin":
        raise RuntimeError("This probe requires OpenCode 1.19.5 on macOS.")
    # Stage only the two runtime binaries. OpenCode otherwise tries to
    # download ripgrep during skill discovery, even on a simulated task.
    rg = shutil.which("rg")
    if not rg:
        raise RuntimeError("Install ripgrep before running this local probe.")
    binaries = root / "node_modules/opencode-darwin-arm64/bin"
    binaries.mkdir(parents=True)
    shutil.copy2(Path(rg).resolve(), binaries / "rg")
    (root / "home").mkdir()
    shutil.copy2(Path(binary).resolve(), binaries / "opencode")
    env = {
        "PATH": f"{binaries}:{Path(sys.executable).parent}:/usr/bin:/bin:/usr/sbin:/sbin:/opt/homebrew/bin",
        "HOME": str(root / "home"),
        "TMPDIR": str(root),
        "LANG": "en_US.UTF-8",
        "LITELLM_LOCAL_MODEL_COST_MAP": "True",
        "SKILLEVALUATOR_LOCAL_SANDBOX": "require",
        "SKILLEVALUATOR_LOCAL_STRICT_READS": "1",
        "SKILL_EVAL_LLM_PROVIDER": "openai-compatible",
        "SKILL_EVAL_LLM_MODEL": "deepseek-flash",
        "SKILL_EVAL_LLM_API_KEY": server.token,
        "SKILL_EVAL_LLM_BASE_URL": f"http://127.0.0.1:{server.server_port}/v1",
        "OPENCODE_DISABLE_AUTOUPDATE": "1",
        "OPENCODE_DISABLE_MODELS_FETCH": "1",
        "DO_NOT_TRACK": "1",
        "SKILLEVALUATOR_RUNTIME_DIR": str(root / "runtime"),
    }
    return env


def run(root, server):
    env = local_env(root, server)
    shutil.copytree(SKILL, root / SKILL.name, ignore=shutil.ignore_patterns("__pycache__"))
    for args in (
        "validate receipt-check --harbor-contract --strict",
        (
            "evaluate receipt-check --agents opencode --env-mode local --agent-model opencode=openai/deepseek-flash "
            "--n-attempts 1 --n-concurrent 1 --no-agent-runtime-preflight --max-attempts-total 2 "
            "--results-dir output --harbor-keep-jobs --progress off"
        ),
    ):
        subprocess.run(
            [sys.executable, "-m", "nvidia_local_gateway", "tier3", *args.split()],
            env=env,
            cwd=root,
            check=True,
            timeout=240,
        )
    for arm in ("with", "without"):
        trials = {
            p.resolve()
            for p in root.glob(f"output/receipt-check/*/opencode/{arm}-skill/trials/*/reward.json")
        }
        if len(trials) != 1 or json.loads(trials.pop().read_text()).get("overall") != 1:
            raise RuntimeError(f"{arm}-skill verifier failed")
        logs = {
            p.resolve()
            for p in root.glob(
                f"output/receipt-check/*/_harbor-jobs/receipt-check-opencode-{arm}/*/agent/opencode.txt"
            )
        }
        (log,) = logs
        events = [json.loads(line) for line in log.read_text().splitlines() if line.startswith("{")]
        tools = [e["part"] for e in events if e["type"] == "tool_use"]
        expected = ["skill", "read", "write"] if arm == "with" else ["read", "write"]
        if [t["tool"] for t in tools] != expected or any(
            t["state"]["status"] != "completed" for t in tools
        ):
            actual = [
                (t["tool"], t["state"]["status"], t["state"].get("error", "")[:145]) for t in tools
            ]
            raise RuntimeError(f"{arm}-skill action mismatch {actual}")
        print("Simulated:", arm, expected, "reward=1")


if __name__ == "__main__":
    with (
        TemporaryDirectory(dir="/private/tmp") as folder,
        HTTPServer(("127.0.0.1", 0), MockGateway) as server,
    ):
        server.token = secrets.token_hex(24)
        Thread(target=server.serve_forever, daemon=True).start()
        try:
            run(Path(folder), server)
        finally:
            server.shutdown()
