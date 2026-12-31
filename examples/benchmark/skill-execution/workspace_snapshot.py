"""Optional verifier-only inventory of one local SkillEvaluator file task."""

import hashlib
import json
import os
import stat
from pathlib import Path


def _workspace_digest(directory, name, limit=None):
    # Open only expected files via a pinned directory. Never read an extra file.
    flags = os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK
    with os.fdopen(os.open(name, flags, dir_fd=directory), "rb") as stream:
        info = os.fstat(stream.fileno())
        if not stat.S_ISREG(info.st_mode) or info.st_nlink != 1:
            raise ValueError("unstable workspace file")
        if limit is not None and info.st_size > limit:
            return None
        # The local Harbor verifier may use macOS system Python (pre-3.11).
        digest = hashlib.sha256()
        for block in iter(lambda: stream.read(65536), b""):
            digest.update(block)
        return digest.hexdigest()


def workspace_snapshot(root, cases, skill, entry_path=None):
    """Use Harbor's verifier-side entry identity rather than trusting agent-controlled paths."""
    data = {
        "version": 1,
        "complete": False,
        "input_preserved": False,
        "input_sha256": None,
        "result_present": False,
        "result_sha256": None,
        "skill_present": False,
        "skills_dir": False,
        "git_sha256": None,
        "extra_files": 0,
        "extra_dirs": 0,
        "symlinks": 0,
        "special_files": 0,
    }
    input_clean = True
    directory_flags = os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW
    # The local OpenCode wrapper initializes Git before the first action.
    # NUL delimiters separate raw path bytes and digests without logging names.
    git = hashlib.sha256()

    def visit(directory, prefix):
        nonlocal input_clean
        for name in sorted(os.listdir(directory), key=os.fsencode):
            path = (*prefix, name)
            info = os.stat(name, dir_fd=directory, follow_symlinks=False)
            if path == ("result.json",):
                data["result_present"] = True
            if stat.S_ISLNK(info.st_mode):
                data["symlinks"] += 1
            elif stat.S_ISDIR(info.st_mode):
                if path == ("skills",):
                    data["skills_dir"] = True
                if path[0] == ".git":
                    git.update(b"D\0" + os.fsencode("/".join(path)) + b"\0")
                child = os.open(name, directory_flags, dir_fd=directory)
                try:
                    visit(child, path)
                finally:
                    os.close(child)
                if path[0] == ".git":
                    if len(path) == 1:
                        data["git_sha256"] = git.hexdigest()
                    continue
                if path in expected_dirs:
                    continue
                data["extra_dirs"] += 1
            elif not stat.S_ISREG(info.st_mode) or info.st_nlink != 1:
                data["special_files"] += 1
            elif prefix and prefix[0] == ".git":
                git.update(b"F\0" + os.fsencode("/".join(path)) + b"\0")
                git.update(_workspace_digest(directory, name).encode("ascii") + b"\0")
                continue
            elif path == ("input", uid, "request.json"):
                data["input_sha256"] = _workspace_digest(directory, name, 16384)
                continue
            elif path == ("result.json",):
                data["result_sha256"] = _workspace_digest(directory, name, 4096)
                continue
            elif skill and path == ("skills", skill[0], "SKILL.md"):
                data["skill_present"] = _workspace_digest(directory, name) == skill[1]
                if has_skill and data["skill_present"]:
                    continue
                data["extra_files"] += 1
            else:
                data["extra_files"] += 1
            if path[0] == "input":
                input_clean = False

    try:
        if entry_path is not None:
            if isinstance(entry_path, dict):
                entry = entry_path
            else:
                # This descriptor belongs to the verifier and is outside the workspace.
                with os.fdopen(os.open(entry_path, os.O_RDONLY | os.O_NOFOLLOW), "rb") as stream:
                    entry = json.load(stream)
            uid = entry["id"]
            has_skill = entry["has_skill"]
            if type(has_skill) is not bool:
                raise ValueError("invalid task metadata")
        else:
            # Standalone replay without Harbor is unambiguous only for one case.
            (uid,) = cases
            has_skill = bool(skill)
        expected, _ = cases[uid]
        expected_dirs = {("input",), ("input", uid), ("skills",)}
        if skill and has_skill:
            expected_dirs.add(("skills", skill[0]))
        base = os.open(root, directory_flags)
        try:
            visit(base, ())
        finally:
            os.close(base)
        data["input_preserved"] = input_clean and data["input_sha256"] == expected
        data["complete"] = True
    except (OSError, KeyError, TypeError, ValueError, RecursionError):
        # An incomplete inventory can never certify an absence of side effects.
        pass
    return data


if __name__ == "__main__":
    inventory = workspace_snapshot(
        Path(os.getenv("HARBOR_WORKSPACE_DIR", "/workspace")),
        CASES,  # noqa: F821
        globals().get("WORKSPACE_SKILL"),
        os.getenv("HARBOR_ENTRY_JSON"),
    )
    report = Path(os.getenv("HARBOR_REWARD_JSON", "/logs/verifier/reward.json")).with_name(
        "workspace.json"
    )
    report.write_text(json.dumps(inventory))
