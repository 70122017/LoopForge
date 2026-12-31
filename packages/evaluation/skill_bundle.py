"""Offline task packs. No provider, historical checkpoint or example data dependencies."""

import json
import re
from pathlib import Path
from typing import Literal

import yaml
from pydantic import BaseModel, ConfigDict, Field

from .agent_delivery import digest
from .comparison import (
    Candidate,
    Case,
    EvaluationResult,
    Plan,
    TrialKey,
    fingerprint,
    review,
    score_file,
    score_text,
)
from .graders import Grader
from .harness import EDGES, MODES, Task, summarize


def distinct(items):
    if len(dict(items)) != len(items):
        raise ValueError("duplicate key")
    return dict(items)


class UniqueLoader(yaml.SafeLoader):
    def construct_mapping(self, node, deep=False):
        return distinct(self.construct_pairs(node, deep=deep))


def parse(text):
    obj = json.loads(text, object_pairs_hook=distinct)
    fingerprint(obj)  # reject nonfinite numbers even in nested inputs
    return obj


def lines(path):
    for number, text in enumerate(path.read_text().splitlines(), 1):
        try:
            yield parse(text)
        except ValueError as err:
            raise ValueError(f"{path.name}:{number}: {err}") from err


def encode(obj):
    return json.dumps(obj, ensure_ascii=False, allow_nan=False)


class Strict(BaseModel):
    model_config = ConfigDict(strict=True, extra="forbid", frozen=True)


class Config(Strict):
    version: Literal[1]
    business: str = Field(pattern=r"^[a-z][a-z0-9_-]*$")
    repeats: int = Field(gt=0)
    model: str = Field(min_length=1)
    grader: Literal["strict_json", "json", "numeric", "exact", "rules", "custom"]
    abs_tol: float = 0
    rel_tol: float = 0


class Item(Strict):
    id: str = Field(pattern=r"^[a-z0-9][a-z0-9_-]*$")
    family: str = Field(min_length=1)
    prompt: str = Field(min_length=1)
    input: dict
    expected: object
    should_trigger: bool


class Response(Strict):
    case: str
    repeat: int
    candidate: Literal["A", "B", "C", "D"]
    contract: str
    answer: str


class Bundle:
    def __init__(self, root: Path, *, trust_evaluator=False):
        def read(name):
            path = root / name
            if path.is_symlink() or not path.is_file():
                raise ValueError(f"expected local file: {name}")
            return path.read_bytes().decode("utf-8")

        config = read("config.yaml")
        cfg = self.config = Config.model_validate(yaml.load(config, Loader=UniqueLoader))
        self.skill = read("SKILL.md")
        front = re.fullmatch(r"---\n(.*?)\n---\n(.+)", self.skill, re.DOTALL)
        if not front or not front[2].strip():
            raise ValueError("missing Skill front matter or body")
        meta = yaml.load(front[1], Loader=UniqueLoader)
        if (
            not isinstance(meta, dict)
            or not all(
                isinstance(meta.get(k), str) and meta[k].strip() for k in ("name", "description")
            )
            or not re.fullmatch(r"[a-z][a-z0-9]*(?:-[a-z0-9]+)*", meta["name"])
        ):
            raise ValueError("invalid Skill name or description")
        self.name = meta["name"]
        if "-opencode-" in self.name:
            raise ValueError("reserved job delimiter")
        self.manifest = {"config.yaml": digest(config), "SKILL.md": digest(self.skill)}
        self.custom = self.grader = None
        if cfg.grader != "numeric" and (cfg.abs_tol or cfg.rel_tol):
            raise ValueError("tolerances require numeric grading")
        if cfg.grader == "custom":
            if not trust_evaluator:
                raise ValueError("review evaluator.py before using --trust-evaluator")
            code = read("evaluator.py")
            self.manifest["evaluator.py"] = digest(code)
            scope = {"__name__": "local_evaluator"}
            exec(compile(code, "evaluator.py", "exec"), scope)  # noqa: S102 - explicit trusted local plugin
            self.custom = scope["grade"]
            if not callable(self.custom):
                raise ValueError("expected grade(answer, expected)")
        elif cfg.grader != "strict_json":
            self.grader = Grader(kind=cfg.grader, abs_tol=cfg.abs_tol, rel_tol=cfg.rel_tol)
        dataset = read("dataset.jsonl")
        self.manifest["dataset.jsonl"] = digest(dataset)
        self.grader_sha = fingerprint([cfg.model_dump(), self.manifest.get("evaluator.py")])
        self.items = {}
        self.tasks = {}
        for n, line in enumerate(dataset.splitlines(), 1):
            try:
                row = Item.model_validate(parse(line))
                if row.id in self.items or not row.family.strip() or not row.prompt.strip():
                    raise ValueError("duplicate ID or blank family/prompt")
                if cfg.grader == "strict_json" and (
                    not isinstance(row.expected, dict)
                    or not row.expected
                    or any(isinstance(v, (dict, list)) for v in row.expected.values())
                ):
                    raise ValueError("strict_json requires a nonempty flat object")
                if self.grader:
                    self.grader.reference(self.reference(row))
            except ValueError as exc:
                raise ValueError(f"dataset.jsonl:{n}: {exc}") from exc
            self.items[row.id] = row
            self.tasks[row.id] = Task(
                row.prompt, json.dumps(row.input, ensure_ascii=False, indent=2), self.skill
            )
        if not self.items:
            raise ValueError("empty dataset")

    def reference(self, row):
        if self.config.grader in ("exact", "numeric") and isinstance(row.expected, str):
            return row.expected
        if self.config.grader == "exact":
            raise ValueError("exact requires a text reference")
        return encode(row.expected)

    def plan(self, mode):
        cfg = self.config
        cases = tuple(
            Case(
                cfg.business,
                "execution",
                r.id,
                r.family,
                fingerprint([r.prompt, self.tasks[r.id].input_json]),
                fingerprint(r.expected),
                self.grader_sha,
                r.should_trigger,
            )
            for r in self.items.values()
        )
        candidates = tuple(
            Candidate(arm, {cfg.business: None if arm in "AC" else digest(self.skill)})
            for arm in MODES
        )
        return Plan(
            cases,
            candidates,
            cfg.repeats,
            {
                "model": cfg.model,
                "mode": mode,
                "execution_modes": MODES,
                "tools": {k: v["tools"] for k, v in MODES.items()},
                "permissions": "offline",
                "requests": 0,
                "micro_cny": 0,
                "manifest": self.manifest,
            },
            EDGES,
        )

    def score(self, key, contract, answer, *, official=None, **meta):
        row = self.items[key.case]
        gold = row.expected
        if self.custom:
            ok = self.custom(answer, parse(encode(gold)))
            if type(ok) is not bool:
                raise ValueError("custom grader must return bool")
            result = EvaluationResult(key, contract, ok, **meta)
        elif self.grader:
            result = score_text(key, contract, self.grader, answer, self.reference(row), **meta)
        else:
            try:
                obj = parse(answer)
                if len(answer.encode()) > 4096:
                    obj = None
            except (ValueError, RecursionError):
                obj = None
            if official is None:
                official = (
                    isinstance(obj, dict)
                    and obj.keys() == gold.keys()
                    and all(type(obj[k]) is type(v) and obj[k] == v for k, v in gold.items())
                )
            result = score_file(key, contract, obj, gold, official=official, **meta)
        result.answer_sha = fingerprint(gold)
        result.grader_sha = self.grader_sha
        return result


def imported(bundle, plan, responses):
    for raw in responses:
        r = Response.model_validate(raw)
        key = TrialKey(bundle.config.business, "execution", r.case, r.repeat, r.candidate)
        if r.case not in bundle.items:
            raise ValueError("unknown case")
        yield bundle.score(key, r.contract, r.answer, source="imported")


def report(plan, results, tools):
    checked = review(plan, results)
    summary = summarize(checked, tools)
    summary["external_calls_this_run"] = 0
    if plan.context["mode"] == "imported":
        # A pasted answer is not proof of a successful tool call.
        for arm in ("C", "D"):
            for name in ("tools", "routing", "file", "reply"):
                summary["candidates"][arm].pop(name, None)
    return summary
