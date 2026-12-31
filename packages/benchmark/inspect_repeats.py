"""Isolated Inspect AI reducer. Input contains only binary vectors in epoch order."""

import json
import sys
from importlib.metadata import version


def reduce(samples):
    from inspect_ai import Epochs
    from inspect_ai.scorer import Score, mean_score

    if version("inspect-ai") != "0.3.298":
        raise RuntimeError("Expected inspect-ai==0.3.298")
    epochs = Epochs(len(samples[0]), reducer=mean_score())
    means = []
    for attempts in samples:
        if len(attempts) != epochs.epochs or epochs.epochs < 2:
            raise ValueError("Incomplete epochs")
        scores = [Score(value={str(i): float(x) for i, x in enumerate(row)}) for row in attempts]
        result = epochs.reducer[0](scores)
        means.append([result.value[str(i)] for i in range(len(attempts[0]))])
    return {"inspect_ai": version("inspect-ai"), "epochs": epochs.epochs, "means": means}


if __name__ == "__main__":
    print(json.dumps(reduce(json.load(sys.stdin)), allow_nan=False))
