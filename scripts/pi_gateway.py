"""Translate native Pi tool messages to the website's metered DeepSeek transport."""

import json
import re

from scripts import pi_sandbox as pi
from scripts import skill_gateway as gw


def tools(uid, skill):
    paths = [f"input/{uid}/request.json", "result.json"]
    if skill:
        paths.append(skill)
    result = []
    for name, targets in (("read", paths), ("write", ["result.json"])):
        fields = {"path": {"type": "string", "enum": targets}}
        if name == "write":
            fields["content"] = {"type": "string"}
        result.append(
            {
                "type": "function",
                "function": {
                    "name": name,
                    "description": "Read the complete file."
                    if name == "read"
                    else "Replace the entire file.",
                    "parameters": {
                        "type": "object",
                        "properties": fields,
                        "required": list(fields),
                        "additionalProperties": False,
                    },
                },
            }
        )
    return result


def translate(call, uid, location, virtual, *, inbound):
    """No host path supplied by the model is executable, including a guessed Skill path."""
    fn = call["function"]
    name = fn["name"]
    args = json.loads(fn["arguments"], object_pairs_hook=gw.unique_args)
    if not isinstance(args, dict) or not isinstance(args.get("path"), str):
        raise TypeError("invalid Pi arguments")
    path = args["path"]
    target = gw.workspace_file(path)
    if name == "read" and set(args) == {"path"}:
        if virtual and path == (virtual if inbound else location):
            target = location if inbound else virtual
        elif target not in (f"input/{uid}/request.json", "result.json"):
            raise gw.rejected(name, path, "")
    elif (
        name != "write"
        or target != "result.json"
        or set(args) != {"path", "content"}
        or not isinstance(args["content"], str)
    ):
        raise gw.rejected(name, path, "")
    if not isinstance(call["id"], str) or not call["id"] or call["type"] != "function":
        raise ValueError("invalid Pi tool call")
    return {
        "id": call["id"],
        "type": "function",
        "function": {
            "name": name,
            "arguments": json.dumps({**args, "path": target}, ensure_ascii=False),
        },
    }


def package(body, server):
    job, uid, available, base, location = pi.identify(body, server)
    virtual = f"/skills/{server.skill}/SKILL.md" if available else None
    system, user, *history = body["messages"]
    if system["role"] != "system" or user["role"] != "user":
        raise ValueError("invalid Pi roles")
    prompt = server.prompts[uid]
    if user["content"] != [{"type": "text", "text": prompt}]:
        raise ValueError("wrong Pi task")
    text = re.sub(r"<docs>.*?</docs>", "", system["content"], count=1, flags=re.DOTALL)
    if virtual:
        text = text.replace(location, virtual)
    messages = [
        {"role": "system", "content": text.replace(base + "/workspace", "/workspace")},
        {"role": "user", "content": prompt},
    ]
    pending = {}
    written = None
    for msg in history:
        role = msg["role"]
        if role == "assistant" and not pending and msg.get("tool_calls"):
            calls = [translate(c, uid, location, virtual, inbound=False) for c in msg["tool_calls"]]
            pending = {c["id"]: json.loads(c["function"]["arguments"]) for c in calls}
            if len(pending) != len(calls):
                raise ValueError("duplicate Pi tool call")
            messages.append({"role": role, "content": msg.get("content"), "tool_calls": calls})
        elif role == "tool" and msg["tool_call_id"] in pending:
            args = pending.pop(msg["tool_call_id"])
            content = msg["content"]
            if "content" in args:
                written = args["content"]
                if content != "Successfully wrote to result.json":
                    raise ValueError("Pi write failed")
            else:
                expected = (
                    server.document
                    if args["path"] == virtual
                    else written
                    if args["path"] == "result.json"
                    else server.inputs[uid]
                )
                if expected is None or content != expected:
                    raise ValueError("unverified Pi read")
            messages.append({"role": role, "content": content, "tool_call_id": msg["tool_call_id"]})
        else:
            raise ValueError("unexpected Pi history")
    if pending:
        raise ValueError("missing Pi result")
    payload = {
        "model": gw.MODEL,
        "messages": messages,
        "tools": tools(uid, virtual),
        "temperature": 0,
        "thinking": {"type": "disabled"},
        "max_tokens": gw.MAX_OUT,
        "stream": False,
    }
    raw = json.dumps(payload, ensure_ascii=False)
    if gw.PATHS.search(raw) or server.token in raw or str(server.root) in raw:
        raise ValueError("local data")
    return job, payload, (uid, location, virtual)


def safe_delta(message, scope):
    uid, location, virtual = scope
    if gw.PATHS.search(json.dumps(message, ensure_ascii=False)):
        raise ValueError("unexpected path")
    calls = [
        dict(translate(c, uid, location, virtual, inbound=True), index=i)
        for i, c in enumerate(message.get("tool_calls") or [])
    ]
    if calls:
        if len({c["id"] for c in calls}) != len(calls):
            raise ValueError("duplicate Pi tool id")
        return {"tool_calls": calls}
    if not isinstance(message.get("content"), str) or not message["content"].strip():
        raise ValueError("empty Pi answer")
    return {"content": message["content"]}


class Handler(gw.Handler):
    def do_POST(self):
        srv = self.server
        if (
            self.path != "/v1/chat/completions"
            or self.headers.get("Authorization") != "Bearer " + srv.token
        ):
            return self.send_error(403)
        try:
            body = json.loads(
                self.rfile.read(int(self.headers["Content-Length"])),
                object_pairs_hook=gw.unique_args,
            )
            # SkillEvaluator's separate review/summary calls must never reach the model.
            if body.get("stream") is not True or body["model"] != gw.MODEL or not body.get("tools"):
                return self.send_error(403)
            job, payload, scope = package(body, srv)
            result, _ = srv.ledger.invoke(srv.answer, srv.label, job, payload)
            delta = safe_delta(result["choices"][0]["message"], scope)
            self.reply(delta, result["usage"])
        except Exception:  # noqa: BLE001 - no upstream error details or local paths in the response
            with srv.ledger.lock:
                srv.ledger.record(
                    {
                        "failure": "Pi gateway blocked",
                        "label": srv.label,
                        "job": locals().get("job", "unknown"),
                    }
                )
            self.send_error(403)
