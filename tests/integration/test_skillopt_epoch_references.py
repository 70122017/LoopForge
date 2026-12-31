"""Replay already graded development pairs through the pinned slow-update prompt."""

import json
import socket
import subprocess
import sys
from collections import Counter
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import patch

import pytest


def _development_pairs():
    from packages.benchmark.epoch_reflection import ARCHIVES, training_only
    from packages.evaluation.comparison import TrialKey
    from packages.evaluation.evidence import development_errors
    from packages.evaluation.iteration_grading import load_grader, observation
    from packages.optimizers.iteration_search import skillopt_trajectory

    record = training_only(next(p for p in ARCHIVES if p.name == "epoch-pairs"))
    grader = load_grader({"kind": "strict_json"})
    for task, group in record["results"].items():
        cases = record["plan"]["tasks"][task]["cases"]
        for run in group["search"].values():
            replies = {
                (r["step"], r["phase"], r["case"]): r["content"]
                for r in run["receipts"]
                if r.get("phase") in ("rollout_prev", "rollout_curr")
            }
            windows = {}
            for batch in run["trace"]["batches"]:
                step, phase = batch["round"], batch["partition"]
                if phase not in ("rollout_prev", "rollout_curr"):
                    continue
                rows = windows.setdefault(step, {}).setdefault(phase, [])
                for i, score in zip(batch["case_ids"], batch["scores"], strict=True):
                    uid = f"D{i:02d}"
                    case = cases[uid]
                    assert case["partition"] == "train"
                    answer, reference = replies.pop((step, phase, uid)), case["expected_answer"]
                    key = TrialKey(task, "development", uid, 1, phase)
                    grade = observation(key, "archive", grader, answer, reference)
                    assert grade.passed == score
                    fact = {
                        "question": case["question"],
                        "reference": reference,
                        "actual": answer,
                        "passed": grade.passed,
                        "reason": grade.reason,
                        "errors": development_errors(grade, grader.kind, None),
                        "correct_fields": sorted(grade.correct),
                    }
                    rows.append(skillopt_trajectory(i - 1, fact, "audit", "instruction"))
            assert not replies
            yield from windows.items()


def _check_requests():
    from skillopt.optimizer import slow_update
    from skillopt_defaults import Batch, BusinessEnv

    assert Path(slow_update.__file__).resolve().is_relative_to(Path.cwd())
    counts = Counter()
    for step, window in json.load(sys.stdin):
        env = BusinessEnv(None, lambda event, w=window, **kw: w[kw["partition"]], {})
        env.step = step
        refs = {row["id"]: row["reference_text"] for row in window["rollout_prev"]}
        assert len(refs) == 20
        batch = Batch(SimpleNamespace(payload=[{"id": int(i)} for i in refs], split="train"))
        paths = ["rollout_prev", "rollout_curr"]
        rows = [env.rollout(batch, "archived", path) for path in paths]
        pairs = slow_update.build_comparison_pairs(*rows, batch, *paths)
        reply = ('{"slow_update_content":"offline"}', {})
        with patch.object(slow_update, "chat_optimizer", return_value=reply) as chat:
            assert slow_update.run_slow_update("archived", *rows, batch, comparison_pairs=pairs)
        chat.assert_called_once()
        prompt = chat.call_args.kwargs["user"]
        counts["windows"] += 1
        for pair, prev, curr in zip(pairs, *rows, strict=True):
            counts[pair["category"]] += 1
            for side, row in (("prev", prev), ("curr", curr)):
                assert pair["id"] == row["id"]
                if not row["hard"]:
                    counts["wrong"] += 1
                    reason = pair[side]["fail_reason"]
                    if refs[pair["id"]] in reason and reason in prompt:
                        counts["with_reference"] += 1
    assert counts["windows"] == 6
    assert counts["persistent_fail"] == 26
    assert counts["wrong"] == counts["with_reference"] == 63, counts


def test_archived_development_references_in_official_slow_update(tmp_path):
    from packages.optimizers import skillopt_runtime

    if not skillopt_runtime.ARCHIVE.is_file():
        pytest.skip("requires pinned SkillOpt source")
    # The published wheel shares a version number with a different source tree.
    # Isolate its imports just like the real worker and send only development rows.
    source, worker = skillopt_runtime.worker_args(tmp_path, True, official=True)[-2:]
    subprocess.run(
        [sys.executable, "-I", "-B", __file__, source, str(Path(worker).parent)],
        cwd=tmp_path,
        env={"HOME": str(tmp_path)},
        input=json.dumps(list(_development_pairs())),
        text=True,
        check=True,
        timeout=60,
    )


if __name__ == "__main__":
    sys.path[:0] = sys.argv[1:]
    with patch.object(socket.socket, "connect", side_effect=AssertionError("unexpected network")):
        _check_requests()
