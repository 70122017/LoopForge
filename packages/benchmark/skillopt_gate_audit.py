"""Fixed validation pairs only. Never choose a new parent or train a model."""

import json
import sys
from statistics import mean
from types import SimpleNamespace


def compare(pair):
    from skillopt.evaluation.gate import evaluate_gate, select_gate_score
    from skillopt_sleep.consolidate import _task_deltas

    tasks = [SimpleNamespace(id=i, tags=[]) for i in range(len(pair[0]))]
    scores = [
        [
            (task, SimpleNamespace(hard=values[0], soft=mean(values[1:])))
            for task, values in zip(tasks, data, strict=True)
        ]
        for data in pair
    ]
    (h0, s0), (h1, s1) = [
        (mean(x.hard for _, x in data), mean(x.soft for _, x in data)) for data in scores
    ]
    result = {}
    for metric in ("hard", "soft", "mixed"):
        ref = select_gate_score(h0, s0, metric, 0.5)
        gate = evaluate_gate(
            "candidate",
            h1,
            "parent",
            ref,
            "parent",
            ref,
            0,
            1,
            cand_soft=s1,
            metric=metric,
            mixed_weight=0.5,
        )
        deltas = _task_deltas(tasks, *scores, metric, 0.5)
        result[metric] = {
            "action": gate.action,
            "regressions": [d["task_id"] for d in deltas if d["status"] == "regressed"],
        }
    return result


if __name__ == "__main__":
    sys.path.insert(0, sys.argv[1])
    print(json.dumps([compare(pair) for pair in json.load(sys.stdin)]))
