"""Run only the finite SpreadsheetBench offline fixtures in disposable workers.

The Python audit hook is a tripwire for accidental I/O, not a security boundary
for arbitrary generated code. Never use this runner with a live model.
"""

import os
import re
import shutil
import socket
import subprocess
import sys
import tempfile
import threading
from itertools import combinations
from pathlib import Path
from types import SimpleNamespace

UNCHANGED_SCRIPT = "from shutil import copyfile\ncopyfile(INPUT_PATH, OUTPUT_PATH)"
FAIL_SCRIPT = "raise ValueError('offline execution failure')"
_permit = threading.local()
_BLOCKED = (
    "socket.",
    "subprocess.",
    "os.spawn",
    "os.posix_spawn",
    "os.fork",
    "os.exec",
    "os.system",
    "os.startfile",
)

_CHILD = f"""
import runpy, sys
def guard(event, args):
    if event.startswith({_BLOCKED!r}):
        raise PermissionError(event)
sys.addaudithook(guard)
runpy.run_path(sys.argv[1], run_name="__main__")
"""


def _guard(event, args):
    if event == "subprocess.Popen" and args == getattr(_permit, "launch", None):
        _permit.launch = None
        return
    # The worker's asyncio loop creates a local socketpair for wakeups.
    if event == "socket.__new__" and args[1] == socket.AF_UNIX:
        return
    if event.startswith(_BLOCKED):
        raise PermissionError("External I/O disabled in offline SpreadsheetBench")


def _launch(argv, *, env, **kwargs):
    """Adapt only the pinned executor's process launch, leaving its checks intact."""
    cwd = env["HOME"]
    if not cwd or getattr(_permit, "root", None) != cwd:
        raise PermissionError("Expected an approved SpreadsheetBench fixture")
    clean = {"HOME": cwd, "TMPDIR": cwd, "PATH": os.defpath}
    command = [sys.executable, "-I", "-B", "-c", _CHILD, argv[1]]
    _permit.launch = (sys.executable, command, cwd, clean)
    try:
        return subprocess.run(
            command, cwd=cwd, env=clean, stdin=subprocess.DEVNULL, check=False, **kwargs
        )
    finally:
        _permit.launch = None


def install(*, public_train=False):
    """Install once in a short-lived process with the pinned SkillOpt on sys.path."""
    from skillopt.envs.spreadsheetbench import codegen_agent, executor, rollout

    from packages.benchmark.spreadsheet_cases import COUNT_RULE, DAMAGE_RULE, SUM_RULE, solver

    rules = (COUNT_RULE, DAMAGE_RULE, SUM_RULE)
    allowed = {
        solver(" ".join(skill)).strip()
        for n in range(len(rules) + 1)
        for skill in combinations(rules, n)
    }
    if public_train:
        from packages.benchmark.spreadsheet_examples import EXAMPLES

        allowed = {entry[3] for entry in EXAMPLES.values()}
    allowed.update((FAIL_SCRIPT, UNCHANGED_SCRIPT))
    upstream = executor.run_generated_code

    def execute(code, input_path, output_path, timeout=120):
        script = code.strip()
        if script not in allowed:
            return False, "untrusted offline script"
        with tempfile.TemporaryDirectory(prefix="loopforge-sheet-") as root:
            source = Path(root) / "input.xlsx"
            result = Path(root) / "output.xlsx"
            shutil.copyfile(input_path, source)
            _permit.root = root
            try:
                status = upstream(script, str(source), str(result), timeout=timeout)
            finally:
                _permit.root = None
            if status[0]:
                Path(output_path).parent.mkdir(parents=True, exist_ok=True)
                shutil.copyfile(result, output_path)
            # Tracebacks otherwise inject a different absolute scratch path into
            # each arm's retry, reflection and longitudinal requests.
            return status[0], re.sub(r'File "[^"]*[/\\]runner\.py"', 'File "runner.py"', status[1])

    sys.addaudithook(_guard)
    # The executor imports the subprocess module. Keep its transport local to
    # that module and intercept both already-bound aliases in the rollout path.
    executor.subprocess = SimpleNamespace(run=_launch, TimeoutExpired=subprocess.TimeoutExpired)
    for module in (executor, codegen_agent, rollout):
        module.run_generated_code = execute
