"""Disposable LibreOffice calculation for trusted offline SpreadsheetBench receipts.

The engine is a compatibility probe, not an Excel oracle or a sandbox for uploads.
Inspect formulas and styles on the originals. Only use the converted copies for
their newly calculated values. Callers compare those values to separate evidence.
"""

import os
import re
import shutil
import subprocess
from contextlib import closing
from pathlib import Path
from tempfile import TemporaryDirectory
from xml.etree import ElementTree as ET
from zipfile import BadZipFile, ZipFile

from openpyxl import Workbook, load_workbook
from openpyxl.utils.exceptions import InvalidFileException
from openpyxl.workbook.properties import CalcProperties

_PROFILE = """<oor:items xmlns:oor="http://openoffice.org/2001/registry">
<item oor:path="/org.openoffice.Office.Common/Security/Scripting">
 <prop oor:name="DisableMacrosExecution" oor:op="fuse"><value>true</value></prop>
 <prop oor:name="BlockUntrustedRefererLinks" oor:op="fuse"><value>true</value></prop>
</item>
<item oor:path="/org.openoffice.Office.Calc/Content/Update">
 <prop oor:name="Link" oor:op="fuse"><value>2</value></prop>
</item>
<item oor:path="/org.openoffice.Office.Calc/Formula/Load">
 <prop oor:name="OOXMLRecalcMode" oor:op="fuse"><value>0</value></prop>
</item>
</oor:items>"""

_UNSAFE = re.compile(
    r"\b(?:WEBSERVICE|HYPERLINK|DDE|RTD|CALL|REGISTER\.ID|EXEC|SQL\.REQUEST|IMPORTXML)\s*\("
    r"|(?:https?|file|ftp):|\||\[[^\]]+\][^!]*!",
    re.IGNORECASE,
)
_BOOK_ERRORS = (
    OSError,
    BadZipFile,
    InvalidFileException,
    ValueError,
    TypeError,
    KeyError,
    IndexError,
    AttributeError,
    SyntaxError,
)


def _offline_only(path):
    """Reject external relationships, active content and external formula sources."""
    with ZipFile(path) as archive:
        for member in archive.namelist():
            name = member.lower()
            # Print preferences are ordinary OOXML attachments in some published tasks.
            if name.endswith(".bin") and not re.fullmatch(
                r"xl/printersettings/printersettings[0-9]+\.bin", name
            ):
                return False
            if name.startswith(
                (
                    "xl/externallinks/",
                    "xl/connections",
                    "xl/querytables/",
                    "xl/embeddings/",
                    "xl/activex/",
                    "xl/macrosheets/",
                )
            ):
                return False
            if name.endswith(".rels"):
                if any(
                    e.get("TargetMode", "").lower() == "external"
                    for e in ET.fromstring(archive.read(member))
                ):
                    return False
            elif name.endswith(".xml") and name.startswith("xl/"):
                for e in ET.fromstring(archive.read(member)).iter():
                    if e.tag.rsplit("}", 1)[-1] in {
                        "f",
                        "definedName",
                        "formula",
                        "formula1",
                        "formula2",
                        "calculatedColumnFormula",
                    } and _UNSAFE.search(e.text or ""):
                        return False
    return True


def _prepare(source, destination, edits):
    if not _offline_only(source):
        return "active_or_external_content"
    # openpyxl serializes the raw formulas without the old result caches.
    with closing(load_workbook(source, data_only=False, keep_links=False)) as book:
        for change in edits:
            addr = change["cell"]
            if not re.fullmatch(r"[A-Z]{1,3}[1-9][0-9]*", addr):
                return "invalid_input_change"
            cell = book[change["sheet"]][addr]
            if cell.data_type == "f":
                return "invalid_input_change"
            cell.value = change["value"]
            if cell.data_type == "f":
                return "invalid_input_change"
        book.calculation = CalcProperties(calcMode="auto", fullCalcOnLoad=True, forceFullCalc=True)
        book.save(destination)
    return None


def _convert(engine, root, files, dest):
    profile = root / "profile"
    (profile / "user").mkdir(parents=True)
    (profile / "user/registrymodifications.xcu").write_text(_PROFILE, encoding="utf-8")
    # A successful process exit does not prove this installation recalculated.
    canary = root / "probe.xlsx"
    with closing(Workbook()) as probe:
        probe.active["A1"] = 7
        probe.active["B1"] = "=A1+1"
        probe.save(canary)
    try:
        proc = subprocess.run(
            [
                engine,
                f"-env:UserInstallation={profile.as_uri()}",
                "--headless",
                "--norestore",
                "--convert-to",
                "xlsx:Calc Office Open XML",
                "--outdir",
                str(dest),
                str(canary),
                *map(str, files),
            ],
            cwd=root,
            env={"HOME": str(root), "TMPDIR": str(root), "PATH": os.defpath},
            stdin=subprocess.DEVNULL,
            stdout=subprocess.DEVNULL,
            stderr=subprocess.DEVNULL,
            check=False,
            timeout=120,
        )
        if proc.returncode:
            return "engine_failed"
        with closing(load_workbook(dest / canary.name, data_only=True)) as wb:
            if wb.active["B1"].value != 8:
                return "engine_probe_failed"
    except subprocess.TimeoutExpired:
        return "engine_timeout"
    except _BOOK_ERRORS:
        return "engine_probe_failed"
    return None


def engine_version() -> str | None:
    """Record the calculator build separately from the locked official grader."""
    engine = shutil.which("soffice") or shutil.which("libreoffice")
    if not engine:
        return None
    try:
        with TemporaryDirectory(prefix="sheet-version-") as tmp:
            proc = subprocess.run(
                [engine, "--version"],
                check=False,
                cwd=tmp,
                env={"PATH": os.defpath, "HOME": tmp, "TMPDIR": tmp},
                stdin=subprocess.DEVNULL,
                capture_output=True,
                timeout=15,
                text=True,
            )
            return proc.stdout.strip() if proc.returncode == 0 else None
    except (OSError, subprocess.TimeoutExpired):
        return None


def recalculate(
    paths: dict[str, Path], output: Path, *, changes: dict[str, list[dict]] | None = None
) -> dict[str, dict]:
    """Recalculate a batch in one clean profile. Never reuse a previous engine output."""
    changes = changes or {}
    if changes.keys() - paths.keys():
        raise ValueError("input changes without a workbook")
    engine = shutil.which("soffice") or shutil.which("libreoffice")
    if not engine:
        return {k: {"status": "unverified", "reason": "engine_missing"} for k in paths}
    output.mkdir(exist_ok=True, parents=True)
    results, ready = {}, {}
    with TemporaryDirectory(prefix="sheet-calc-") as temporary:
        root = Path(temporary).resolve()
        dest = root / "results"
        dest.mkdir()
        for n, (key, source) in enumerate(paths.items()):
            copy = root / f"calc-{n}.xlsx"
            try:
                reason = _prepare(source, copy, changes.get(key, ()))
            except _BOOK_ERRORS:
                reason = "unreadable_workbook_or_edit"
            if reason:
                results[key] = {"status": "unverified", "reason": reason}
            else:
                ready[key] = copy
        if ready:
            error = _convert(engine, root, ready.values(), dest)
            for key, copy in ready.items():
                if error:
                    results[key] = {"status": "unverified", "reason": error}
                    continue
                calculated = dest / copy.name
                target = output / copy.name
                try:
                    with closing(load_workbook(calculated, data_only=True)):
                        pass
                    with target.open("xb") as stream:
                        stream.write(calculated.read_bytes())
                except _BOOK_ERRORS:
                    results[key] = {"status": "unverified", "reason": "output_unavailable"}
                else:
                    results[key] = {"status": "ok", "path": str(target)}
    return results
