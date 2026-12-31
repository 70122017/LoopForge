"""Exercise the Codex development comparison without network, credentials or a CLI."""

import pytest

from packages.evaluation.skill_bundle import encode, parse
from scripts import codex_development as dev


@pytest.fixture(autouse=True)
def no_cli(monkeypatch):
    def forbidden(*args, **kwargs):
        pytest.fail("unexpected live Codex call")

    monkeypatch.setattr(dev.probe, "answer", forbidden)


def test_only_eight_development_rows(tmp_path):
    for name in ("SKILL.md", "families.json"):
        (tmp_path / name).write_bytes((dev.probe.PACK / name).read_bytes())
    with (dev.probe.PACK / "dataset.jsonl").open() as f:
        sample = "".join(next(f) for _ in dev.CASES)
    (tmp_path / "dataset.jsonl").write_text(sample + "do not read beyond d08\n")
    bundle = dev.prepare(tmp_path)
    assert list(bundle.items) == list(dev.CASES)
    (tmp_path / "families.json").write_text('{"凌星计时":"validation","星震测光":"train"}')
    with pytest.raises(ValueError, match="development only"):
        dev.prepare(tmp_path)


def reply(identity, result):
    return {
        **identity,
        "status": "completed",
        "answer": result,
        "thread_sha256": dev.probe.digest(str(identity["turn"])),
        "usage": {"input_tokens": 10, "cached_input_tokens": 7, "output_tokens": 2},
    }


def test_development_repair_and_harm_use_paired_answers():
    bundle = dev.prepare()
    old_prompts, _ = dev.probe.prepare()
    original = bundle.skill.split("\n---\n", 1)[1].strip()
    draft = original + "\n模拟修订"
    calls = []

    def mock(identity, prompt):
        uid, n = identity["case"], identity["turn"]
        assert "deepseek" not in prompt.lower()
        assert "/Users/" not in prompt
        if n == 9:
            assert sorted(calls) == list(range(1, 9))
            assert uid is None and identity["stage"] == "edit"
            evidence = parse(prompt.removeprefix(dev.PREFIX + dev.DIRECT_EDITOR + "\n"))
            assert evidence["parent"] == original and evidence["history"] == []
            assert [r["id"] for r in evidence["development"]] == list(dev.CASES)
            assert [r["id"] for r in evidence["development"] if not r["passed"]] == ["d02"]
            text = encode({"prompt": draft, "reasoning": "mock"})
        else:
            assert (9 in calls) == (n > 9)
            if uid in old_prompts and n < 9:
                assert prompt == old_prompts[uid]
            assert ("模拟修订" in prompt) == (n > 9)
            assert bundle.items[uid].input["观测参数"] in prompt
            assert all(bundle.reference(row) not in prompt for row in bundle.items.values())
            text = "{}" if n in (2, 10) else bundle.reference(bundle.items[uid])
        calls.append(n)
        return reply(identity, text)

    result = dev.execute(bundle, mock)
    assert sorted(calls) == list(range(1, 18))
    assert result["fixed"] == ["d02"] and result["harmed"] == ["d01"]
    assert result["change"]["net"] == 0 and result["change"]["comparable"] == 8
    assert result["change"]["critical_losses"] == [
        {"case": "d01", "repeat": 1, "fields": ["开顶", "曝光帧"]}
    ]
    assert result["usage"] == {"input_tokens": 170, "cached_input_tokens": 119, "output_tokens": 34}
    assert [r["partition"] for r in result["batches"]] == ["development"] * 2


def test_same_text_is_actually_repeated_and_session_reuse_is_detected():
    bundle = dev.prepare()

    def mock(identity, prompt):
        text = (
            encode({"prompt": bundle.skill.split("\n---\n", 1)[1]})
            if identity["turn"] == 9
            else "{}"
        )
        return reply(identity, text)

    report = dev.execute(bundle, mock)
    assert report["same_body"] and not any(
        t["reused"] for b in report["batches"] for t in b["trials"]
    )
    with pytest.raises(ValueError, match="reused thread"):
        dev.execute(bundle, lambda i, p: {**mock(i, p), "thread_sha256": "duplicate"})


def test_prevent_incomplete_evidence_and_double_launch(tmp_path):
    bundle = dev.prepare()
    with pytest.raises(ValueError, match="incomplete"):
        dev.execute(bundle, lambda i, p: {**i, "status": "stopped"})
    with pytest.raises(FileExistsError):
        dev.run(bundle, tmp_path)


def test_replay_subscription_run_offline():
    bundle = dev.prepare()
    root = dev.probe.ROOT / "docs/checkpoints/2026-12-30/codex-development-01"
    saved = parse((root / "report.json").read_text())
    turns = saved["turns"]
    assert len(turns) == 17
    assert len({turn["thread_sha256"] for turn in turns}) == 17
    for turn in turns:
        usage = turn["usage"]
        assert 0 <= usage["cached_input_tokens"] <= usage["input_tokens"]
        assert usage["output_tokens"] > 0

    def replay(identity, prompt):
        row = turns[identity["turn"] - 1]
        assert row["prompt_sha256"] == dev.probe.digest(prompt)
        return row

    actual = dev.execute(bundle, replay)
    # Preserve the original invocation seal even after future non-functional refactors.
    for report in (actual, saved):
        assert len(report["plan"].pop("source_sha")) == 64
    assert actual == saved
    body = (root / "SKILL.md").read_text().split("\n---\n", 1)[1].strip()
    assert body == actual["revised"]
