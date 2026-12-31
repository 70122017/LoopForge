"""Deterministic local replies for the P2 wiring test. Never use a provider or an answer key."""

import re

from packages.evaluation.skill_bundle import encode, parse

START = "仅降雨时封闭，其他情况按可用时间排程。"


def scripted(payload):
    system, user = [m["content"] for m in payload["messages"]]
    if payload["temperature"] == 0:
        params = re.search(r'"观测参数":\s*"([^"]+)"', user)[1]
        rain, wind, sight, urgent, window, cal, wanted = map(int, params.split("/"))
        level = re.search(r"模拟修订([0-9]+)", system)
        version = int(level[1]) if level else 0
        closed = rain or (version >= 1 and wind >= 12)
        wait = version >= 2 and sight < 5 and (version < 3 or not urgent)
        frames = 0 if closed or wait else max(0, (window - cal - 5) // 10)
        if version >= 4:
            frames = min(frames, wanted)
        reply = {
            "处置": "封闭" if closed else "执行" if frames else "暂缓",
            "开顶": bool(frames),
            "曝光帧": frames,
            "拍摄分钟": frames * 10,
        }
    elif "## Previous Optimizer Meta Skill" in user:
        reply = {"meta_skill_content": "mock meta skill"}
    elif "## Previous Slow Update Guidance" in user:
        reply = {"slow_update_content": "mock slow guidance"}
    else:
        direct = user.startswith('{"goal"')
        body = parse(user)["parent"] if direct else user
        found = re.search("^模拟修订([0-9]+)$", body, re.MULTILINE)
        old = found[0] if found else START
        new = "模拟修订" + str(int(found[1]) + 1 if found else 1)
        if direct:
            reply = {"prompt": body.replace(old, new), "reasoning": "offline"}
        else:
            edits = (
                []
                if "Successful Trajectories" in user
                else [{"op": "replace", "target": old, "content": new}]
            )
            reply = {
                "learning_rate": 1,
                "selected_indices": [0],
                "edits": edits,
                "patch": {"edits": edits, "reasoning": "offline"},
                "reasoning": "offline",
            }
    return {
        "usage": {"prompt_tokens": 400, "completion_tokens": 50},
        "choices": [{"message": {"content": encode(reply)}}],
    }
