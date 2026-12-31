"""Isolate upstream SkillOpt training from the API process and its credentials."""

import asyncio
import hashlib
import io
import json
import sys
from pathlib import Path
from tempfile import TemporaryDirectory
from zipfile import ZipFile

REVISION = "0d4e5f17496734c742b051846c01a6df37c394f4"
SHA256 = "15533f090c541aa37aee47a093a8ede3a9f693f6a53693139cec14c8073026db"
ARCHIVE = Path(__file__).resolve().parents[2] / "vendor-pkgs" / f"skillopt-{REVISION}.zip"
DEFAULTS = Path(__file__).resolve().parents[1] / "benchmark/native_reproduction/skillopt.json"


RECIPE = (
    "num_epochs",
    "batch_size",
    "accumulation",
    "train_size",
    "steps_per_epoch",
    "seed",
    "minibatch_size",
    "merge_batch_size",
    "analyst_workers",
    "edit_budget",
    "min_edit_budget",
    "lr_control_mode",
    "lr_scheduler",
    "skill_update_mode",
    "use_gate",
    "use_slow_update",
    "slow_update_gate_with_selection",
    "slow_update_samples",
    "use_meta_skill",
    "use_skill_aware_reflection",
    "failure_only",
    "eval_test",
)


def defaults():
    """The same checked-in common defaults used by the six upstream recipe checks."""
    snapshot = json.loads(DEFAULTS.read_text(encoding="utf-8"))
    if snapshot["source"] != {"revision": REVISION, "sha256": SHA256}:
        raise ValueError("SkillOpt 配置基线与固定版本不符")
    return snapshot["config"]["common"]


def source_bytes():
    if not ARCHIVE.is_file():
        raise ValueError(f"缺少固定版本 SkillOpt 源码包 {ARCHIVE.name}，请按 README 安装")
    raw = ARCHIVE.read_bytes()
    if hashlib.sha256(raw).hexdigest() != SHA256:
        raise ValueError("SkillOpt 源码包校验失败，未启动训练")
    return raw


def worker_args(root, pinned, *, official=False):
    worker = str(Path(__file__).with_name("skillopt_worker.py"))
    if not pinned:
        return [worker]
    # Both builds advertise 0.2.0. Use only the verified package, with its own
    # Markdown resources. Keep python -I and never inherit PYTHONPATH.
    prefix = f"SkillOpt-{REVISION}/"
    members = ("skillopt/",)
    if official:
        members += ("configs/_base_/default.yaml", "scripts/train.py", "scripts/__init__.py")
    prefixes = tuple(prefix + member for member in members)
    with ZipFile(io.BytesIO(source_bytes())) as files:
        for name in files.namelist():
            if name.startswith(prefixes):
                files.extract(name, root)
    package_root = Path(root) / f"SkillOpt-{REVISION}"
    if not (package_root / "skillopt/__init__.py").is_file():
        raise ValueError("固定版本 SkillOpt 目录不完整")
    return [
        "-c",
        "import sys,runpy; sys.path.insert(0,sys.argv[1]); runpy.run_path(sys.argv[2],run_name='__main__')",
        str(package_root),
        worker,
    ]


async def train(job, handle):
    """JSON lines on private pipes. Never pass through the server environment."""
    if job.get("profile", "legacy") not in ("official_defaults", "legacy"):
        raise ValueError("unknown SkillOpt profile")
    with TemporaryDirectory(prefix="loopforge-skillopt-") as root:
        official = job.get("profile") == "official_defaults"
        if official:
            # Send a trusted copy independently of the caller's job options.
            job = {**job, "expected_defaults": defaults()}
        proc = await asyncio.create_subprocess_exec(
            sys.executable,
            "-I",
            "-X",
            "utf8",
            *worker_args(root, official or "skill_aware_gate_appendix" in job, official=official),
            cwd=root,
            env={"HOME": root},
            stdin=asyncio.subprocess.PIPE,
            stdout=asyncio.subprocess.PIPE,
            stderr=asyncio.subprocess.DEVNULL,
            limit=16 * 1024 * 1024,
        )
        try:
            reply = job
            while True:
                proc.stdin.write(json.dumps(reply, ensure_ascii=False).encode() + b"\n")
                await proc.stdin.drain()
                line = await asyncio.wait_for(proc.stdout.readline(), timeout=120)
                if not line:
                    raise RuntimeError("SkillOpt 训练器异常退出，请检查依赖、模板和版本")
                event = json.loads(line)
                if event["event"] == "recipe_error":
                    raise ValueError(f"SkillOpt 训练配置与官方基线不符: {event['field']}")
                if event["event"] == "done":
                    if await asyncio.wait_for(proc.wait(), timeout=10):
                        raise RuntimeError("SkillOpt 未正常结束")
                    return event
                reply = await handle(event)
        finally:
            if proc.returncode is None:
                try:
                    proc.kill()
                except ProcessLookupError:
                    pass
            await proc.wait()
            proc.stdin.close()
