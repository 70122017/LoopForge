"""Mount optional readback guidance and a read-only local validator on the existing gateway."""

from dataclasses import dataclass, field
from threading import Lock

from packages.evaluation.agent_delivery import digest
from packages.evaluation.reliability import Mode, ValidationTool, instruction, public_checks
from packages.evaluation.skill_bundle import encode, parse
from scripts import skill_gateway as gateway
from scripts.skill_runtime import read_contents

MARKER = "\n[validate_result] "


def latest_read(messages):
    """Bind tool results by call ID. Ignore old reads after rewrites or concurrent writes."""
    calls = {}
    last_write = None
    latest = None
    seen = set()
    for index, message in enumerate(messages):
        if message["role"] != "tool":
            latest = None
        if message["role"] == "assistant":
            for call in message.get("tool_calls") or []:
                fn = call["function"]
                try:
                    args = parse(fn["arguments"])
                except (ValueError, TypeError, RecursionError):
                    return None
                if not isinstance(args, dict) or call["id"] in calls:
                    return None
                calls[call["id"]] = (index, fn["name"], args)
                if fn["name"] == "write":
                    if args.get("filePath") not in ("result.json", "./result.json") or (
                        last_write and last_write[0] == index
                    ):
                        return None
                    last_write = (index, args.get("content"))
        elif message["role"] == "tool":
            call_id = message.get("tool_call_id")
            if call_id in seen:
                return None
            seen.add(call_id)
            origin = calls.get(call_id)
            if (
                not origin
                or origin[1] != "read"
                or origin[2].get("filePath") not in ("result.json", "./result.json")
            ):
                continue
            if not last_write or last_write[0] >= origin[0]:
                continue
            output = message.get("content")
            if not isinstance(output, str):
                continue
            observed = read_contents(output)
            proposed = last_write[1]
            complete = (
                isinstance(proposed, str)
                and observed == proposed.removesuffix("\n")
                and origin[2].get("offset", 1) == 1
            )
            latest = index, proposed if complete else None
    return latest


@dataclass
class DeliveryPolicy:
    mode: Mode
    tools: dict[str, ValidationTool]
    checks_sha: str | None = None
    feedback: list = field(default_factory=list)
    lock: Lock = field(default_factory=Lock)

    @classmethod
    def bind(cls, mode, tasks, checks=None):
        instruction(mode)
        if mode != "checked":
            return cls(mode, {})
        if not checks:
            raise ValueError("checked mode requires public validation rules")
        profiles = public_checks(checks)
        if gateway.PATHS.search(encode([p.model_dump() for p in profiles])):
            raise ValueError("local data in validation rules")
        tools = {
            uid: ValidationTool.bind(profiles, task.prompt, parse(task.input_json))
            for uid, task in tasks.items()
        }

        return cls(mode, tools, digest(checks))

    @property
    def guidance(self):
        return instruction(self.mode)

    def prepare(self, job, payload):
        """Annotate only this request copy. Preserve original file, transcript and tool scope."""
        if self.mode != "checked":
            return payload, None
        result = latest_read(payload["messages"])
        if not result:
            return payload, None
        index, raw = result
        uid = gateway.targets(job)["read"][0].split("/")[1]
        verdict = self.tools[uid].inspect(raw)
        messages = list(payload["messages"])
        m = messages[index]
        messages[index] = {**m, "content": m["content"] + MARKER + encode(verdict)}
        return {**payload, "messages": messages}, verdict

    def ledger(self, path, limits):
        return ReviewLedger(path, limits, self)


class ReviewLedger(gateway.Ledger):
    def __init__(self, path, limits, policy):
        super().__init__(path, limits)
        self.policy = policy

    def invoke(self, answer, label, job, payload):
        # Reservation and metering must include feedback, even on a retry.
        request, verdict = self.policy.prepare(job, payload)
        result, event = super().invoke(answer, label, job, request)
        if verdict:
            with self.policy.lock:
                self.policy.feedback.append({"job": job, "request": event["n"], **verdict})
        return result, event
