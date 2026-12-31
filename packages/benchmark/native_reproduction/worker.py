"""Private isolated interpreter. Source trees are checked by the parent before extraction."""

import json
import sys
from pathlib import Path


def deny_external(event, args):
    if event in {
        "socket.connect",
        "socket.getaddrinfo",
        "socket.sendto",
        "subprocess.Popen",
        "os.system",
    }:
        raise RuntimeError(f"offline-only: {event}")


def compare(expected, actual, path="config"):
    if type(expected) is not type(actual):
        raise ValueError(f"{path}: type mismatch")
    if isinstance(expected, dict):
        keys = expected.keys() ^ actual.keys()
        if keys:
            raise ValueError(f"{path}: unexpected or missing keys {sorted(keys)}")
        for name in expected:
            compare(expected[name], actual[name], f"{path}.{name}")
    elif isinstance(expected, list):
        if len(expected) != len(actual):
            raise ValueError(f"{path}: length mismatch")
        for i, value in enumerate(expected):
            compare(value, actual[i], f"{path}[{i}]")
    elif expected != actual:
        raise ValueError(f"{path}: value mismatch")


def skill_config(tasks):
    first = next(iter(tasks.values()))["config"]
    common = {
        key: value
        for key, value in first.items()
        if all(
            key in item["config"] and json.dumps(item["config"][key]) == json.dumps(value)
            for item in tasks.values()
        )
    }
    return {
        "common": common,
        "tasks": {
            key: {**spec, "config": {k: v for k, v in spec["config"].items() if k not in common}}
            for key, spec in tasks.items()
        },
    }


def run(engine, root, expected):
    sys.addaudithook(deny_external)
    sys.path[:0] = [str(Path.cwd()), str(Path(__file__).resolve().parent)]
    if engine == "skillopt":
        import skill

        tasks = skill.configuration()
        config = skill_config(tasks)
    else:
        import prompt

        config = prompt.configuration()
    config = json.loads(json.dumps(config))
    compare(expected, config, engine)
    if engine == "skillopt":
        return {name: skill.simulate(item, root / name) for name, item in tasks.items()}
    return prompt.simulate(config, root)


if __name__ == "__main__":
    engine, output = sys.argv[1:]
    target = Path(output)
    result = run(engine, target.parent / "runs", json.load(sys.stdin))
    target.write_text(json.dumps(result, sort_keys=True))
