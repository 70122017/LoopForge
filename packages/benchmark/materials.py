"""Freeze public tasks, private grading keys and the five controlled conditions."""

from __future__ import annotations

import hashlib
import json
import random
import re
from pathlib import Path
from typing import Literal

from pydantic import BaseModel, ConfigDict, Field, PositiveInt

from .grading import reference_levels, valid_answer

GROUPS = {
    "A": ("direct", "P0", None),
    "B": ("direct", "P1", None),
    "C": ("harness", "P0", None),
    "D": ("harness", "P0", "v1"),
    "E": ("harness", "P0", "v2"),
}
TOOLS = ["inspect", "verify"]
SOURCE = "offline_simulation"


def canonical(value) -> str:
    return json.dumps(
        value, sort_keys=True, ensure_ascii=False, separators=(",", ":"), allow_nan=False
    )


def digest(value) -> str:
    data = value if isinstance(value, bytes) else canonical(value).encode()
    return hashlib.sha256(data).hexdigest()


def unique_object(pairs):
    result = {}
    for key, value in pairs:
        if key in result:
            raise ValueError("Duplicate JSON key")
        result[key] = value
    return result


def load(path: Path):
    return json.loads(path.read_bytes(), object_pairs_hook=unique_object)


class Strict(BaseModel):
    model_config = ConfigDict(extra="forbid", strict=True)


class Config(Strict):
    mode: Literal["offline"]
    seed: int
    repeats: PositiveInt
    model: Literal["synthetic-fixture-v1"]
    max_calls: PositiveInt
    max_tokens: PositiveInt
    max_seconds: PositiveInt
    timeout_ms: PositiveInt
    datasets: list[str] = Field(min_length=1)
    answers: str
    prompts: dict[Literal["P0", "P1"], str]
    skills: dict[Literal["v1", "v2"], str]


class Case(Strict):
    case_id: str = Field(pattern=r"^[a-zA-Z0-9_-]+$")
    family_id: str = Field(min_length=1)
    split: Literal["dev", "validation", "holdout"]
    input: dict


class Dataset(Strict):
    dataset_id: str = Field(min_length=1)
    task_type: Literal["levels", "minutes"]
    grader_id: str
    rules: str = Field(min_length=1)
    output_schema: dict
    cases: list[Case] = Field(min_length=1)


class Bars(Strict):
    high: list[int] = Field(min_length=1)
    low: list[int] = Field(min_length=1)
    last_close: int
    closed_count: PositiveInt | None = None


class Minutes(Strict):
    text: str = Field(min_length=1)


class Key(Strict):
    tools: Literal["optional", "required", "forbidden"]
    expected: dict


def visible_input(kind, data):
    if kind == "minutes":
        return Minutes.model_validate(data).model_dump()
    bars = Bars.model_validate(data)
    n = bars.closed_count or len(bars.high)
    if len(bars.high) != len(bars.low) or n > len(bars.high):
        raise ValueError("Invalid bar window")
    high, low = bars.high[:n], bars.low[:n]
    if any(h < l for h, l in zip(high, low)) or not low[-1] <= bars.last_close <= high[-1]:
        raise ValueError("Invalid closed prices")
    return {"high": high, "low": low, "last_close": bars.last_close}


def local(root: Path, name: str, suffix: str = "") -> Path:
    path = root / name
    if (
        Path(name).is_absolute()
        or not path.resolve().is_relative_to(root.resolve())
        or any(part.startswith(".") for part in Path(name).parts)
        or path.is_symlink()
        or path.suffix != suffix
    ):
        raise ValueError("Invalid benchmark material path")
    return path


def skill_files(root, name):
    directory = local(root, name)
    files = {}
    for path in sorted(directory.rglob("*")):
        if path.is_symlink():
            raise ValueError("Skill links are not allowed")
        if path.is_file():
            rel = path.relative_to(directory).as_posix()
            if path.suffix not in {".md", ".txt", ".json"}:
                raise ValueError("Offline skills only support text materials")
            files[rel] = local(directory, rel, path.suffix).read_bytes().decode()
    if not files.get("SKILL.md", "").strip():
        raise ValueError("Missing SKILL.md")
    return files


def freeze(path: Path) -> dict:
    cfg = Config.model_validate(load(path))
    root = path.parent
    if set(cfg.prompts) != {"P0", "P1"} or set(cfg.skills) != {"v1", "v2"}:
        raise ValueError("Expected P0, P1 and both skills")
    prompts = {k: local(root, v, ".md").read_bytes().decode() for k, v in cfg.prompts.items()}
    skills = {k: skill_files(root, v) for k, v in cfg.skills.items()}
    if not all(p.strip() for p in prompts.values()):
        raise ValueError("Empty prompt")
    keys = load(local(root, cfg.answers, ".json"))
    cases, answers, families, seen = {}, {}, {}, set()
    for name in cfg.datasets:
        ds = Dataset.model_validate(load(local(root, name, ".json")))
        if ds.grader_id != f"{ds.task_type}-v1":
            raise ValueError("Unknown grader")
        for case in ds.cases:
            cid = case.case_id
            family = (ds.dataset_id, case.family_id)
            if families.setdefault(family, case.split) != case.split:
                raise ValueError("Family crosses dataset splits")
            data = visible_input(ds.task_type, case.input)
            identity = digest([ds.task_type, data])
            if cid in cases or identity in seen:
                raise ValueError("Duplicate case or visible input")
            seen.add(identity)
            if cid not in keys:
                raise ValueError(f"Missing grading key for {cid}")
            key = Key.model_validate(keys[cid])
            if not valid_answer(ds.task_type, key.expected):
                raise ValueError(f"Invalid grading key for {cid}")
            if ds.task_type == "levels" and key.expected != reference_levels(data):
                raise ValueError(f"Grading key disagrees with reference for {cid}")
            public = {
                "task_type": ds.task_type,
                "rules": ds.rules,
                "output_schema": ds.output_schema,
                "input": data,
            }
            cases[cid] = {
                "dataset_id": ds.dataset_id,
                "case_id": cid,
                "family_id": case.family_id,
                "split": case.split,
                "grader_id": ds.grader_id,
                "public": public,
                "input_sha256": digest(public),
            }
            answers[cid] = key.model_dump()
    frozen = {
        "config": cfg.model_dump(),
        "prompts": prompts,
        "skills": skills,
        "cases": cases,
        "keys": answers,
    }
    if re.search(
        r"(?i)bearer\s+\S+|sk-[a-z0-9_-]{12,}|(?:password|api[_-]?key|authorization)\W{1,8}\w+",
        canonical(frozen),
    ):
        raise ValueError("Remove sensitive data from benchmark fixtures")
    return frozen


def versions(frozen):
    return {
        group: {
            "profile": profile,
            "prompt": prompt,
            "skill": skill,
            "prompt_sha256": digest(frozen["prompts"][prompt].encode()),
            "skill_sha256": digest(frozen["skills"][skill]) if skill else None,
            "tools": TOOLS if profile == "harness" else [],
        }
        for group, (profile, prompt, skill) in GROUPS.items()
    }


def schedule(frozen):
    cfg = frozen["config"]
    rng = random.Random(cfg["seed"])
    ids = sorted(frozen["cases"])
    for repeat in range(1, cfg["repeats"] + 1):
        rng.shuffle(ids)
        for cid in ids:
            arms = list(GROUPS)
            rng.shuffle(arms)
            for group in arms:
                yield group, cid, repeat
