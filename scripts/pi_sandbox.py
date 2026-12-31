"""Offline Pi transport for SkillEvaluator's native local Pi agent, never a model proxy."""

import json
import os
import re
import shutil
from pathlib import Path

from scripts import skill_gateway as gateway
from scripts import skill_runtime as runtime

VERSION = "1.10.0"
PACKAGE = "@earendil-works/pi-coding-agent"


def package_dir():
    """Resolve only an installed npm package or Pi's managed release, never user settings."""
    found = shutil.which("pi")
    if not found or not shutil.which("node"):
        raise RuntimeError("sandbox_unavailable")
    exe = Path(found).resolve()
    package = (
        exe.parents[2]
        if exe.name == "cli.js"
        else (exe.parent.parent / "install/releases" / VERSION / "node_modules" / PACKAGE)
    )
    try:
        meta = json.loads((package / "package.json").read_text())
        if meta["name"] == PACKAGE and meta["version"] == VERSION:
            return package
    except (OSError, ValueError, KeyError):
        pass
    raise RuntimeError("sandbox_unavailable")


def stage_cli(root):
    # The strict local sandbox allows only the resolved npm package and its interpreter.
    # Stage the self-contained distribution, never ~/.pi settings, credentials or plugins.
    source = package_dir()
    target = root / "node_modules" / PACKAGE
    shutil.copytree(source / "dist/bundle", target / "dist/bundle")
    shutil.copyfile(source / "package.json", target / "package.json")
    binary = target / "bin/pi"
    binary.parent.mkdir()
    binary.write_text(
        """#!/usr/bin/env node
process.env.PI_OFFLINE = '1';
process.env.PI_SKIP_VERSION_CHECK = '1';
process.env.DO_NOT_TRACK = '1';
process.argv.splice(2,0,'--tools','read,write','--no-context-files','--no-extensions',
                    '--no-mcp','--no-prompt-templates','--no-themes');
import('../dist/bundle/cli.js');
"""
    )
    binary.chmod(0o700)
    return os.pathsep.join((str(binary.parent), str(Path(shutil.which("node")).parent)))


def skill_file(base, name):
    return f"{base}/home/.agents/skills/{name}/SKILL.md"


def identify(body, server):
    system = body["messages"][0]["content"]
    found = server.job_pattern.findall(system)
    if (
        not system.startswith("You are a coding assistant running inside pi,")
        or {t["function"]["name"] for t in body["tools"]} != {"read", "write"}
        or not found
        or len({x[0] for x in found}) != 1
    ):
        raise ValueError("invalid Pi request")
    base, job, _ = found[0]
    uid, with_skill = server.jobs[job]
    cwd = f"{base}/workspace"
    location = skill_file(base, server.skill)
    if (
        not Path(base).is_relative_to(server.root)
        or ".." in Path(base).parts
        or not system.rstrip().endswith(f"<cwd>\n{cwd}\n</cwd>")
        or (f"<location>{location}</location>" in system) != with_skill
        or f"input/{uid}/request.json" not in str(body["messages"][1]["content"])
    ):
        raise ValueError("wrong Pi workspace")
    return job, uid, with_skill, base, location


def script(body, server):
    from scripts.skill_sandbox import scripted_step

    job, uid, with_skill, _, location = identify(body, server)
    fixture = server.fixtures[uid]
    steps = [("read", {"path": f"input/{uid}/request.json"})]
    if with_skill and fixture.load_skill:
        steps.append(("read", {"path": location}))
    steps += [
        ("write", {"path": "result.json", "content": fixture.answer}),
        ("read", {"path": "result.json"}),
    ]
    return job, scripted_step(body, steps, fixture.answer)


class Handler(gateway.Handler):
    """Only predetermined read/write calls. No endpoint, credential or user-supplied tool."""

    def do_POST(self):
        srv = self.server
        if (
            self.path != "/v1/chat/completions"
            or self.headers.get("Authorization") != "Bearer " + srv.token
        ):
            return self.send_error(403)
        try:
            body = json.loads(self.rfile.read(int(self.headers["Content-Length"])))
            if not body.get("stream") or body["model"] != gateway.MODEL or not body.get("tools"):
                return self.send_error(403)
            job, answer = script(body, srv)
            result, _ = srv.ledger.invoke(lambda _: answer, srv.label, job, body)
            self.reply(result["choices"][0]["message"], result["usage"])
        except (ValueError, IndexError, KeyError, TypeError, AttributeError, RuntimeError):
            self.send_error(403)


def trace(raw, job, name, uid, document, request):
    """Match assistant turns to Pi's real tool starts and results, including full body reads."""
    stream = [json.loads(s) for s in raw.decode().splitlines() if s.startswith("{")]
    if not stream or stream[0]["type"] != "session":
        raise ValueError("missing Pi session")
    cwd = stream[0]["cwd"]
    if not re.search(
        r"/_harbor-jobs/" + re.escape(job) + r"/[^/]+/local-environment/workspace$", cwd
    ):
        raise ValueError("wrong Pi job")
    location = skill_file(str(Path(cwd).parent), name)
    events, actions, reads = [], [], {}
    pending, started = {}, set()
    final = None
    turn = 0
    for e in stream:
        kind = e["type"]
        if kind == "message_end" and e["message"]["role"] == "assistant":
            m = e["message"]
            if (
                pending
                or final is not None
                or m["provider"] != "harbor-endpoint"
                or m["model"] != gateway.MODEL
            ):
                raise ValueError("invalid Pi turn")
            turn += 1
            text = []
            for part in m["content"]:
                if part["type"] == "toolCall" and part["id"] not in pending:
                    pending[part["id"]] = (part["name"], part["arguments"])
                elif part["type"] == "text":
                    text.append(part["text"])
                else:
                    raise ValueError("unexpected Pi content")
            if m["stopReason"] != ("toolUse" if pending else "stop"):
                raise ValueError("unexpected Pi response")
            if not pending:
                final = "".join(text)
        elif kind == "tool_execution_start":
            if e["toolCallId"] in started or pending.get(e["toolCallId"]) != (
                e["toolName"],
                e["args"],
            ):
                raise ValueError("unmatched Pi call")
            started.add(e["toolCallId"])
        elif kind == "tool_execution_end":
            if (
                e["toolCallId"] not in started
                or pending[e["toolCallId"]][0] != e["toolName"]
                or e["isError"] is not False
            ):
                raise ValueError("failed Pi tool")
            started.remove(e["toolCallId"])
            tool, args = pending.pop(e["toolCallId"])
            path = args["path"]
            record = {"tool": tool, "allowed": True, "success": True}
            if tool == "read" and set(args) == {"path"}:
                (part,) = e["result"]["content"]
                text = part["text"]
                if path == location and document and text == document:
                    record.update(tool="skill", target=True, body_verified=True)
                elif path == "result.json":
                    record["file"] = path
                    reads[str(len(events))] = runtime.sha(text.encode())
                elif path == f"input/{uid}/request.json" and text == request:
                    record["file"] = path
                else:
                    raise ValueError("unexpected or incomplete Pi read")
            elif tool == "write" and path == "result.json" and set(args) == {"path", "content"}:
                record.update(file=path, content=args["content"])
            else:
                raise ValueError("unexpected Pi action")
            actions.append([record["tool"], turn])
            events.append(record)
    if (
        pending
        or not final
        or gateway.PATHS.search(final)
        or stream[-1]["type"] != "agent_settled"
        or stream[-1]["aborted"] is not False
    ):
        raise ValueError("incomplete Pi session")
    return events, {"actions": actions, "read_digests": reads, "final_text": final}
