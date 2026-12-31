"""Run the existing Tier 3 worker in its own interpreter. No model credential here."""

import json
import sys
from importlib.metadata import version
from pathlib import Path
from types import SimpleNamespace

from scripts import skill_runtime as runtime
from scripts.probe_nvidia_local import local_env


def main():
    spec = json.load(sys.stdin)
    if version("skillevaluator") != "1.5.0" or version("harbor") != "0.27.0":
        raise RuntimeError("sandbox_unavailable")
    root = Path(spec["root"])
    if spec["agent"] == "pi":
        from scripts.pi_eval import launch

        launch(
            root,
            root / spec["label"],
            spec["name"],
            spec["count"],
            spec["repeats"],
            spec["token"],
            spec["port"],
            spec["baseline"],
            root / "sandbox.log",
        )
        return
    if spec["agent"] != "opencode":
        raise ValueError("unknown agent")
    env = local_env(root, SimpleNamespace(token=spec["token"], server_port=spec["port"]))
    runtime.evaluate(
        root / spec["label"],
        env,
        spec["name"],
        spec["label"],
        root / "sandbox.log",
        spec["repeats"],
        spec["count"],
        baseline=spec["baseline"],
    )


if __name__ == "__main__":
    main()
