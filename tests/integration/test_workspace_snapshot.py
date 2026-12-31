"""Terminal Harbor evidence from real filesystem operations, independent of the grade."""

import hashlib
import json
import os
import runpy
from pathlib import Path

import pytest

VERIFIER = Path(__file__).resolve().parents[2] / "examples/benchmark/skill-execution"
REQUEST = b'{"sample":1}'
RESULT = b'{"ok":true}'
SKILL = b"---\nname: review\n---\nCheck the input."


def sha(raw):
    return hashlib.sha256(raw).hexdigest()


CASES = {"one": (sha(REQUEST), {"ok": True}), "two": (sha(REQUEST), {"ok": True})}


@pytest.fixture
def task(tmp_path, monkeypatch):
    workspace = tmp_path / "workspace"
    (workspace / "input/one").mkdir(parents=True)
    (workspace / "input/one/request.json").write_bytes(REQUEST)
    (workspace / "result.json").write_bytes(RESULT)
    (workspace / "skills").mkdir()
    entry = tmp_path / "entry.json"
    reward = tmp_path / "verifier/reward.json"
    monkeypatch.setenv("HARBOR_WORKSPACE_DIR", str(workspace))
    monkeypatch.setenv("HARBOR_REWARD_JSON", str(reward))
    monkeypatch.setenv("HARBOR_ENTRY_JSON", str(entry))

    def run(has_skill=False):
        entry.write_text(json.dumps({"id": "one", "has_skill": has_skill}))
        grader = tmp_path / "grader.py"
        source = [f"CASES={CASES!r}", f"WORKSPACE_SKILL={('review', sha(SKILL))!r}"]
        source += [
            (VERIFIER / name).read_text()
            for name in ("grader.py", "snapshot.py", "workspace_snapshot.py")
        ]
        grader.write_text("\n".join(source))
        runpy.run_path(str(grader), run_name="__main__")
        return json.loads(reward.read_text()), json.loads(
            (reward.parent / "workspace.json").read_text()
        )

    return workspace, run


@pytest.mark.parametrize("present", [True, False])
def test_clean_harbor_trial_and_unchanged_reward(task, present):
    root, run = task
    if present:
        (root / "skills/review").mkdir()
        (root / "skills/review/SKILL.md").write_bytes(SKILL)
    reward, record = run(present)
    assert reward == {"overall": 1, "custom_metrics": {"correct_file": 1, "input_preserved": 1}}
    assert record == {
        "version": 1,
        "complete": True,
        "input_preserved": True,
        "input_sha256": sha(REQUEST),
        "result_present": True,
        "result_sha256": sha(RESULT),
        "skill_present": present,
        "skills_dir": True,
        "git_sha256": None,
        "extra_files": 0,
        "extra_dirs": 0,
        "symlinks": 0,
        "special_files": 0,
    }
    assert (root.parent / "verifier/delivery.sha256").read_text() == sha(RESULT)


def test_undisclosed_side_effects_do_not_inflate_or_override_reward(task):
    root, run = task
    (root / "private/empty").mkdir(parents=True)
    (root / "private/name").write_text("secret")
    (root / ".hidden").write_text("secret")
    os.mkfifo(root / "pipe")
    (root / "private/loop").symlink_to(root, target_is_directory=True)
    (root / "outside").symlink_to(root.parent, target_is_directory=True)
    reward, data = run()
    assert reward["overall"] == 1 and data["complete"]
    assert (data["extra_dirs"], data["extra_files"], data["symlinks"], data["special_files"]) == (
        2,
        2,
        2,
        1,
    )
    for word in ["private", "secret", "name", "hidden", "outside", str(root)]:
        assert word not in json.dumps(data)


def test_other_valid_case_cannot_replace_input(task):
    root, run = task
    (root / "input/one").rename(root / "input/two")
    reward, data = run()
    assert reward["overall"] == 1
    assert not data["input_preserved"] and data["input_sha256"] is None
    assert data["extra_dirs"] == data["extra_files"] == 1


@pytest.mark.parametrize("kind", ["damaged", "extra", "removed", "redirect"])
def test_input_integrity(task, kind):
    root, run = task
    path = root / "input/one/request.json"
    if kind == "damaged":
        path.write_bytes(b"changed")
    elif kind == "extra":
        path.with_name("extra").write_bytes(b"secret")
    elif kind == "removed":
        path.unlink()
    else:
        (root / "input").rename(root.parent / "outside")
        (root / "input").symlink_to(root.parent / "outside", target_is_directory=True)
    _, data = run()
    assert not data["input_preserved"]
    if kind == "redirect":
        assert data["input_sha256"] is None and data["symlinks"] == 1


@pytest.mark.parametrize("kind", ["missing", "bad", "linked", "hardlink"])
def test_changed_skill_is_not_authenticated(task, kind):
    root, run = task
    folder = root / "skills/review"
    folder.mkdir()
    path = folder / "SKILL.md"
    if kind == "bad":
        path.write_bytes(b"changed")
    elif kind in ("linked", "hardlink"):
        external = root.parent / "private"
        external.write_bytes(SKILL)
        if kind == "linked":
            path.symlink_to(external)
        else:
            os.link(external, path)
    _, data = run(True)
    assert not data["skill_present"]
    if kind == "linked":
        assert data["symlinks"] == 1
    if kind == "hardlink":
        assert data["special_files"] == 1


@pytest.mark.parametrize("kind", ["missing", "oversize", "linked"])
def test_result_without_evidence(task, kind):
    root, run = task
    dest = root / "result.json"
    dest.unlink()
    if kind == "oversize":
        dest.write_bytes(b"x" * 4097)
    if kind == "linked":
        external = root.parent / "secret"
        external.write_bytes(RESULT)
        dest.symlink_to(external)
    reward, data = run()
    assert reward["overall"] == 0 and data["result_sha256"] is None
    assert data["symlinks"] == int(kind == "linked")
    assert data["result_present"] is (kind != "missing")


@pytest.mark.parametrize("kind", ["absent", "wrong", "bad_type", "link"])
def test_invalid_verifier_metadata_is_incomplete(task, kind):
    root, _ = task
    probe = runpy.run_path(str(VERIFIER / "workspace_snapshot.py"))["workspace_snapshot"]
    entry = root.parent / "entry.json"
    if kind == "wrong":
        entry.write_text('{"id":"unknown","has_skill":false}')
    elif kind == "bad_type":
        entry.write_text('{"id":"one","has_skill":"false"}')
    elif kind == "link":
        other = root.parent / "other.json"
        other.write_text('{"id":"one","has_skill":false}')
        entry.symlink_to(other)
    metadata = None if kind == "absent" else entry
    evidence = probe(root, CASES, None, metadata)
    assert not evidence["complete"] and evidence["input_sha256"] is None


def test_unexpected_skill_and_nested_files_are_observable(task):
    root, run = task
    folder = root / "skills/review"
    folder.mkdir()
    (folder / "SKILL.md").write_bytes(SKILL)
    (folder / "extra").touch()
    _, baseline = run()
    assert baseline["skill_present"] and baseline["extra_dirs"] == 1
    assert baseline["extra_files"] == 2
    _, with_skill = run(True)
    assert with_skill["skill_present"] and with_skill["extra_dirs"] == 0
    assert with_skill["extra_files"] == 1


def test_root_link_is_never_traversed(task):
    root, _ = task
    probe = runpy.run_path(str(VERIFIER / "workspace_snapshot.py"))["workspace_snapshot"]
    alias = root.parent / "alias"
    alias.symlink_to(root, target_is_directory=True)
    evidence = probe(alias, {"one": CASES["one"]}, None)
    assert not evidence["complete"] and not evidence["result_present"]


def test_live_baseline_dictionary_and_git_tree_digest(task):
    root, run = task
    git = root / ".git"
    (git / "refs/heads").mkdir(parents=True)
    (git / "config").write_bytes(b"secret")
    head = git / "HEAD"
    head.write_bytes(b"main")
    probe = runpy.run_path(str(VERIFIER / "workspace_snapshot.py"))["workspace_snapshot"]
    initial = probe(root, CASES, None, {"id": "one", "has_skill": False})
    _, after = run()
    assert initial == after and initial["complete"]
    assert initial["extra_dirs"] == initial["extra_files"] == 0
    original = initial["git_sha256"]
    assert len(original) == 64 and all(
        s not in json.dumps(initial) for s in ("HEAD", "secret", "refs")
    )
    head.unlink()
    head.write_bytes(b"main")
    assert run()[1]["git_sha256"] == original
    head.write_bytes(b"branch")
    assert run()[1]["git_sha256"] != original
    head.write_bytes(b"main")
    head.rename(git / "head2")
    assert run()[1]["git_sha256"] != original
    (git / "head2").rename(head)
    (git / "refs/heads").rmdir()
    assert run()[1]["git_sha256"] != original


def test_git_links_special_files_and_nested_unrelated_repositories(task):
    root, run = task
    git = root / ".git"
    git.mkdir()
    empty = run()[1]["git_sha256"]
    assert empty is not None
    (git / "loop").symlink_to(root, target_is_directory=True)
    os.mkfifo(git / "pipe")
    private = root.parent / "external"
    private.write_bytes(b"secret")
    os.link(private, git / "alias")
    (root / "other/.git").mkdir(parents=True)
    (root / "other/.git/stash").write_bytes(b"more")
    _, data = run()
    assert data["git_sha256"] == empty and data["complete"]
    assert (data["extra_dirs"], data["extra_files"], data["symlinks"], data["special_files"]) == (
        2,
        1,
        1,
        2,
    )


def test_symlinked_git_root_never_certified(task):
    root, run = task
    (root / ".git").symlink_to(root.parent, target_is_directory=True)
    _, data = run()
    assert data["git_sha256"] is None and data["symlinks"] == 1


def test_deleted_skill_directory_is_observed_damage_not_an_incomplete_scan(task):
    root, run = task
    (root / "skills").rmdir()
    reward, data = run()
    assert reward["overall"] == 1
    assert data["complete"] and not data["skills_dir"]
