"""Read-only delivery checks. Explicit instructions, style drift and layout drift are separate."""

from collections import Counter, defaultdict
from contextlib import closing
from copy import copy
from math import isfinite
from pathlib import Path
from posixpath import join, normpath
from xml.etree import ElementTree
from zipfile import ZipFile

from openpyxl import load_workbook
from openpyxl.utils import get_column_letter, range_boundaries

_STYLE = ("font", "fill", "border", "alignment", "number_format", "protection")
_FLAGS = {"all_borders", "blank", "no_fill", "preserve_style", "preserve_value"}
_EXAMPLES = 5


def _changes(before, after):
    # Styles are workbook-local indexes. Compare the actual definitions instead.
    return [k for k in _STYLE if getattr(before, k) != copy(getattr(after, k))]


def _region(before, after, cells):
    examples, counts = [], Counter()
    changed = 0
    for name, cell in sorted(cells):
        differences = (
            _changes(before[name][cell], after[name][cell])
            if name in after.sheetnames
            else ["missing_sheet"]
        )
        if differences:
            changed += 1
            counts.update(differences)
            if len(examples) < _EXAMPLES:
                examples.append({"sheet": name, "cell": cell, "fields": differences})
    return {
        "checked_cells": len(cells),
        "changed_cells": changed,
        "counts": dict(counts),
        "examples": examples,
    }


def _content(cell):
    value = cell.value
    if cell.data_type == "f" and not isinstance(value, str):
        # Openpyxl's array and data table objects do not implement value equality.
        value = (type(value), dict(value), getattr(value, "text", None))
    return cell.data_type, value


def _check_cell(cell, original, rule):
    if cell is None:
        return {"missing_sheet"}
    failures = set()
    if "font_name" in rule and (cell.font.name or "").casefold() != rule["font_name"].casefold():
        failures.add("font_name")
    if "font_size" in rule and cell.font.sz != rule["font_size"]:
        failures.add("font_size")
    if rule.get("all_borders"):
        for side in ("left", "right", "top", "bottom"):
            if not getattr(getattr(cell.border, side), "style", None):
                failures.add("border." + side)
    if rule.get("blank") and cell.value not in ("", None):
        failures.add("blank")
    if rule.get("no_fill") and cell.fill.fill_type:
        failures.add("no_fill")
    if original is None and (rule.get("preserve_style") or rule.get("preserve_value")):
        raise ValueError("missing preservation source")
    if rule.get("preserve_style"):
        failures.update(_changes(original, cell))
    if rule.get("preserve_value") and _content(original) != _content(cell):
        failures.add("preserve_value")
    return failures


def _requirements(source, delivered, rules):
    seen, failed = set(), defaultdict(set)
    for rule in rules:
        fields = rule.keys() - {"sheet", "range"}
        if not fields or fields - _FLAGS - {"font_name", "font_size"}:
            raise ValueError("invalid format requirement")
        if any(rule[k] is not True for k in fields & _FLAGS):
            raise ValueError("format checks must be enabled explicitly")
        if "font_name" in rule and (
            not isinstance(rule["font_name"], str) or not rule["font_name"].strip()
        ):
            raise ValueError("invalid font name")
        if "font_size" in rule and (
            type(rule["font_size"]) not in (float, int)
            or not isfinite(rule["font_size"])
            or rule["font_size"] <= 0
        ):
            raise ValueError("invalid font size")
        name = rule["sheet"]
        left, top, right, bottom = range_boundaries(rule["range"])
        sheets = [wb[name] for wb in (source, delivered) if name in wb]
        # Catch added data outside the original extent of a cleared column or preserved row.
        if top is bottom is None and rule.get("blank"):
            top, bottom = 1, max((ws.max_row for ws in sheets), default=1)
        if left is right is None and rule.get("preserve_value"):
            left, right = 1, max((ws.max_column for ws in sheets), default=1)
        if not all((left, top, right, bottom)) or left > right or top > bottom:
            raise ValueError("format check needs an explicit cell range")
        for r in range(top, bottom + 1):
            for c in range(left, right + 1):
                addr = f"{get_column_letter(c)}{r}"
                seen.add((name, addr))
                actual = delivered[name][addr] if name in delivered.sheetnames else None
                original = source[name][addr] if name in source.sheetnames else None
                issues = _check_cell(actual, original, rule)
                if issues:
                    failed[name, addr].update(issues)
    return {
        "status": ("fail" if failed else "pass") if seen else "not_applicable",
        "checked_cells": len(seen),
        "failed_cells": len(failed),
        "examples": [
            {"sheet": name, "cell": addr, "fields": sorted(failed[name, addr])}
            for name, addr in sorted(failed)[:_EXAMPLES]
        ],
    }


def _node_key(node):
    """Ignore XML prefix, indentation and attribute order."""
    return (
        node.tag,
        tuple(sorted(node.attrib.items())),
        node.text if (node.text or "").strip() else "",
        tuple(_node_key(child) for child in node),
    )


def _extensions(path):
    # openpyxl discards x14 data validations and conditional formatting while reading.
    with ZipFile(path) as archive:
        rels = ElementTree.fromstring(archive.read("xl/_rels/workbook.xml.rels"))
        targets = {rel.get("Id"): rel.get("Target") for rel in rels}
        book = ElementTree.fromstring(archive.read("xl/workbook.xml"))
        for sheet in book.findall("{*}sheets/{*}sheet"):
            rid = next(v for k, v in sheet.attrib.items() if k.endswith("}id"))
            member = normpath(join("xl", targets[rid])).lstrip("/")
            data = archive.read(member)
            if b"extLst" not in data:
                continue
            doc = ElementTree.fromstring(data)
            for key, group in (
                ("extended_validations", "dataValidation"),
                ("extended_conditional_formatting", "conditionalFormatting"),
            ):
                rules = doc.findall("{*}extLst/{*}ext//{*}" + group)
                if rules:
                    yield (sheet.get("name"), key), Counter(map(_node_key, rules))


def _dimensions(dimensions):
    result = {}
    for key, dim in dimensions.items():
        props = {k: v for k, v in dict(dim).items() if k not in ("s", "style", "customFormat")}
        if dim.has_style:
            props["style"] = tuple(copy(getattr(dim, k)) for k in _STYLE)
        # Empty XML row records disappear on round trips without changing appearance.
        if props:
            result[key] = props
    return result


def _layout(wb, path):
    features = {("", "sheet_order"): tuple(wb.sheetnames), **dict(_extensions(path))}
    for ws in wb:
        name = ws.title
        features[name, "visibility"] = ws.sheet_state
        features[name, "freeze_panes"] = ws.freeze_panes
        features[name, "merged_cells"] = set(map(str, ws.merged_cells.ranges))
        defaults = dict(ws.sheet_format)
        features[name, "outline_metadata"] = tuple(
            defaults.pop(k, None) for k in ("outlineLevelRow", "outlineLevelCol")
        )
        features[name, "defaults"] = defaults
        features[name, "row_dimensions"] = _dimensions(ws.row_dimensions)
        features[name, "column_dimensions"] = _dimensions(ws.column_dimensions)
        features[name, "validations"] = Counter(
            _node_key(rule.to_tree()) for rule in ws.data_validations.dataValidation
        )
        conditions = []
        for group in ws.conditional_formatting:
            for rule in group.rules:
                xml = rule.to_tree()
                xml.attrib.pop("dxfId", None)
                style = _node_key(rule.dxf.to_tree()) if rule.dxf else None
                conditions.append((str(group.sqref), _node_key(xml), style))
        features[name, "conditional_formatting"] = Counter(conditions)
        features[name, "tables"] = {
            table.name: (table.ref, table.tableStyleInfo) for table in ws.tables.values()
        }
        features[name, "auto_filter"] = ws.auto_filter.ref
    return features


def _structure(source, delivered, src_path, out_path):
    before, after = _layout(source, src_path), _layout(delivered, out_path)
    # Report missing/added sheets once, without inventing changes to every property.
    common = set(source.sheetnames) & set(delivered.sheetnames)
    changes = [
        (name, key)
        for name, key in sorted(before.keys() | after.keys())
        if (not name or name in common) and before.get((name, key)) != after.get((name, key))
    ]
    for name in sorted(set(source.sheetnames) ^ set(delivered.sheetnames)):
        changes.append((name, "missing_sheet" if name in source.sheetnames else "added_sheet"))
    return {
        "changes": len(changes),
        "counts": dict(Counter(key for _, key in changes)),
        "examples": [{"sheet": name, "field": key} for name, key in changes[:_EXAMPLES]],
    }


def inspect_format(
    source: Path,
    reference: Path,
    product: Path,
    *,
    target: set[tuple[str, str]],
    protected: set[tuple[str, str]],
    requirements: list[dict],
) -> dict:
    """Evaluate declared instructions only. Reference and input differences are diagnostic."""
    with (
        closing(load_workbook(source)) as initial,
        closing(load_workbook(reference)) as gold,
        closing(load_workbook(product)) as delivered,
    ):
        return {
            "requirements": _requirements(initial, delivered, requirements),
            "target": _region(gold, delivered, target),
            "protected": _region(initial, delivered, protected),
            "structure": _structure(initial, delivered, source, product),
        }
