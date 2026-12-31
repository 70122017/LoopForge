"""Run the irreversible audit hooks only inside disposable workers."""

import subprocess
import sys
from pathlib import Path


def test_offline_execution_boundary(tmp_path):
    from packages.optimizers.skillopt_runtime import REVISION, worker_args

    worker_args(tmp_path, pinned=True)
    proc = subprocess.run(
        [
            sys.executable,
            "-I",
            "-B",
            str(Path(__file__).resolve()),
            str(tmp_path / f"SkillOpt-{REVISION}"),
        ],
        cwd=tmp_path,
        check=False,
        env={"HOME": str(tmp_path), "API_KEY": "dummy", "PYTHONPATH": "dummy"},
        capture_output=True,
        text=True,
        timeout=60,
    )
    assert proc.returncode == 0, proc.stderr


def _worker():
    import asyncio
    import socket
    from itertools import combinations
    from unittest.mock import patch

    from openpyxl import load_workbook
    from skillopt.envs.spreadsheetbench import codegen_agent, executor, rollout

    from packages.benchmark import spreadsheet_sandbox as sandbox
    from packages.benchmark.spreadsheet_cases import (
        COUNT_RULE,
        DAMAGE_RULE,
        SUM_RULE,
        build_cases,
        solver,
    )

    base = Path.cwd()
    task = build_cases(base)["train"][0]
    source = next((base / task["spreadsheet_path"]).glob("2_*_input.xlsx"))
    out = base / "predictions/output.xlsx"
    sandbox.install()
    launched = []

    def observe(event, args):
        if event == "subprocess.Popen":
            _, argv, cwd, env = args
            assert "-I" in argv and "API_KEY" not in env and "PYTHONPATH" not in env
            assert Path(cwd) != base and Path(cwd) == Path(env["HOME"])
            assert [p.name for p in Path(cwd).iterdir()] == ["input.xlsx"]
            assert (Path(cwd) / "input.xlsx").read_bytes() == source.read_bytes()
            assert str(source) not in repr(argv)
            launched.append(cwd)

    sys.addaudithook(observe)
    asyncio.run(asyncio.sleep(0))
    for operation in (socket.socket, lambda: subprocess.run([sys.executable, "-V"], check=False)):
        try:
            operation()
        except PermissionError:
            pass
        else:
            raise AssertionError("unexpected external I/O allowed")
    for module in (rollout, codegen_agent, executor):
        ok, err = module.run_generated_code(solver("") + "\npass", str(source), str(out))
        assert not ok and "untrusted" in err and not launched
    rules = SUM_RULE, COUNT_RULE, DAMAGE_RULE
    for n in range(4):
        for skill in combinations(rules, n):
            script = "\n" + solver(" ".join(skill)) + "\n"
            ok, err = rollout.run_generated_code(script, str(source), str(out))
            assert ok, err
            assert (load_workbook(out).active["A1"].value == "Updated") == (DAMAGE_RULE in skill)
    assert len(launched) == 8 and all(not Path(path).exists() for path in launched)
    out.unlink()
    execute = codegen_agent.run_generated_code
    ok, err = execute(sandbox.FAIL_SCRIPT, str(source), str(out))
    assert not ok and "ValueError: offline execution failure" in err and not out.exists()
    ok, err = execute(solver(""), str(source), str(out), timeout=0.00001)
    assert not ok and "timeout after" in err and not out.exists()
    # Preserve upstream's no-product check even when the child exits successfully.
    with patch("subprocess.run", return_value=subprocess.CompletedProcess([], 0)):
        ok, err = execute(solver(""), str(source), str(out))
    assert not ok and err == "output file was not created" and not out.exists()


def test_child_rejects_network_and_process_events(tmp_path):
    from packages.benchmark.spreadsheet_sandbox import _CHILD

    probe = tmp_path / "probe.py"
    probe.write_text("""
import sys
for event in ("socket.connect", "subprocess.Popen", "os.exec", "os.system"):
    try:
        sys.audit(event)
    except PermissionError:
        continue
    raise AssertionError(event)
""")
    subprocess.run(
        [sys.executable, "-I", "-B", "-c", _CHILD, str(probe)],
        cwd=tmp_path,
        env={"HOME": str(tmp_path)},
        check=True,
    )


if __name__ == "__main__":
    sys.path[:0] = [sys.argv[1], str(Path(__file__).resolve().parents[2])]
    _worker()
