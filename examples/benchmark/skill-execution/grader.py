"""SkillEvaluator custom_only verifier. CASES is injected into the verifier only."""

import hashlib
import json
import os
from pathlib import Path


def unique(pairs):
    if len(dict(pairs)) != len(pairs):
        raise ValueError("duplicate key")
    return dict(pairs)


def verify(root, cases):
    intact = correct = False
    expected = {}
    actual = {}
    try:
        base = root / "input"
        (folder,) = base.iterdir()
        (src,) = folder.iterdir()
        checksum, expected = cases[folder.name]
        intact = (
            not any(x.is_symlink() for x in (base, folder, src))
            and src.name == "request.json"
            and src.is_file()
            and src.stat().st_size <= 16384
            and hashlib.sha256(src.read_bytes()).hexdigest() == checksum
        )
        dest = root / "result.json"
        if dest.is_symlink() or not dest.is_file() or dest.stat().st_size > 4096:
            raise ValueError
        obj = json.loads(dest.read_text(encoding="utf-8"), object_pairs_hook=unique)
        if isinstance(obj, dict):
            actual = obj
        correct = actual.keys() == expected.keys() and all(
            type(actual[k]) is type(v) and actual[k] == v for k, v in expected.items()
        )
    except (OSError, ValueError, KeyError, RecursionError):
        pass
    return {
        "overall": int(correct and intact),
        "custom_metrics": {"correct_file": int(correct), "input_preserved": int(intact)},
    }


if __name__ == "__main__":
    reward = verify(Path(os.getenv("HARBOR_WORKSPACE_DIR", "/workspace")), CASES)  # noqa: F821
    out = Path(os.getenv("HARBOR_REWARD_JSON", "/logs/verifier/reward.json"))
    out.parent.mkdir(parents=True, exist_ok=True)
    out.write_text(json.dumps(reward))
    out.with_suffix(".txt").write_text(str(reward["overall"]))
