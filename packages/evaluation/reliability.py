"""Advisory readback validation. No filesystem, dataset, oracle or model access."""

from dataclasses import dataclass
from typing import Literal

import yaml
from jsonschema import Draft202012Validator, validators
from pydantic import Field, TypeAdapter

from .agent_delivery import Guidance, digest
from .skill_bundle import Strict, UniqueLoader, parse

Mode = Literal["baseline", "readback", "checked"]
MODES = ("baseline", "readback", "checked")
# Match the existing verifier: an integer cannot be 1.0 or True.
Validator = validators.extend(
    Draft202012Validator,
    type_checker=Draft202012Validator.TYPE_CHECKER.redefine("integer", lambda _, v: type(v) is int),
)


def instruction(mode: Mode):
    if mode not in MODES:
        raise ValueError("unknown delivery mode")
    if mode == "baseline":
        return ""
    prompt = Guidance(readback=True).prompt()
    if mode == "checked":
        prompt += "\n回读后，独立校验工具会附上检查结果。按提示复核原始输入，自行决定是否改写。检查通过仍须核对业务计算。"
    return prompt


class Rule(Strict):
    input_matches: dict = Field(default_factory=dict)
    when: dict = Field(default_factory=dict)
    require: dict
    hint: str = Field(min_length=1, max_length=240)


class Profile(Strict):
    fields: dict[str, dict] = Field(min_length=1)
    rules: list[Rule] = Field(default_factory=list)


def local_only(node):
    if isinstance(node, dict):
        if any(k.startswith("$") for k in node):
            raise ValueError("only inline JSON schemas are supported")
        for value in node.values():
            local_only(value)
    elif isinstance(node, list):
        for value in node:
            local_only(value)


def public_checks(text):
    profiles = TypeAdapter(list[Profile]).validate_python(yaml.load(text, Loader=UniqueLoader))
    for profile in profiles:
        if not all(field.strip() for field in profile.fields):
            raise ValueError("empty field")
        schemas = list(profile.fields.values())
        for rule in profile.rules:
            schemas.extend([rule.input_matches, rule.when, rule.require])
        for schema in schemas:
            local_only(schema)
            Validator.check_schema(schema)
    return profiles


@dataclass(frozen=True)
class ValidationTool:
    profile: Profile | None
    inputs: dict

    @classmethod
    def bind(cls, profiles, prompt, inputs):
        matches = [p for p in profiles if all(name in prompt for name in p.fields)]
        # Never guess an output contract using the submitted value or a reference answer.
        return cls(matches[0] if len(matches) == 1 else None, inputs)

    def inspect(self, raw):
        if raw is None:
            return {"status": "unverified", "issues": ["没有确认最新文件，请单独完整回读。"]}
        issues = self._errors(raw)
        return {
            "status": "flagged" if issues else "clear" if self.profile else "format_only",
            "file_sha256": digest(raw),
            "issues": issues,
        }

    def _errors(self, raw):
        if len(raw.encode()) > 4096:
            return ["文件超过 4096 字节。"]
        try:
            obj = parse(raw)
        except (ValueError, RecursionError):
            return ["请检查 JSON 语法、重复键和非有限数值。"]
        if (
            not isinstance(obj, dict)
            or not obj
            or any(isinstance(v, (list, dict)) for v in obj.values())
        ):
            return ["交付物须为非空的平面 JSON 对象。"]
        if self.profile is None:
            return []
        fields = self.profile.fields
        errors = []
        if obj.keys() - fields.keys():
            errors.append("包含任务未要求的字段。")
        for name, schema in fields.items():
            if name not in obj:
                errors.append(f"缺少字段 {name}。")
            elif not Validator(schema).is_valid(obj[name]):
                errors.append(f"字段 {name} 不符合约束 {schema}。")
        if errors:
            return errors
        return [
            rule.hint
            for rule in self.profile.rules
            if Validator(rule.input_matches).is_valid(self.inputs)
            and Validator(rule.when).is_valid(obj)
            and not Validator(rule.require).is_valid(obj)
        ]
