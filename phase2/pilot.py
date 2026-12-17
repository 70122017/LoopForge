"""Run one bounded, paired seed of the z-mail-agent Prompt benchmark."""

import argparse
from datetime import datetime, timezone
import json
from pathlib import Path

from phase2.dataset import digest, prepare_followup, prepare_pilot
from phase2.loopforge_arm import run_loopforge
from phase2.model import (
    API_BASE,
    GOAL,
    MAX_EXTRACTION_OUTPUT_TOKENS,
    MAX_PAID_REQUESTS,
    MAX_REFLECTION_OUTPUT_TOKENS,
    MODEL,
    OPT_EVALS,
    REFLECTION_CALLS,
    SMOKE_MARKER,
    DeepSeekPilot,
    LoopForgeReflection,
    ModelCallError,
    SmokeReflection,
    smoke_completion,
)
from phase2.official_arm import GEPA_VERSION, run_official_gepa
from phase2.target import MailExtractionTarget, summarize


ROOT = Path(__file__).resolve().parents[1]
ARM_LABELS = {"original": "原始 Prompt", "manual": "人工修订", "loopforge": "LoopForge", "gepa": "官方 GEPA"}


def _write_json(path: Path, data) -> None:
    path.write_text(json.dumps(data, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")


def _write_rows(path: Path, rows: list[dict]) -> None:
    path.write_text(
        "".join(json.dumps(row, ensure_ascii=False) + "\n" for row in rows),
        encoding="utf-8",
    )


def _prompt_state(prompt: str) -> dict:
    return {"status": "completed", "prompt": prompt, "candidates": []}


def _show(value, *, percent: bool = False) -> str:
    if type(value) not in (int, float):
        return "—"
    return f"{value:.1%}" if percent else f"{value:.0f}"


def _evaluation_table(run: dict, key: str) -> list[str]:
    text = [
        "| 组别 | 字段 micro-F1 | 公司召回率 | 公司漏提 / 误报 | 类别 macro-F1 | Schema 通过率 | 无依据非空字段率 | P50/P95 ms |",
        "| --- | ---: | ---: | ---: | ---: | ---: | ---: | ---: |",
    ]
    for arm, label in ARM_LABELS.items():
        metrics = run["arms"].get(arm, {}).get(key) or {}
        company = metrics.get("field_metrics", {}).get("company", {})
        tp, fn = company.get("tp", 0), company.get("fn", 0)
        recall = tp / (tp + fn) if tp + fn else None
        values = (
            _show(metrics.get("field_micro_f1"), percent=True),
            _show(recall, percent=True),
            f"{_show(company.get('missing'))} / {_show(company.get('fp'))}",
            _show(metrics.get("category_macro_f1"), percent=True),
            _show(metrics.get("schema_pass_rate"), percent=True),
            _show(metrics.get("unsupported_nonempty_rate"), percent=True),
            "/".join(_show(metrics.get(field)) for field in ("p50_latency_ms", "p95_latency_ms")),
        )
        text.append(f"| {label} | {' | '.join(values)} |")
    return text


def _report(run: dict, *, live: bool) -> str:
    counts = run["case_counts"]
    text = [
        "# z-mail-agent 邮件抽取对照试跑",
        "",
        f"模式：{'DeepSeek 真实模型' if live else '离线流程验证（合成模型输出）'}。种子：{run['seed']}。",
        f"{counts['train']} 条训练、{counts['validation']} 条选版及 "
        f"{counts['gate']} 条 LoopForge 开发验收，均为合成邮件。",
        "两种优化器的评估开销分别记账。LoopForge 启用自身的开发验收，官方 GEPA 使用验证集择优。",
        "",
    ]
    title = "未跑过的留出邮件" if counts.get("regression") else "本轮留出邮件"
    text.extend([f"## {title}（{counts['holdout']} 封）", ""])
    text.extend(_evaluation_table(run, "metrics"))
    if counts.get("regression"):
        text.extend(["", f"## 上一轮邮件的回归检查（{counts['regression']} 封）", ""])
        text.extend(_evaluation_table(run, "regression_metrics"))
    text.extend(["", f"实际模型请求：{len(run['requests'])}（上限 {run['request_limit']}）。"])
    for arm, label in ARM_LABELS.items():
        details = run["arms"].get(arm) or {"status": "not_run"}
        status = "待提供人工 Prompt" if details["status"] == "manual_prompt_missing" else details["status"]
        evaluations = details.get("optimization_evaluations", 0)
        text.append(f"- {label}：{status}，优化评估 {evaluations} 次。")
    original = run["arms"].get("original", {}).get("prompt")
    for arm in ("loopforge", "gepa"):
        selected = run["arms"].get(arm, {}).get("prompt")
        if selected and selected == original:
            text.append(f"{ARM_LABELS[arm]} 最终保留了原始 Prompt。")
    truncated = sum(entry.get("finish_reason") == "length" for entry in run["requests"])
    if truncated:
        text.append(f"有 {truncated} 次模型输出触及长度上限。")
    if run.get("blocked"):
        text.append(f"停止原因：{run['blocked']}。")
    text.extend(["", "范围：单种子、小样本的运行验证。正式对照须使用未用于本轮观察的最终用例并纳入人工组。", ""])
    return "\n".join(text)


def _past_final_ids(run_dir: Path) -> set[str]:
    exposure_log = run_dir / "live_final_cases.jsonl"
    paths = [exposure_log] if exposure_log.is_file() else sorted(run_dir.glob("*-predictions.jsonl"))
    return {
        json.loads(line)["case_id"]
        for path in paths
        for line in path.read_text(encoding="utf-8").splitlines()
        if line.strip()
    }


def _followup_split(zmail_root: Path, seed: int, previous_run: Path, output: Path):
    previous_path = previous_run / "manifest.json"
    previous = json.loads(previous_path.read_text(encoding="utf-8"))
    if previous.get("mode") != "live" or previous.get("seed") != seed:
        raise ValueError("Use a previous live run with the same optimizer seed")

    source_hashes = previous["dataset"]["source_hashes"]
    excluded = set()
    history_roots = {ROOT / "phase2_runs", previous_run.parent, output.parent}
    for directory in history_roots:
        for path in directory.glob("*/manifest.json"):
            manifest = json.loads(path.read_text(encoding="utf-8"))
            dataset = manifest.get("dataset", {})
            if manifest.get("mode") == "live" and dataset.get("source_hashes") == source_hashes:
                excluded.update(_past_final_ids(path.parent))

    split, dataset_manifest = prepare_followup(zmail_root, seed, previous, excluded)
    dataset_manifest["previous_live_manifest"] = str(previous_path)
    return split, dataset_manifest, previous


def _request_limit(split: dict[str, list[dict]]) -> int:
    if "regression" not in split:
        return MAX_PAID_REQUESTS
    train, validation, gate = (len(split[key]) for key in ("train", "validation", "gate"))
    # One LoopRunner round (baseline, two children, gate and three model proposals).
    loopforge = 3 * (train + validation) + 2 * gate + 3
    # One official GEPA iteration (seed valset, parent/child minibatches, valset and reflection).
    gepa = 2 * validation + 2 * min(3, train) + 1
    return loopforge + gepa + len(ARM_LABELS) * (len(split["holdout"]) + len(split["regression"]))


def run_pilot(zmail_root: Path, output: Path, *, seed: int, live: bool,
              manual_prompt: Path | None, previous_run: Path | None = None) -> dict:
    if previous_run is not None and manual_prompt is None:
        raise ValueError("A four-arm follow-up requires a human-edited prompt file")
    target = MailExtractionTarget(zmail_root)
    original = target.starting_prompt
    manual = manual_prompt.read_text(encoding="utf-8") if manual_prompt else None
    if manual is not None and (not manual.strip() or manual.strip() == original.strip()):
        raise ValueError("Provide a nonempty human-tuned prompt that differs from the original")

    source_paths = (
        "recruitment/agents.py", "recruitment/models.py", "recruitment/redaction.py",
        "recruitment/time_semantics.py", "recruitment/normalization.py", "evals/common.py",
        "recruitment/prompts/understanding.md",
    )
    source_hashes = {name: digest((zmail_root / name).read_bytes()) for name in source_paths}
    if previous_run is None:
        split, dataset_manifest = prepare_pilot(zmail_root, seed)
    else:
        split, dataset_manifest, previous = _followup_split(zmail_root, seed, previous_run, output)
        if previous.get("source_hashes") != source_hashes:
            raise ValueError("The original prompt or extraction source differs from the previous run")
    request_limit = _request_limit(split)
    counts = {name: len(cases) for name, cases in split.items()}
    output.mkdir(parents=True, exist_ok=False)
    model = DeepSeekPilot(ROOT / ".env", request_limit=request_limit) if live else None
    requests = model.ledger if model else []
    result = {"seed": seed, "arms": {}, "requests": requests,
              "case_counts": counts, "request_limit": request_limit}
    arms = result["arms"]
    arms["original"] = _prompt_state(original)
    arms["manual"] = _prompt_state(manual) if manual else {"status": "manual_prompt_missing"}
    print(f"Pilot output: {output}", flush=True)

    _write_json(output / "manifest.json", {
        "mode": "live" if live else "offline_smoke",
        "seed": seed,
        "dataset": dataset_manifest,
        "source_hashes": source_hashes,
        "original_prompt_sha256": digest(original),
        "manual_prompt_sha256": digest(manual) if manual else None,
        "target_model": MODEL if live else "deterministic-offline-fixture",
        "provider_base": API_BASE if live else None,
        "target_temperature": 0.0 if live else None,
        "thinking_disabled": live,
        "provider_seed_sent": False,
        "gepa_version": GEPA_VERSION,
        "optimization_target_limit_per_arm": OPT_EVALS,
        "reflection_limit_per_arm": REFLECTION_CALLS,
        "request_limit": request_limit,
        "max_output_tokens_per_extraction": MAX_EXTRACTION_OUTPUT_TOKENS,
        "max_output_tokens_per_reflection": MAX_REFLECTION_OUTPUT_TOKENS,
        "goal": GOAL,
    })
    (output / "original.md").write_text(original, encoding="utf-8")

    def evaluate(prompt: str, case: dict, phase: str) -> dict:
        def complete(messages):
            if model:
                return model.complete(phase, messages, json_mode=True)
            return smoke_completion(prompt, case)

        return target.evaluate(prompt, case, complete)

    def optimize(arm: str):
        seen = 0
        optimization_ids = {
            case["case_id"] for part in ("train", "validation", "gate") for case in split[part]
        }

        def evaluate_for_arm(prompt, case):
            nonlocal seen
            if model and model.blocked:
                raise ModelCallError(model.blocked)
            if case["case_id"] not in optimization_ids or case["mail"]["split"] != "development":
                raise ValueError("A final evaluation case reached an optimizer")
            if seen >= OPT_EVALS:
                raise ModelCallError("Optimization sample budget exhausted")
            seen += 1
            item = evaluate(prompt, case, f"{arm}:development")
            return item

        def official_reflection(prompt_or_messages):
            if not model:
                return f"```\n{original}\n\n{SMOKE_MARKER} GEPA\n```"
            messages = ([{"role": "user", "content": prompt_or_messages}]
                        if isinstance(prompt_or_messages, str) else prompt_or_messages)
            content, _usage = model.complete(
                "gepa:reflection", [{"role": "system", "content": GOAL}, *messages],
                json_mode=False, temperature=0.3,
            )
            if not content.strip():
                raise ModelCallError("GEPA reflection returned empty or truncated output")
            return content

        common = dict(seed_prompt=original, train=split["train"], validation=split["validation"],
                      evaluate=evaluate_for_arm, run_dir=output / arm, seed=seed)
        print(f"Starting {arm} optimizer", flush=True)
        if arm == "loopforge":
            reflection = LoopForgeReflection(model) if model else SmokeReflection()
            entry = run_loopforge(**common, gate=split["gate"], reflection=reflection,
                                  visible_input=target.visible_input)
        else:
            entry = run_official_gepa(**common, reflection=official_reflection,
                                      max_evals=OPT_EVALS, max_iterations=1)
        entry["optimization_evaluations"] = seen
        return entry

    try:
        for arm in ("loopforge", "gepa"):
            if model and model.blocked:
                result["blocked"] = model.blocked
                break
            try:
                arms[arm] = optimize(arm)
            except (ModelCallError, ValueError, RuntimeError) as exc:
                if not live:
                    raise
                arms[arm] = {"status": "failed", "failure": type(exc).__name__}
                print(f"{arm} stopped: {type(exc).__name__}", flush=True)
        if model and model.blocked:
            result["blocked"] = model.blocked

        selections = {arm: details for arm, details in arms.items() if details["status"] == "completed"}
        frozen = {}
        for arm, details in selections.items():
            prompt = details["prompt"]
            frozen[arm] = digest(prompt)
            (output / f"{arm}-final.md").write_text(prompt, encoding="utf-8")
        _write_json(output / "frozen_prompts.json", frozen)

        partitions = [("holdout", "metrics", "predictions")]
        if "regression" in split:
            partitions.append(("regression", "regression_metrics", "regression-predictions"))
            if set(selections) != set(ARM_LABELS):
                result.setdefault("blocked", "All four prompts must be ready before final evaluation")
        exposed = set()
        for partition, metrics_key, filename in partitions:
            for arm, details in selections.items():
                if result.get("blocked") or (model and model.blocked):
                    break
                print(f"Evaluating {arm} on {len(split[partition])} {partition} cases", flush=True)
                rows = []
                for case in split[partition]:
                    case_id = case["case_id"]
                    if model and not model.blocked and case_id not in exposed:
                        with (output / "live_final_cases.jsonl").open("a", encoding="utf-8") as handle:
                            handle.write(json.dumps({"case_id": case_id, "partition": partition}) + "\n")
                        exposed.add(case_id)
                    outcome = evaluate(details["prompt"], case, f"{arm}:{partition}")
                    rows.append({**outcome, "case": case})
                details[metrics_key] = summarize(rows)
                _write_rows(output / f"{arm}-{filename}.jsonl", [
                    {**{key: value for key, value in row.items() if key != "case"},
                     "case_id": row["case"]["case_id"], "expected": row["case"]["expected"]}
                    for row in rows
                ])
        if model and model.blocked:
            result["blocked"] = model.blocked
    finally:
        if model:
            model.close()
        _write_json(output / "results.json", result)
        (output / "report.md").write_text(_report(result, live=live), encoding="utf-8")

    if not live:
        if not arms["loopforge"]["candidates"] or not arms["gepa"]["proposals"]:
            raise RuntimeError("Offline smoke must exercise both real optimizers' candidate creation")
    return result


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--zmail-root", type=Path, default=ROOT.parent / "z-mail-agent")
    parser.add_argument("--out", type=Path)
    parser.add_argument("--seed", type=int, default=0)
    parser.add_argument("--manual-prompt", type=Path)
    parser.add_argument("--previous-run", type=Path,
                        help="Use a prior live run's holdout as a separate regression set")
    parser.add_argument("--live", action="store_true")
    parser.add_argument("--confirm-cost", action="store_true")
    args = parser.parse_args()
    if args.live and not args.confirm_cost:
        parser.error("Live calls require --live --confirm-cost")
    if args.previous_run and (not args.manual_prompt or not args.manual_prompt.is_file()):
        parser.error("A four-arm follow-up requires an existing --manual-prompt file")
    timestamp = datetime.now(timezone.utc).strftime("%Y%m%dT%H%M%S%fZ")
    mode = "live" if args.live else "offline"
    output = args.out or ROOT / "phase2_runs" / f"{mode}-{timestamp}"
    result = run_pilot(args.zmail_root.resolve(), output.resolve(), seed=args.seed,
                       live=args.live, manual_prompt=args.manual_prompt,
                       previous_run=args.previous_run.resolve() if args.previous_run else None)
    print(f"Report: {output / 'report.md'}", flush=True)
    automated_arms = ("loopforge", "gepa")
    failed = any(result["arms"].get(arm, {}).get("status") != "completed" for arm in automated_arms)
    return int(bool(result.get("blocked")) or failed)


if __name__ == "__main__":
    raise SystemExit(main())
