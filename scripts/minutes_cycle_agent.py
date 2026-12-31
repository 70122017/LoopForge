"""Isolated Skill-up runner. Only the local broker knows the provider key and grading labels."""

import http.client
import json
import os
import sys
from importlib.metadata import version
from pathlib import Path


def send(route, data):
    conn = http.client.HTTPConnection("127.0.0.1", int(os.environ["CYCLE_PORT"]), timeout=58)
    try:
        conn.request("POST", "/" + route, json.dumps(data), {"X-Cycle": os.environ["CYCLE_ID"]})
        response = conn.getresponse()
        if response.status != 200:
            raise RuntimeError("Broker declined request")
        return json.loads(response.read())
    finally:
        conn.close()


def main():
    if sys.argv[1] == "judge":
        result = send("grade", {"cid": sys.argv[2], "message": os.environ["EVAL_FINAL_MESSAGE"]})
        print(json.dumps(result))
        return int(not result["passed"] or os.environ["EVAL_EXIT_CODE"] != "0")
    from probe_minutes_skill import check, run_harness

    if version("deepseek-harness-sdk") != "0.3.0rc2":
        raise ValueError("Expected SDK 0.3.0rc2")
    inp = json.loads(Path(sys.argv[1]).read_text())
    cid = inp["case_id"]
    text = Path(".dsh/skills/check-evidence/SKILL.md").read_text()
    prompt = inp["messages"][0]["content"]
    arm = sys.argv[2]

    def complete(task, body):
        try:
            return send("complete", {"cid": cid, "prompt": task, "body": body})["message"]
        except (OSError, RuntimeError, http.client.HTTPException):
            return "BROKER_FAILURE"

    ev = run_harness(arm, text, prompt, installed_workspace=Path.cwd(), after_load=complete)
    answer = ev.pop("response")
    if not check(ev) or answer == "BROKER_FAILURE":
        raise RuntimeError("Could not verify delivery or completion")
    send("evidence", {"cid": cid, "evidence": ev})
    print(json.dumps({"exit_code": 0, "final_message": answer}))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
