"""Tiny, separate ChatGPT subscription probe. Never resumes or writes a DeepSeek lane."""

import argparse
import hashlib
import json
import os
import re
import subprocess
import tempfile
import time
from itertools import islice
from pathlib import Path

from packages.evaluation.graders import Grader
from packages.evaluation.skill_bundle import Item, encode, parse
from packages.loop_core.llm_client import LLMUsage, completion_error
from packages.loop_core.sensitive_config import is_sensitive_config_key

ROOT = Path(__file__).resolve().parents[1]
PACK = ROOT / "examples/observatory-development"
OUTPUT = ROOT / "docs/checkpoints/2026-12-29/codex-probe-01"
CASES = ("d01", "d02", "d02")
PREFIX = "仅根据以下内容作答，不使用工具或读取文件。\n"
CLI = [
    "codex",
    "exec",
    "--ephemeral",
    "--json",
    "--skip-git-repo-check",
    "--ignore-user-config",
    "-c",
    'forced_login_method="chatgpt"',
    "--sandbox",
    "read-only",
    "--no-read-memories",
    "--no-subagents",
    "--disable",
    "multi_agent_v2",
    "--disable",
    "apps",
    "--disable",
    "plugins",
    "--disable",
    "shell_tool",
    "--web-search",
    "disabled",
    "--effort",
    "low",
    "-",
]


def digest(text):
    return hashlib.sha256(text.encode()).hexdigest()


def prepare(pack=PACK):
    families = parse((pack / "families.json").read_text())
    body = (pack / "SKILL.md").read_text().split("\n---\n", 1)[1].strip()
    with (pack / "dataset.jsonl").open() as stream:
        items = [Item.model_validate(parse(s)) for s in islice(stream, 2)]
    if tuple(r.id for r in items) != CASES[:2] or any(families[r.family] != "train" for r in items):
        raise ValueError("unexpected dev split")
    # Flatten only the two message bodies. No reference, metadata or previous answers.
    prompts, references = {}, {}
    for row in items:
        data = json.dumps(row.input, ensure_ascii=False, indent=2)
        prompts[row.id] = (
            f"仅根据以下内容作答，不使用工具或读取文件。\n{body}\n{row.prompt}\n{data}\n只返回 JSON。"
        )
        references[row.id] = encode(row.expected)
    return prompts, references


class TurnError(ValueError):
    """A safe diagnostic. Keep reliable usage even when the answer must be rejected."""

    def __init__(self, reason, usage=None):
        super().__init__(reason)
        self.usage = usage


# Scan a temporary copy including nested JSON strings. Never rewrite model bytes.
_PRIVATE = re.compile(
    r"(?<![\w./<-])/(?!/)[^\s\"']|/(?:Users|private|tmp|opt|var|home|Volumes)/|file://"
    r"""|\b[A-Za-z]:[\\/]|(?:^|[\s("'])\\{2,}[\w.-]+\\+[\w.-]+|\bapi key\s*[:=]"""
    r"|\bsk-[a-z0-9_-]{12,}|\bbearer\s+\S+|-----BEGIN [^-]*PRIVATE KEY-----"
    r"|://[^/\s:@]+:[^/\s@]+@",
    re.IGNORECASE,
)
_ASSIGNMENT = re.compile(r"""\b([a-zA-Z][\w-]*)["']?\s*[:=]""")


def validate_text(text):
    if not isinstance(text, str) or not text:
        raise ValueError("missing Codex text")
    visible = re.sub(r'\\+(?=["/])', "", text)
    if _PRIVATE.search(visible) or any(
        is_sensitive_config_key(key) for key in _ASSIGNMENT.findall(visible)
    ):
        raise ValueError("private material in Codex text")


def validate_usage(raw):
    if not isinstance(raw, dict):
        raise TurnError("missing usage")
    mapped = dict(
        raw, prompt_tokens=raw.get("input_tokens"), completion_tokens=raw.get("output_tokens")
    )
    counts = LLMUsage.from_response({"usage": mapped})
    cached = raw.get("cached_input_tokens")
    if not counts.reported or type(cached) is not int or not 0 <= cached <= counts.input_tokens:
        raise TurnError("invalid usage")
    return {k: raw[k] for k in ("input_tokens", "cached_input_tokens", "output_tokens")}


def _check_status(event, usage, *, final):
    for key in ("finish_reason", "stop_reason"):
        if key in event:
            reason = event[key]
            error = completion_error(reason)
            if error or reason in ("max_output_tokens", "token_limit", "truncated", "incomplete"):
                raise TurnError(error or "output_truncated", usage)
    status = event.get("status")
    if final and (
        event.get("incomplete")
        or status in ("in_progress", "pending", "queued", "running", "processing")
    ):
        raise TurnError("incomplete Codex result", usage)
    if status in ("failed", "incomplete", "truncated", "cancelled", "canceled") or any(
        event.get(k)
        for k in ("truncated", "incomplete_details", "error", "tool_calls", "function_call")
    ):
        raise TurnError("incomplete or non-text Codex event", usage)


def read_turn(output):
    # JSONL records use LF. splitlines() also splits exact text at U+2028/U+2029.
    try:
        events = [parse(line) for line in output.split("\n") if line.strip()]
    except ValueError:
        raise TurnError("malformed Codex event") from None
    if len(events) < 3 or any(not isinstance(e, dict) for e in events):
        raise TurnError("incomplete turn")
    thread = events[0].get("thread_id")
    usage = validate_usage(events[-1].get("usage"))
    if (
        events[0].get("type") != "thread.started"
        or not isinstance(thread, str)
        or not thread.strip()
        or events[1].get("type") != "turn.started"
        or events[-1].get("type") != "turn.completed"
    ):
        raise TurnError("invalid turn sequence", usage)
    messages = []
    for event in events:
        _check_status(event, usage, final=event.get("type") in ("item.completed", "turn.completed"))
    for event in events[2:-1]:
        item = event.get("item")
        if (
            event.get("type") not in ("item.started", "item.updated", "item.completed")
            or not isinstance(item, dict)
            or item.get("type") not in ("agent_message", "reasoning")
        ):
            raise TurnError("unexpected event or tool", usage)
        _check_status(item, usage, final=event["type"] == "item.completed")
        if event["type"] == "item.completed" and item["type"] == "agent_message":
            messages.append(item.get("text"))
    if len(messages) != 1:
        raise TurnError("incomplete or ambiguous turn", usage)
    try:
        validate_text(messages[0])
    except ValueError:
        raise TurnError("invalid or private Codex reply", usage) from None
    return digest(thread), usage, messages[0]


def answer(prompt):
    validate_text(prompt)
    env = {k: os.environ[k] for k in ("HOME", "PATH", "TMPDIR", "LANG") if k in os.environ}
    with tempfile.TemporaryDirectory() as cwd:

        def call(cmd, text="", timeout=12):
            return subprocess.run(
                cmd,
                input=text,
                cwd=cwd,
                env=env,
                text=True,
                capture_output=True,
                timeout=timeout,
                check=True,
            )

        login = call(["codex", "login", "status"])
        status = (login.stdout + "\n" + login.stderr).splitlines()
        if not any(line.strip().startswith("Logged in using ChatGPT") for line in status):
            raise RuntimeError("subscription login required")
        return read_turn(call(CLI, prompt, 120).stdout)


def run(prompts, references, out):
    out.mkdir(parents=True, exist_ok=False)
    grader = Grader(kind="json")
    rows = []
    for uid in CASES:
        row = {"case": uid, "prompt_sha256": digest(prompts[uid]), "status": "started"}
        rows.append(row)

        def save():
            (out / "report.json").write_text(json.dumps(rows, ensure_ascii=False, indent=2) + "\n")

        save()
        start = time.monotonic()
        try:
            thread, usage, result = answer(prompts[uid])
            if any(r.get("thread_sha256") == thread for r in rows):
                raise ValueError("thread reused")
            score, reason = grader.grade(result, references[uid])
            row.update(
                status="completed",
                thread_sha256=thread,
                usage=usage,
                answer=result,
                score=score,
                reason=reason,
                wrong=grader.wrong_fields(result, references[uid]),
            )
        except (
            ValueError,
            KeyError,
            TypeError,
            OSError,
            RuntimeError,
            subprocess.SubprocessError,
        ) as exc:
            row.update(status="stopped", error=type(exc).__name__)
            raise SystemExit("Probe stopped: " + type(exc).__name__) from None
        finally:
            row["seconds"] = round(time.monotonic() - start, 2)
            save()
        print(uid, row["usage"], row["score"], flush=True)


if __name__ == "__main__":
    parser = argparse.ArgumentParser()
    parser.add_argument("--confirm", default="")
    args = parser.parse_args()
    prompts, references = prepare()
    seal = digest(encode([CLI, CASES, prompts]))
    if not args.confirm:
        print("Preview only. Codex subscription, 3 dev turns:", CASES, seal)
    elif args.confirm == seal:
        run(prompts, references, OUTPUT)
    else:
        parser.error("preview changed")
