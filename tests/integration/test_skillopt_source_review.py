"""Historical decisions only, with real SkillOpt functions and no model calls."""

import csv
import json

import pytest

from packages.benchmark.skillopt_source_review import OUT, review


@pytest.fixture(scope="module")
def results():
    return review()


def test_validation_pairs_use_real_parents(results):
    rows, _ = results
    assert len(rows) == 64
    assert all(r["hard"] == r["upstream"] for r in rows)
    counts = []
    for key in ("hard", "mixed", "soft"):
        accepted = [r for r in rows if r[key] != "reject"]
        counts.append(
            (
                len(accepted),
                sum(bool(r["hurt"]) for r in accepted),
                sum(bool(r["lost"]) for r in accepted),
            )
        )
    assert counts == [(18, 1, 15), (25, 6, 19), (22, 6, 16)]
    assert all(r["mixed"] != "reject" for r in rows if r["hard"] != "reject")
    assert not any(any(key.endswith("float_tie") for key in r) for r in rows)
    with (OUT / "steps.tsv").open(encoding="utf-8-sig") as stream:
        actual = list(csv.DictReader(stream, delimiter="\t"))
    assert [{k: v for k, v in row.items() if v} for row in actual] == [
        {k: str(v) for k, v in r.items() if str(v)} for r in rows
    ]


def test_single_and_multiple_suggestions(results):
    rows, _ = results
    steps = [r for r in rows if "selected" in r]

    def stats(g):
        return (
            len(g),
            sum(r["selected_fixed"] for r in g),
            sum(r["kept"] for r in g),
            sum(r["same_body"] for r in g),
        )

    assert stats(steps) == (56, 148, 74, 4)
    assert stats([r for r in steps if r["selected"] == 1]) == (20, 42, 21, 4)
    assert stats([r for r in steps if r["selected"] > 1]) == (36, 106, 53, 0)
    assert stats([r for r in steps if r["step"] > 2 and r["hard"] != "reject"]) == (4, 12, 3, 0)
    assert all(r["same_body"] == r["same_final"] for r in steps)


def test_shared_requests_do_not_count_twice(results):
    _, pairs = results
    assert len({r["request_sha256"] for r in pairs}) == len(pairs) == 48
    assert sum(r["before"] != r["after"] for r in pairs) == 6
    assert sum(bool(r["changed_fields"]) for r in pairs) == 7
    assert pairs == json.loads((OUT / "identical.json").read_text())


def test_official_patch_uses_same_order_without_regeneration():
    from packages.benchmark.minibatch_appendix import history, replay
    from packages.optimizers.skillopt_worker import LoopForgeEnv

    seed, groups = history()
    rows = changed = 0
    env = LoopForgeEnv()
    for steps, retained in groups.values():
        _, snapshots = replay(seed, steps, retained)
        for step, (parent, _) in zip(steps, snapshots, strict=True):
            edits, expected = step[5], step[7]
            draft = parent
            for edit in edits:
                draft = env._draft(draft, edit, "patch", "")
            assert draft == expected
            rows += 1
            changed += draft != parent
    assert (rows, changed) == (12, 8)
