"""Shared z-mail-agent extraction boundary and deterministic pilot scoring."""

from __future__ import annotations

import ast
import hashlib
import json
import re
import sys
from collections import Counter
from datetime import datetime
from functools import lru_cache
from pathlib import Path
from time import perf_counter
from types import ModuleType
from typing import Callable
from zoneinfo import ZoneInfo


EVIDENCE_FIELDS = (
    "company", "position", "interview_time", "deadline", "meeting_url", "assessment_url",
)
SCORED_FIELDS = (*EVIDENCE_FIELDS, "requires_reply")
EVIDENCE_COUNTERS = (
    "raw_nonempty_fields", "raw_unsupported_fields",
    "verified_evidence_fields", "verified_fields_with_quote",
)


def _load_module(name: str, path: Path, aliases: dict[str, str] | None = None) -> ModuleType:
    """Load audited pure modules without importing the target project's config."""
    tree = ast.parse(path.read_text(encoding="utf-8"), filename=str(path))
    if aliases:
        for node in ast.walk(tree):
            if isinstance(node, ast.ImportFrom) and node.module in aliases:
                node.module = aliases[node.module]

    module = ModuleType(name)
    module.__file__ = str(path)
    sys.modules[name] = module
    try:
        exec(compile(tree, str(path), "exec"), vars(module))
    except Exception:
        sys.modules.pop(name, None)
        raise
    return module


@lru_cache
def _load_contract(root: Path) -> tuple[ModuleType, ModuleType, ModuleType, ModuleType, Callable, Callable]:
    recruitment = root / "recruitment"
    namespace = "_loopforge_zmail_" + hashlib.sha256(str(root).encode()).hexdigest()[:12]
    models = _load_module(namespace + "_models", recruitment / "models.py")
    redaction = _load_module(namespace + "_redaction", recruitment / "redaction.py")
    normalization = _load_module(namespace + "_normalization", recruitment / "normalization.py")
    time_semantics = _load_module(
        namespace + "_times", recruitment / "time_semantics.py",
        {"recruitment.models": models.__name__},
    )
    common = _load_module(namespace + "_eval_common", root / "evals" / "common.py")

    # Compiling only this definition reuses the production evidence check while
    # leaving agents.py's credentials, requests client, and workflow unloaded.
    source = recruitment / "agents.py"
    tree = ast.parse(source.read_text(encoding="utf-8"), filename=str(source))
    verifier = next(
        node for node in tree.body
        if isinstance(node, ast.FunctionDef) and node.name == "verify_extraction_evidence"
    )
    env = {
        "EmailInput": models.EmailInput,
        "EmailCategory": models.EmailCategory,
        "RecruitmentExtraction": models.RecruitmentExtraction,
        "normalize_timezone_name": time_semantics.normalize_timezone_name,
        "parse_time_semantics": time_semantics.parse_time_semantics,
        "re": re,
    }
    exec(compile(ast.Module(body=[verifier], type_ignores=[]), str(source), "exec"), env)
    return (
        models, redaction, normalization, common,
        time_semantics.normalize_timezone_name, env["verify_extraction_evidence"],
    )


def _counts(expected, predicted, equal: Callable) -> dict[str, dict[str, int]]:
    counts = {}
    for field in SCORED_FIELDS:
        if field not in expected:
            continue
        want, got = expected[field], predicted.get(field)
        matched = want is not None and got is not None and equal(field, want, got)
        counts[field] = {
            "tp": int(matched),
            "fp": int(got is not None and not matched),
            "fn": int(want is not None and not matched),
            "missing": int(want is not None and got is None),
        }
    return counts


def _ratio(numerator: float, denominator: float) -> float | None:
    return numerator / denominator if denominator else None


def _f1(tp: int, fp: int, fn: int) -> float | None:
    return _ratio(2 * tp, 2 * tp + fp + fn)


class MailExtractionTarget:
    """Read-only benchmark adapter around the actual mail extraction contracts."""

    def __init__(self, zmail_root: Path):
        root = Path(zmail_root).resolve()
        self.starting_prompt = (root / "recruitment/prompts/understanding.md").read_bytes().decode("utf-8")
        (
            self.models, self.redaction, self.normalization, self.common,
            self.normalize_timezone_name, self.verify,
        ) = _load_contract(root)
        self.schema_instruction = (
            "\n\nReturn one valid JSON object only. It must satisfy this JSON Schema:\n"
            + json.dumps(self.models.RecruitmentExtraction.model_json_schema(), ensure_ascii=False)
        )

    def _equal(self, field: str, expected, predicted) -> bool:
        if expected is None or predicted is None:
            return expected is None and predicted is None
        if field == "company":
            normalize = self.normalization.normalize_company_name
        elif field == "position":
            normalize = self.normalization.normalize_position_name
        elif field in {"interview_time", "deadline"}:
            normalize = self.common.normalized_time
        elif field in {"meeting_url", "assessment_url"}:
            normalize = self.common.normalized_url
        else:
            return expected == predicted
        try:
            # An unzoned time must not depend on the machine's local timezone.
            if field in {"interview_time", "deadline"} and any(
                datetime.fromisoformat(str(value).replace("Z", "+00:00")).utcoffset() is None
                for value in (expected, predicted)
            ):
                return False
            return normalize(expected) == normalize(predicted)
        except ValueError:
            return False

    def _payload(self, email, timezone: str, thread: list[dict]) -> str:
        # Mirror understand_email's production input, using a frozen clock.
        redact = self.redaction.redact_sensitive_text
        history = redact(json.dumps(thread, ensure_ascii=False, default=str), strict_urls=True).text
        subject = redact(email.subject, strict_urls=True).text
        sender = redact(email.sender_address, strict_urls=True).text
        body = redact(email.body[:20000], strict_urls=True).text
        now = email.received_at.astimezone(ZoneInfo(timezone)).isoformat()
        return (
            f"CURRENT_TIME: {now}\nUSER_TIMEZONE: {timezone}\n\n"
            f"THREAD_HISTORY_OLDEST_FIRST:\n{history}\n\n"
            f"EMAIL_SUBJECT: {subject}\nSENDER_NAME: {email.sender_name or ''}\n"
            f"SENDER_ADDRESS: {sender}\nEMAIL_BODY:\n{body}"
        )

    def _evidence(self, expected, raw, verified, source) -> dict[str, int]:
        raw = raw or {}
        verified = verified or {}

        def supported(prediction, field):
            quote = (prediction.get("field_evidence") or {}).get(field)
            return bool(quote and quote in source)

        raw_assertions = [field for field in EVIDENCE_FIELDS if raw.get(field) is not None]
        verified_assertions = [
            field for field in (*EVIDENCE_FIELDS, "category") if verified.get(field) is not None
        ]
        return {
            "raw_nonempty_fields": len(raw_assertions),
            "raw_unsupported_fields": sum(
                not supported(raw, field)
                or (field in expected and not self._equal(field, expected[field], raw[field]))
                for field in raw_assertions
            ),
            "verified_evidence_fields": len(verified_assertions),
            "verified_fields_with_quote": sum(
                supported(verified, field) for field in verified_assertions
            ),
        }

    def _prepare_input(self, case: dict):
        mail = case["mail"]
        if mail.get("source") != "synthetic":
            raise ValueError("The pilot only accepts emails marked synthetic")
        email = self.models.EmailInput(
            provider_message_id=case["case_id"],
            sender_name=mail.get("sender_name"), sender_address=mail["sender_address"],
            subject=mail["subject"], body=mail["body"], received_at=mail["received_at"],
        )
        if email.received_at.utcoffset() is None:
            raise ValueError("A fixture received_at must include its timezone offset")
        timezone = self.normalize_timezone_name(mail.get("timezone") or "Asia/Shanghai")
        thread = mail.get("thread_context") or []
        return email, timezone, thread, self._payload(email, timezone, thread)

    def visible_input(self, case: dict) -> str:
        return self._prepare_input(case)[3]

    def evaluate(self, prompt: str, case: dict, complete: Callable) -> dict:
        expected = case["expected"]
        email, timezone, thread, payload = self._prepare_input(case)
        messages = [
            {"role": "system", "content": prompt + self.schema_instruction},
            {"role": "user", "content": payload},
        ]
        started = perf_counter()
        raw, verified, usage, error = None, None, None, None
        try:
            content, usage = complete(messages)
            content = content.strip()
            if content.startswith("```"):
                content = content.split("\n", 1)[1].rsplit("```", 1)[0].strip()
            result = self.models.RecruitmentExtraction.model_validate_json(content)
            raw = result.model_dump(mode="json")
            final = self.verify(email, result, thread, user_timezone=timezone)
            verified = final.model_dump(mode="json")
        except Exception as exc:
            # Provider exceptions can include headers or response bodies. Keep
            # the stable failure class, never their original messages.
            error = type(exc).__name__

        duration_ms = (perf_counter() - started) * 1000
        prediction = verified or {}
        counts = _counts(expected, prediction, self._equal)
        totals = Counter()
        for field_counts in counts.values():
            totals.update(field_counts)
        field_score = _f1(totals["tp"], totals["fp"], totals["fn"])
        category_correct = prediction.get("category") == expected["category"]
        score = 0.5 * int(category_correct) + 0.5 * (1.0 if field_score is None else field_score)
        if error:
            score = 0.0
        if error:
            feedback = f"Extraction error ({error}); score=0."
        else:
            mismatches = [
                f"{field}: expected {expected[field]!r}, predicted {prediction.get(field)!r}"
                for field, stats in counts.items() if stats["fp"] or stats["fn"]
            ]
            feedback = (
                f"Category expected={expected['category']}, predicted={prediction['category']}. "
                f"Mismatched fields: {'; '.join(mismatches) or 'none'}. Score={score:.3f}."
            )
        source = "\n".join([
            email.subject, email.sender_name or "", email.sender_address, email.body,
            *(f"{item.get('subject', '')}\n{item.get('body', '')}" for item in thread),
        ])
        return {
            "score": score,
            "prediction": verified,
            "raw_prediction": raw,
            "field_counts": counts,
            "feedback": feedback,
            "latency_ms": duration_ms,
            "input_tokens": (usage or {}).get("prompt_tokens"),
            "output_tokens": (usage or {}).get("completion_tokens"),
            "error": error,
            **self._evidence(expected, raw, verified, source),
        }


def summarize(rows: list[dict]) -> dict:
    """Aggregate a frozen prediction set without dropping failed emails."""
    category_pairs = [
        (row["case"]["expected"]["category"], (row["prediction"] or {}).get("category"))
        for row in rows
    ]
    category_metrics = {}
    for label, count in sorted(Counter(gold for gold, _ in category_pairs).items()):
        tp = sum(gold == label and output == label for gold, output in category_pairs)
        fp = sum(gold != label and output == label for gold, output in category_pairs)
        category_metrics[label] = {"support": count, "f1": _f1(tp, fp, count - tp)}

    fields = {field: Counter() for field in SCORED_FIELDS}
    overall = Counter()
    for row in rows:
        for field, counts in row["field_counts"].items():
            fields[field].update(counts)
            overall.update(counts)
    field_metrics = {
        field: {**counts, "f1": _f1(counts["tp"], counts["fp"], counts["fn"])}
        for field, counts in fields.items()
    }
    latencies = sorted(row["latency_ms"] for row in rows)

    def percentile(fraction: float) -> float | None:
        return latencies[round((len(latencies) - 1) * fraction)] if latencies else None

    evidence_counts = {key: sum(row[key] for row in rows) for key in EVIDENCE_COUNTERS}
    failures = sum(row["error"] is not None for row in rows)
    usage_rows = [
        row for row in rows if isinstance(row["input_tokens"], int) and isinstance(row["output_tokens"], int)
    ]
    return {
        "cases": len(rows),
        "failure_count": failures,
        "schema_pass_rate": _ratio(sum(row["raw_prediction"] is not None for row in rows), len(rows)),
        "field_micro_f1": _f1(overall["tp"], overall["fp"], overall["fn"]),
        "field_metrics": field_metrics,
        "missing_labeled_field_count": overall["missing"],
        "category_accuracy": _ratio(sum(gold == output for gold, output in category_pairs), len(rows)),
        "category_macro_f1": _ratio(sum(m["f1"] for m in category_metrics.values()), len(category_metrics)),
        "category_metrics": category_metrics,
        "evidence_coverage": _ratio(evidence_counts["verified_fields_with_quote"], evidence_counts["verified_evidence_fields"]),
        "unsupported_nonempty_rate": _ratio(evidence_counts["raw_unsupported_fields"], evidence_counts["raw_nonempty_fields"]),
        **evidence_counts,
        "p50_latency_ms": percentile(0.5),
        "p95_latency_ms": percentile(0.95),
        "usage_cases": len(usage_rows),
        "input_tokens": sum(row["input_tokens"] for row in usage_rows) if usage_rows else None,
        "output_tokens": sum(row["output_tokens"] for row in usage_rows) if usage_rows else None,
    }
