"""Paired recalculation on scratch copies. Never used in official grading or selection."""

from contextlib import closing
from math import isclose
from pathlib import Path
from tempfile import TemporaryDirectory

from openpyxl import load_workbook
from openpyxl.worksheet.cell_range import CellRange


def _same(a, b):
    # No two-decimal rounding here. A change to a small amount can be significant.
    if a in (None, "") and b in (None, ""):
        return True
    if type(a) in (float, int) and type(b) in (float, int):
        return isclose(a, b, rel_tol=1e-12, abs_tol=1e-12)
    return type(a) is type(b) and a == b


def _changes(a, b):
    return [f"{s}!{c}" for s, c in sorted(a) if not _same(a[s, c], b[s, c])]


def _snapshot(path, target, inputs):
    with closing(load_workbook(path)) as raw, closing(load_workbook(path, data_only=True)) as cache:
        if any(s not in raw for s, _ in target | inputs):
            return {"error": "missing_sheet", "formulas": set()}
        # Count the spill area of an array whose anchor need not itself be in target.
        arrays = {
            s: [CellRange(ref) for ref in raw[s].array_formulae.values()]
            for s in {name for name, _ in target}
        }
        covered = {
            (s, c)
            for s, c in target
            if raw[s][c].data_type == "f" or any(c in ref for ref in arrays[s])
        }
        errors = {
            f"{s}!{c}": cache[s][c].value for s, c in sorted(target) if cache[s][c].data_type == "e"
        }
        return {
            "values": {key: cache[key[0]][key[1]].value for key in target},
            "formulas": covered,
            "inputs": {key: raw[key[0]][key[1]].value for key in inputs},
            "error": "target_error" if errors else None,
            "errors": errors,
        }


def _measure(original, outputs, target, inputs, desired):
    if original["error"] == "missing_sheet":
        return {"reason": "missing_sheet"}
    snapshots = []
    for state, record in zip(("base", "changed"), outputs, strict=True):
        if record["status"] != "ok":
            return {"reason": record["reason"]}
        snapshot = _snapshot(record["path"], target, inputs)
        if snapshot["error"]:
            return {
                "reason": snapshot["error"],
                "state": state,
                "errors": snapshot.get("errors", {}),
            }
        if not original["formulas"] <= snapshot["formulas"]:
            return {"reason": "formula_lost_in_engine"}
        snapshots.append(snapshot)
    base, changed = snapshots
    if _changes(original["inputs"], base["inputs"]) or _changes(desired, changed["inputs"]):
        return {"reason": "input_not_applied"}
    return {
        "base": base["values"],
        "changed": changed["values"],
        "response_cells": _changes(base["values"], changed["values"]),
        "cache_differences": _changes(original["values"], base["values"]),
    }


def _sample(measurement, addresses):
    return [
        {
            "cell": f"{s}!{c}",
            "before": str(measurement["base"][s, c]),
            "after": str(measurement["changed"][s, c]),
        }
        for s, c in sorted(measurement["base"])
        if f"{s}!{c}" in addresses
    ][:3]


def _reference(measurement, snapshot):
    if "reason" in measurement:
        return {"status": "unverified", **measurement}
    info = {k: measurement[k] for k in ("response_cells", "cache_differences")}
    if snapshot["error"] or info["cache_differences"]:
        return {"status": "unverified", "reason": "reference_cache_mismatch", **info}
    if not info["response_cells"]:
        return {"status": "unverified", "reason": "reference_unchanged", **info}
    return {
        "status": "verified",
        "reason": "reference_responded",
        "examples": _sample(measurement, info["response_cells"]),
        **info,
    }


def _assessment(ref, snapshot, control, baseline, measured, required):
    fields = {
        "required": required,
        "reference_cells": len(ref["formulas"]),
        "delivered_cells": len(snapshot["formulas"]),
    }
    if "reason" in measured:
        evidence = {"status": "unverified", **measured}
    else:
        evidence = {k: measured[k] for k in ("response_cells", "cache_differences")}
        if control["status"] != "verified":
            evidence.update(status="unverified", reason="unverified_reference")
        else:
            base = _changes(baseline["base"], measured["base"])
            changed = _changes(baseline["changed"], measured["changed"])
            evidence.update(baseline_mismatch=base, probe_mismatch=changed)
            evidence["examples"] = _sample(measured, control["response_cells"])
            if base or changed:
                evidence.update(
                    status="fail", reason="baseline_mismatch" if base else "probe_mismatch"
                )
            else:
                evidence.update(status="pass", reason="paired_match")
    status, reason = evidence["status"], evidence["reason"]
    if not required:
        status, reason = "not_applicable", "not_required"
    elif not snapshot["formulas"]:
        status, reason = "fail", snapshot.get("error") or "formula_missing"
    elif status == "pass" and not ref["formulas"] <= snapshot["formulas"]:
        # A different implementation may leave legitimate blanks. Do not certify static rows.
        status, reason = "unverified", "partial_formula_coverage"
    return {**fields, "status": status, "reason": reason, "probe": evidence}


def probe(reference: Path, products: dict[str, Path], *, target, required, changes):
    """Calibrate a predeclared input change on the reference, then compare both states."""
    desired = {(c["sheet"], c["cell"]): c["value"] for c in changes}
    inputs = set(desired)
    if len(inputs) != len(changes) or inputs & target or not target:
        raise ValueError("invalid input probe")
    paths = [reference, *products.values()]
    snapshots = [_snapshot(p, target, inputs) for p in paths]
    ref = snapshots[0]
    if inputs and not ref["error"] and not _changes(ref["inputs"], desired):
        raise ValueError("invalid reference or ineffective input edit")
    measures = [{"reason": "no_probe"} for _ in paths]
    if ref["error"]:
        measures[0] = {"reason": ref["error"]}
    elif inputs:
        from packages.benchmark.spreadsheet_recalc import recalculate

        # Never run the original workbook in place. All edits are applied by the same
        # cleanup and recalculation path as the unperturbed controls.
        with TemporaryDirectory(prefix="loopforge-recalc-") as work:
            sources = {f"{kind}{i}": p for i, p in enumerate(paths) for kind in ("base", "probe")}
            edits = {f"probe{i}": changes for i in range(len(paths))}
            results = recalculate(sources, Path(work) / "results", changes=edits)
            for i, snapshot in enumerate(snapshots):
                if snapshot["error"] or _changes(ref["inputs"], snapshot["inputs"]):
                    measures[i] = {"reason": snapshot["error"] or "source_input_mismatch"}
                    continue
                pair = (results[f"base{i}"], results[f"probe{i}"])
                measures[i] = _measure(snapshot, pair, target, inputs, desired)
    control = _reference(measures[0], ref)
    if not inputs:
        control = {
            "status": "not_applicable" if not required else "unverified",
            "reason": "no_probe",
        }
    return {
        "reference": control,
        "products": {
            key: _assessment(ref, snapshots[i], control, measures[0], measures[i], required)
            for i, key in enumerate(products, 1)
        },
    }
