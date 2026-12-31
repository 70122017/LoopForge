"""Local adapter for the frozen SkillEvaluator suite. No real credential in the child."""

import json
import re
import secrets
import sys
from http.server import BaseHTTPRequestHandler
from pathlib import Path

if not __package__:
    sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from packages.experiments.runner import Limits
from packages.experiments.transport import CallLedger, Tariff

MODEL = "deepseek-flash"
ENDPOINT = "https://api.deepseek.com/chat/completions"
LIMIT = 480
CAP = 5_000_000
MAX_OUT = 768
PRICE = Tariff(2, 8)
PATHS = re.compile(
    r"/(?:Users|private|tmp|opt|Applications|var|home|Volumes)/|sk-[a-zA-Z0-9]{18,}|\.env\b|grader\.py|HARBOR_REWARD"
)
JOB = re.compile(
    r"(/private/tmp/[^\s<>\"\\]+/_harbor-jobs/([a-z-]+-opencode-(?:with|without)-[ar](?:0[1-4]|1[1-8])-attempt00[12])/[^/]+/local-environment)/(workspace|home)"
)


def targets(job):
    """One policy for the model-visible schemas and the returning tool calls."""
    skill, arm = job.split("-opencode-", 1)
    uid = arm.split("-", 1)[1].rsplit("-attempt", 1)[0]
    allowed = {"read": [f"input/{uid}/request.json", "result.json"], "write": ["result.json"]}
    if arm.startswith("with-"):
        allowed["skill"] = [skill]
    return allowed


def describe_tools(data, job):
    """Only edit the copy sent upstream. Never add a skill OpenCode did not discover."""
    allowed = targets(job)
    system = data["messages"][0]
    listing = re.search(r"<available_skills>(.*?)</available_skills>", system["content"], re.DOTALL)
    if listing:
        keep = [
            block
            for block in re.findall(r"<skill>.*?</skill>", listing[1], re.DOTALL)
            if any(f"<name>{name}</name>" in block for name in allowed.get("skill", []))
        ]
        system["content"] = (
            system["content"][: listing.start(1)]
            + "\n"
            + "\n".join(keep)
            + "\n"
            + system["content"][listing.end(1) :]
        )
        if not keep:
            allowed.pop("skill", None)
            system["content"] = system["content"].replace(
                "Use the skill tool to load a skill when a task matches its description.",
                "No skills are available for this task.",
            )
    data["tools"] = [t for t in data["tools"] if t["function"]["name"] in allowed]
    for tool in data["tools"]:
        fn = tool["function"]
        name = fn["name"]
        param = "name" if name == "skill" else "filePath"
        fields = fn.setdefault("parameters", {"type": "object"}).setdefault("properties", {})
        field = fields.setdefault(param, {"type": "string"})
        field["enum"] = allowed[name]
        if name in ("read", "write"):
            field["description"] = "Workspace-relative file path. Use an exact value from the enum."
            fn["description"] = fn.get("description", "").replace(
                "The filePath parameter should be an absolute path.", field["description"]
            )


def job_pattern(jobs):
    """Bind the offline gateway to the exact enumerated jobs, never an arbitrary path."""
    if not jobs:
        raise ValueError("empty job plan")
    return re.compile(
        r'(/private/tmp/[^\s<>"\\]+/_harbor-jobs/('
        + "|".join(re.escape(job) for job in sorted(jobs))
        + r")/[^/]+/local-environment)/(workspace|home)"
    )


def package(body, root, pattern=JOB):
    messages = body["messages"]
    if not messages[0]["content"].startswith("You are opencode,"):
        raise ValueError("unexpected agent")
    tools = [t for t in body["tools"] if t["function"]["name"] in ("read", "write", "skill")]
    data = {
        "model": MODEL,
        "messages": messages,
        "tools": tools,
        "temperature": 0,
        "thinking": {"type": "disabled"},
        "max_tokens": MAX_OUT,
        "stream": False,
    }
    raw = json.dumps(data, ensure_ascii=False)
    found = pattern.findall(raw)
    if not found or len({x[0] for x in found}) != 1 or not found[0][0].startswith(str(root) + "/"):
        raise ValueError("unknown job")
    job = found[0][1]
    uid = job.split("-opencode-", 1)[1].split("-", 1)[1].rsplit("-attempt", 1)[0]
    if f"input/{uid}/request.json" not in raw:
        raise ValueError("wrong case")
    text = pattern.sub(".", raw)
    if PATHS.search(text) or str(root) in text:
        raise ValueError("local data")
    payload = json.loads(text)
    describe_tools(payload, job)
    return job, payload


class ScopeError(ValueError):
    """Only finite categories may cross the logging boundary."""

    def __init__(self, tool, reason):
        super().__init__("tool scope")
        self.details = {
            "tool": tool if tool in ("skill", "read", "write") else "unknown",
            "reason": reason,
        }


def rejected(tool, path, job):
    if tool == "skill":
        return ScopeError(tool, "no_skill_arm" if "-without-" in job else "different_skill")
    if tool not in ("read", "write"):
        return ScopeError(tool, "unsupported_tool")
    if not path:
        return ScopeError(tool, "missing_path")
    if ".." in path.split("/"):
        return ScopeError(tool, "parent_reference")
    if path.startswith("/"):
        return ScopeError(tool, "absolute_path")
    return ScopeError(tool, "other_relative_target")


def unique_args(pairs):
    if len(dict(pairs)) != len(pairs):
        raise ValueError("ambiguous arguments")
    return dict(pairs)


def workspace_file(path):
    # Harbor uses /workspace in the task. OpenCode executes relative to its local sandbox.
    # No host resolution, basename matching or traversal, even when the final name is valid.
    if path.startswith("/workspace/"):
        path = path.removeprefix("/workspace/")
    if path.startswith("/") or path.endswith(("/", "/.")) or ".." in path.split("/"):
        return None
    return "/".join(part for part in path.split("/") if part not in ("", "."))


def safe_delta(delta, job):
    allowed = targets(job)
    calls = []
    for i, c in enumerate(delta.get("tool_calls") or []):
        fn = c["function"]
        name = fn["name"]
        try:
            args = json.loads(fn["arguments"], object_pairs_hook=unique_args)
        except (TypeError, ValueError, KeyError) as exc:
            raise ScopeError(name, "invalid_arguments") from exc
        if not isinstance(args, dict) or not isinstance(args.get("filePath", ""), str):
            raise ScopeError(name, "invalid_arguments")
        path = args.get("filePath", "")
        if name == "skill":
            if args.get("name") not in allowed.get("skill", []):
                raise rejected(name, path, job)
        else:
            file = workspace_file(path)
            if file not in allowed.get(name, []):
                raise rejected(name, path, job)
            if file != path:
                fn = {**fn, "arguments": json.dumps({**args, "filePath": file}, ensure_ascii=False)}
        calls.append({"id": c["id"], "index": i, "type": "function", "function": fn})
    if calls:
        return {"tool_calls": calls}
    return {"content": delta.get("content") or "Done."}


class Ledger(CallLedger):
    def __init__(self, path, limits=None):
        super().__init__(path, limits or Limits(LIMIT, CAP), PRICE, MAX_OUT)


class Handler(BaseHTTPRequestHandler):
    def log_message(self, *args):
        pass

    def do_POST(self):
        srv = self.server
        if (
            self.path != "/v1/chat/completions"
            or self.headers.get("Authorization") != "Bearer " + srv.token
        ):
            return self.send_error(403)
        try:
            body = json.loads(self.rfile.read(int(self.headers["Content-Length"])))
            if not body.get("stream") or body["model"] != MODEL:
                return self.send_error(403)
            if body["messages"][0]["content"].startswith("You are a title generator"):
                self.reply({"content": "File task"}, {})
                return
            job, data = package(body, srv.root, getattr(srv, "job_pattern", JOB))
            result, event = srv.ledger.invoke(srv.answer, srv.label, job, data)
            usage = result["usage"]
            self.reply(safe_delta(result["choices"][0]["message"], job), usage)
        except Exception as e:  # noqa: BLE001 - never leak provider exceptions or headers to a child
            reason = (
                str(e)
                if type(e) is ValueError
                and str(e)
                in [
                    "local data",
                    "unknown job",
                    "unexpected agent",
                    "tool scope",
                    "budget",
                    "wrong case",
                ]
                else type(e).__name__
            )
            with srv.ledger.lock:
                srv.ledger.record(
                    {
                        "failure": "tool scope" if isinstance(e, ScopeError) else reason,
                        "label": srv.label,
                        "job": locals().get("job", "unknown"),
                        **(
                            {"request": event["n"], **e.details}
                            if isinstance(e, ScopeError)
                            else {}
                        ),
                    }
                )
            print("gateway blocked", reason, flush=True)
            self.send_error(403)

    def reply(self, delta, usage):
        finish = "tool_calls" if "tool_calls" in delta else "stop"
        wire = []
        mid = "chatcmpl-" + secrets.token_hex(8)
        for data, reason in [({"role": "assistant", **delta}, None), ({}, finish)]:
            part = {
                "id": mid,
                "model": MODEL,
                "object": "chat.completion.chunk",
                "created": 1,
                "choices": [{"index": 0, "delta": data, "finish_reason": reason}],
            }
            if reason and usage:
                part["usage"] = {
                    k: usage[k] for k in ("prompt_tokens", "completion_tokens", "total_tokens")
                }
            wire.append("data: " + json.dumps(part) + "\n\n")
        raw = ("".join(wire) + "data: [DONE]\n\n").encode()
        self.send_response(200)
        self.send_header("Content-Type", "text/event-stream")
        self.send_header("Content-Length", str(len(raw)))
        self.end_headers()
        self.wfile.write(raw)
