"""Harbor interpreter entry point. Only scripted responses through the loopback gateway."""

import sys
from pathlib import Path

from packages.evaluation.skill_bundle import Bundle, encode, parse
from scripts.skill_sandbox import scripted, simulate_local


def probe(payload, fixtures, overrides):
    """Allow controlled file/reply disagreements and a response to observed Skill text."""
    path = next(t["function"] for t in payload["tools"] if t["function"]["name"] == "read")
    uid = path["parameters"]["properties"]["filePath"]["enum"][0].split("/")[1]
    spec = overrides.get(uid, {})
    if "when_loaded" in spec and any(
        spec["when_loaded"] in str(m["content"]) for m in payload["messages"] if m["role"] == "tool"
    ):
        fixtures = {uid: fixtures[uid].model_copy(update={"answer": encode(spec["file"])})}
    response = scripted(payload, fixtures)
    message = response["choices"][0]["message"]
    if "content" in message and "reply" in spec:
        message["content"] = encode(spec["reply"])
    return response


if __name__ == "__main__":
    folder = Path(sys.argv[1])
    overrides = parse((folder / "overrides.json").read_text())
    simulate_local(
        Bundle(folder),
        folder / "fixture.jsonl",
        folder,
        probe=lambda payload, fixtures: probe(payload, fixtures, overrides),
    )
