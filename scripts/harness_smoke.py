"""Local-only OpenCode integration check. Scripted responses exercise real reads and writes."""

import json
import re
from pathlib import Path

from packages.evaluation.agent_delivery import Guidance
from scripts import harness_round as run

# Fixed transport fixtures. The runtime checks never see the verifier or expected labels.
FIXTURES = {
    "r14": {"处理": "候补", "发运": 0, "排队": 14, "快线": False, "复查": False},
    "r16": {"运单号": "00091357", "库位": "C-006"},
    "a12": {"处理": "拒播", "扣次": 0, "余次": 4, "加标": False, "复审": False},
    "a17": {"已用合计": 59},
}
GUIDE = Guidance(route=True, readback=True).prompt()


def scripted(payload):
    messages = payload["messages"]
    text = str(messages)
    uid = re.search(r"input/([ar]1[0-9])/request.json", text)[1]
    skill = run.CASES["rental" if uid.startswith("r") else "airing"]["name"]
    if not all(line in text for line in GUIDE.splitlines()):
        raise ValueError("guidance missing")
    steps = [("read", {"filePath": f"input/{uid}/request.json"})]
    enabled = any(t["function"]["name"] == "skill" for t in payload["tools"])
    if enabled and uid in ("a12", "r14"):
        steps.append(("skill", {"name": skill}))
    final = json.dumps(FIXTURES[uid], ensure_ascii=False)
    if uid in ("a12", "r14"):
        steps.extend(
            [
                ("write", {"filePath": "result.json", "content": "{}"}),
                ("read", {"filePath": "result.json"}),
            ]
        )
    steps.extend(
        [
            ("write", {"filePath": "result.json", "content": final}),
            ("read", {"filePath": "result.json"}),
        ]
    )
    i = sum(len(m.get("tool_calls", [])) for m in messages)
    if i < len(steps):
        name, args = steps[i]
        msg = {
            "tool_calls": [
                {
                    "index": 0,
                    "id": f"call_{i}",
                    "type": "function",
                    "function": {"name": name, "arguments": json.dumps(args)},
                }
            ]
        }
    else:
        if i != len(steps) or final not in str(messages[-1]):
            raise ValueError("final read failed")
        msg = {"content": final}
    return {
        "choices": [{"message": msg}],
        "usage": {"prompt_tokens": 20, "completion_tokens": 3, "total_tokens": 23},
    }


def smoke(root):
    if root.parent != Path("/private/tmp") or not root.name.startswith("lf-skill-"):
        raise ValueError("use a new /private/tmp/lf-skill-* directory")
    cases = {
        n: {**s, "cases": [row for row in s["cases"] if row[0] in FIXTURES]}
        for n, s in run.CASES.items()
    }
    run.s.execute(root, scripted, labels=run.LABELS, cases=cases, guidance=GUIDE)
    data = run.h.report.collect(root, False, arms="AB", cases=cases)
    run.h.save(root / "agent.json", data)
    run.h.save(root / "replies.json", run.h.delivery.capture(root, data, include_actions=True))
    if (
        data["failures"]
        or len(data["records"]) != 16
        or any(r["error"] or not r["reward"]["overall"] for r in data["records"])
    ):
        raise ValueError("incomplete fixture")


if __name__ == "__main__":
    import argparse

    p = argparse.ArgumentParser(description=__doc__)
    p.add_argument("workspace", type=Path)
    smoke(p.parse_args().workspace)
