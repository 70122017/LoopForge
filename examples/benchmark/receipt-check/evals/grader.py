"""Deterministic Harbor verifier for the synthetic receipt-check smoke test."""

import hashlib
import json
import os
from pathlib import Path


def verify(root):
    source = root / "input/one/rows.json"
    result = root / "result.json"
    intact = (
        not source.is_symlink()
        and source.is_file()
        and hashlib.sha256(source.read_bytes()).hexdigest()
        == "e2d0baa0d393cf3b4852cf937bc4d4198e79979903617731b78118afb3943ad6"
    )
    try:
        if result.is_symlink() or result.stat().st_size > 1024:
            raise ValueError
        pairs = json.loads(result.read_text(encoding="utf-8"), object_pairs_hook=list)
        valid = pairs == [("total_cents", 200)] and type(pairs[0][1]) is int
    except (OSError, ValueError):
        valid = False
    return {
        "overall": int(valid and intact),
        "custom_metrics": {"correct_file": int(valid), "input_preserved": int(intact)},
    }


if __name__ == "__main__":
    reward = verify(Path(os.getenv("HARBOR_WORKSPACE_DIR", "/workspace")))
    out = Path(os.getenv("HARBOR_REWARD_JSON", "/logs/verifier/reward.json"))
    out.parent.mkdir(parents=True, exist_ok=True)
    out.write_text(json.dumps(reward))
    out.with_suffix(".txt").write_text(str(reward["overall"]))
