"""Independent, read-only delivery review for frozen public SpreadsheetBench studies."""

import json
from collections import Counter, defaultdict
from contextlib import closing
from importlib.util import module_from_spec, spec_from_file_location
from pathlib import Path
from tempfile import TemporaryDirectory

from openpyxl import load_workbook

from packages.benchmark.materials import digest, load, local, unique_object
from packages.benchmark.native_reproduction.__main__ import extract
from packages.benchmark.spreadsheet_audit import region
from packages.benchmark.spreadsheet_format import inspect_format
from packages.benchmark.spreadsheet_formula import probe
from packages.benchmark.spreadsheet_recalc import engine_version
from packages.benchmark.spreadsheet_source import DEFAULT_ARCHIVE, prepare
from packages.evaluation.comparison import fingerprint
from packages.evaluation.spreadsheet_report import _check_trial
from packages.optimizers import skillopt_runtime

RULES = Path(__file__).with_name("spreadsheet_probes.json")


def position(item):
    address = item["answer_position"]
    if "!" not in address and item.get("answer_sheet"):
        return f"{item['answer_sheet']}!{address}"
    return address


def _contracts(root, cases, rules, tmp):
    """Re-establish source and split identity before opening a delivery in Calc."""
    data = root / "data"
    source = extract("skillopt", tmp)
    spec = spec_from_file_location(
        "skillopt_evaluator", source / "skillopt/envs/spreadsheetbench/evaluator.py"
    )
    evaluator = module_from_spec(spec)
    spec.loader.exec_module(evaluator)
    public = {r["id"]: r for r in prepare(DEFAULT_ARCHIVE, source, tmp / "train")}
    manifest = load(tmp / "train/provenance.json")
    if (
        load(data / "provenance.json") != manifest
        or digest((data / "items.json").read_bytes()) != manifest["items_sha256"]
        or load(data / "split/test/items.json") != []
    ):
        raise ValueError("unverified public dataset")
    for f, sha in manifest["files"].items():
        if digest(local(data, f, ".xlsx").read_bytes()) != sha:
            raise ValueError("workbook source mismatch")
    contracts = {}
    for part, split in [
        ("development", "split/train"),
        ("validation", "split/val"),
        ("regression", "regression"),
    ]:
        for item in load(data / split / "items.json"):
            uid = item["id"]
            case = cases[uid]
            if (
                uid in contracts
                or uid not in public
                or part != case["partition"]
                or any(item.get(k) != v for k, v in public[uid].items())
                or item["family"] != case["family"]
                or case["n_cases"] != 1
            ):
                raise ValueError("changed task or split")
            folder = data / item["spreadsheet_path"]
            (initial,) = folder.glob("*init*.xlsx")
            (gold,) = folder.glob("*golden.xlsx")
            inp, ref = digest(initial.read_bytes()), digest(gold.read_bytes())
            if (
                case["files"] != {"1": {"input_sha": inp, "answer_sha": ref}}
                or digest([item, [inp]]) != case["input_sha"]
                or digest([ref]) != case["answer_sha"]
            ):
                raise ValueError("task material mismatch")
            address = position(item)
            with closing(load_workbook(gold, read_only=True)) as wb:
                target = region(address, wb.sheetnames[0], evaluator)
            with closing(load_workbook(initial, read_only=True)) as wb:
                protected = region(item["protected_position"], wb.sheetnames[0], evaluator)
            rule = rules[uid]
            if (
                type(rule["formula_required"]) is not bool
                or not isinstance(rule["format"], list)
                or not rule["basis"]
                or not isinstance(rule["changes"], list)
                or not {(c["sheet"], c["cell"]) for c in rule["changes"]} <= protected - target
            ):
                raise ValueError("invalid delivery contract")
            contracts[uid] = (initial, gold, address, target, protected)
    if not contracts or cases.keys() != contracts.keys() or rules.keys() != contracts.keys():
        raise ValueError("missing task or contract")
    return evaluator, contracts


def _receipts(root, study, cases, evaluator, contracts):
    """Bind each review to a specific phase, frozen body, original grade and output bytes."""
    groups = defaultdict(list)
    for arm in ("direct", "skillopt"):
        source = study["arms"][arm]
        frozen = load(root / arm / "frozen.json")
        bodies = frozen["bodies"]
        if (
            study["seed"] != frozen["seed"]
            or frozen["seed"] not in bodies
            or any(fingerprint(v) != k for k, v in bodies.items())
            or frozen["tracks"] != source["tracks"]
            or frozen["selection"] != source["selection"]
        ):
            raise ValueError("frozen version mismatch")
        seen = set()
        regression = Counter()
        turns = 0
        for line in (root / arm / "trials.jsonl").read_text().splitlines():
            row = json.loads(line, object_pairs_hook=unique_object)
            uid = row["id"]
            case = cases[uid]
            if _check_trial(row, case) != ("scored", None) or any(
                row.get(k) != v for k, v in case.items()
            ):
                raise ValueError("invalid trial receipt")
            trace = local(root, row["trace"])
            product = local(trace, "1_pred.xlsx", ".xlsx")
            if (
                not trace.resolve().is_relative_to((root / arm).resolve())
                or trace.name != uid
                or product.resolve() in seen
                or not product.is_file()
            ):
                raise ValueError("missing or duplicated output")
            seen.add(product.resolve())
            turns += row["n_turns"]
            body = row["body_sha"]
            if body not in bodies or not (trace / "target_system_prompt.txt").read_text().endswith(
                bodies[body].strip()
            ):
                raise ValueError("wrong Skill for output")
            phase, step = row["phase_name"], row["step"]
            if row["partition"] == "regression":
                if (
                    phase != "regression"
                    or trace.parent.parent.name != body
                    or trace.parent.parent.parent != root / arm / "regression"
                ):
                    raise ValueError("regression identity mismatch")
                regression[body, uid] += 1
            else:
                if trace.parent.parent.name != phase:
                    raise ValueError("wrong phase for output")
                if phase == "selection_eval_baseline":
                    if body != frozen["seed"] or step != 0:
                        raise ValueError("wrong baseline")
                elif not 1 <= step <= len(frozen["tracks"]):
                    raise ValueError("wrong step for output")
                elif phase in ("rollout", "selection_eval", "draft"):
                    role = "parent" if phase == "rollout" else "proposal"
                    if frozen["tracks"][step - 1][role] != body:
                        raise ValueError("wrong step for output")
            file_sha = digest(product.read_bytes())
            if file_sha != row["file_reviews"][0]["output_sha"]:
                raise ValueError("changed delivery file")
            _, gold, position, _, _ = contracts[uid]
            original = row["cases"][0]
            if evaluator.compare_workbooks(gold, product, position) != (
                original["ok"],
                original["reason"],
            ):
                raise ValueError("official verdict mismatch")
            groups[uid].append(
                {
                    "arm": arm,
                    "id": uid,
                    "partition": row["partition"],
                    "phase": row["phase_name"],
                    "step": row["step"],
                    "body_sha": body,
                    "file": str(product.relative_to(root)),
                    "output_sha": file_sha,
                    "official_ok": row["ok"],
                    "final_recommendation": row["partition"] == "regression"
                    and body == frozen["tracks"][-1]["best"],
                }
            )
        if regression != Counter(
            (b, k) for b in bodies for k, c in cases.items() if c["partition"] == "regression"
        ):
            raise ValueError("incomplete regression pairs")
        if turns != source["calls"]["target"] or seen != {
            p.resolve() for p in (root / arm).rglob("*_pred.xlsx")
        }:
            raise ValueError("incomplete receipt coverage")
    if groups.keys() != cases.keys():
        raise ValueError("missing task receipts")
    return groups


def _counts(rows):
    return {
        "files": len(rows),
        "tasks": len({r["id"] for r in rows}),
        "official_passed": sum(r["official_ok"] for r in rows),
        "explicit_formula": dict(Counter(r["formula"]["status"] for r in rows)),
        "formula_evidence": dict(Counter(r["formula"]["reason"] for r in rows)),
        "with_reference_formula": sum(bool(r["formula"]["reference_cells"]) for r in rows),
        "with_delivery_formula": sum(bool(r["formula"]["delivered_cells"]) for r in rows),
        "recalculation": dict(Counter(r["formula"]["probe"]["reason"] for r in rows)),
        "explicit_format": dict(Counter(r["format"]["requirements"]["status"] for r in rows)),
        "different_from_reference_style": sum(
            bool(r["format"]["target"]["changed_cells"]) for r in rows
        ),
        "changed_protected_style": sum(
            bool(r["format"]["protected"]["changed_cells"]) for r in rows
        ),
        "changed_structure": sum(bool(r["format"]["structure"]["changes"]) for r in rows),
        "structure_fields": dict(
            Counter(k for r in rows for k in r["format"]["structure"]["counts"])
        ),
    }


def _inspect(root, contracts, rules, groups):
    references = {}
    rows = []
    for uid, items in groups.items():
        initial, gold, _, target, protected = contracts[uid]
        rule = rules[uid]
        # Conversion may be shared only for byte-identical files of the same task.
        products = {r["output_sha"]: root / r["file"] for r in items}
        results = probe(
            gold,
            products,
            target=target,
            required=rule["formula_required"],
            changes=rule["changes"],
        )
        references[uid] = {
            "contract": rule,
            "calibration": results["reference"],
            "format": inspect_format(
                initial, gold, gold, target=target, protected=protected, requirements=rule["format"]
            )["requirements"],
        }
        formats = {
            key: inspect_format(
                initial, gold, path, target=target, protected=protected, requirements=rule["format"]
            )
            for key, path in products.items()
        }
        for r in items:
            sha = r["output_sha"]
            rows.append({**r, "formula": results["products"][sha], "format": formats[sha]})
    return references, rows


def review_workbooks(root: Path, ids: list[str]):
    """Check the complete control pair and re-grade its bytes before opening it in Calc."""
    from packages.benchmark.spreadsheet_cases import review_file
    from packages.benchmark.spreadsheet_examples import EXAMPLES

    cases, rules = load(root / "manifest.json"), load(RULES)
    entries = load(root / "workbooks.json")
    if Counter((r["id"], r["variant"]) for r in entries) != Counter(
        (uid, variant) for uid in ids for variant in ("V1", "V2")
    ):
        raise ValueError("incomplete workbook outputs")
    groups = defaultdict(list)
    with TemporaryDirectory(prefix="loopforge-delivery-") as work:
        evaluator, contracts = _contracts(root, cases, rules, Path(work))
        for entry in entries:
            uid, variant = entry["id"], entry["variant"]
            initial, gold, address, _, _ = contracts[uid]
            if entry["file"] != f"{variant}/predictions/{uid}/1_pred.xlsx":
                raise ValueError("unexpected delivery location")
            product = local(root, entry["file"], ".xlsx")
            check = review_file(
                {"protected_position": EXAMPLES[uid][1]},
                initial,
                gold,
                product,
                evaluator=evaluator,
            )
            if (
                check["status"] != "ok"
                or check["output_sha"] != entry["output_sha"]
                or (variant == "V1" and check["input_sha"] != check["output_sha"])
                or evaluator.compare_workbooks(gold, product, address)
                != (entry["official_ok"], entry["reason"])
            ):
                raise ValueError("inconsistent workbook delivery")
            groups[uid].append({**entry, **check})
    references, rows = _inspect(root, contracts, rules, groups)
    calculator = engine_version()
    for row in rows:
        uid = row["id"]
        row.update(
            revision=skillopt_runtime.REVISION,
            calculator=calculator,
            calibration=references[uid]["calibration"],
            basis=rules[uid]["basis"],
            changes=rules[uid]["changes"],
            rules_sha=digest(rules[uid]),
        )
    return rows


def review(root: Path, requirements: Path = RULES):
    study = load(root / "report.json")
    if (
        study["mode"] != "public_train_offline"
        or set(study["arms"]) != {"direct", "skillopt"}
        or study["status"] != "complete"
        or study["revision"] != skillopt_runtime.REVISION
        or study["archive_sha"] != skillopt_runtime.SHA256
        or study["test"] != {"status": "unmeasured", "trials": 0}
    ):
        raise ValueError("expected a completed offline public train study")
    rules = load(requirements)
    cases = load(root / "manifest.json")
    with TemporaryDirectory(prefix="loopforge-delivery-") as work:
        evaluator, contracts = _contracts(root, cases, rules, Path(work))
        groups = _receipts(root, study, cases, evaluator, contracts)
    references, rows = _inspect(root, contracts, rules, groups)
    sources = [
        root / "report.json",
        root / "manifest.json",
        root / "data/provenance.json",
        *(root / a / file for a in study["arms"] for file in ("frozen.json", "trials.jsonl")),
    ]
    return {
        "mode": "independent_delivery_review_v1",
        "real_calls": 0,
        "source": {str(f.relative_to(root)): digest(f.read_bytes()) for f in sources},
        "rules_sha": digest(requirements.read_bytes()),
        "revision": study["revision"],
        "calculator": engine_version(),
        "calibration": dict(Counter(r["calibration"]["status"] for r in references.values())),
        "summary": _counts(rows),
        "official_passed": _counts([r for r in rows if r["official_ok"]]),
        "recommended_regression": {
            arm: _counts([r for r in rows if r["final_recommendation"] and r["arm"] == arm])
            for arm in study["arms"]
        },
        "references": references,
        "deliveries": rows,
    }
