"""Verify pinned official benchmark profiles without importing a model client in the parent."""

import hashlib
import io
import json
import subprocess
import sys
from pathlib import Path
from tempfile import TemporaryDirectory
from zipfile import ZipFile

from packages.optimizers import skillopt_runtime

HERE = Path(__file__).resolve().parent
SOURCES = {
    "gepa": {
        "revision": "cbefbc1aa0f43dd39874ec4bf42211365dbda42e",
        "sha256": "46c2964e0ab8d36b8b80e9b68a4c2ddc44b1892364282a48fe1438963781fc0c",
    },
    "skillopt": {"revision": skillopt_runtime.REVISION, "sha256": skillopt_runtime.SHA256},
}


def extract(engine, root):
    data = (
        (HERE / "gepa-source.zip").read_bytes()
        if engine == "gepa"
        else skillopt_runtime.source_bytes()
    )
    if hashlib.sha256(data).hexdigest() != SOURCES[engine]["sha256"]:
        raise ValueError(f"{engine}: archive checksum mismatch")
    folder = root / "source"
    with ZipFile(io.BytesIO(data)) as archive:
        archive.extractall(folder)
    return folder if engine == "gepa" else folder / f"SkillOpt-{skillopt_runtime.REVISION}"


def verify(engine):
    from .worker import compare

    expected = json.loads((HERE / f"{engine}.json").read_text())
    compare(expected["source"], SOURCES[engine], engine)
    with TemporaryDirectory(prefix="loopforge-native-") as directory:
        root = Path(directory)
        cwd = extract(engine, root)
        output = root / "trace.json"
        proc = subprocess.run(
            [sys.executable, "-I", "-B", str(HERE / "worker.py"), engine, str(output)],
            cwd=cwd,
            input=json.dumps(expected["config"]),
            text=True,
            capture_output=True,
            check=False,
            env={"HOME": directory, "TMPDIR": directory},
            timeout=120,
        )
        if proc.returncode:
            raise RuntimeError(f"{engine} verification failed: {proc.stderr[-1500:]}")
        trace = json.loads(output.read_text())
        compare(expected["trace"], trace, f"{engine}.trace")
        return trace


if __name__ == "__main__":
    for engine in SOURCES:
        trace = verify(engine)
        if engine == "gepa":
            excess = [t["over_threshold"] for t in trace.values()]
            detail = f"synthetic metric calls over threshold {min(excess)}..{max(excess)}"
        else:
            detail = f"{sum(t['steps'] for t in trace.values())} steps, {sum(t['minibatches'] for t in trace.values())} minibatches"
        print(f"{engine}: {len(trace)} offline profiles OK ({detail})", flush=True)
