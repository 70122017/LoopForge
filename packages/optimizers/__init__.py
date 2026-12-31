"""Explicit optimizer selection. Importing the API never requires the optional GEPA extra."""

import hashlib
import json
from importlib import import_module, metadata
from typing import Literal

from pydantic import BaseModel, ConfigDict, Field, model_validator

GEPA_VERSION = "0.1.4"
SKILLOPT_VERSION = "0.2.0"


def check_skillopt():
    """Keep the optional trainer out of the server process."""
    try:
        installed = metadata.version("skillopt")
    except metadata.PackageNotFoundError as exc:
        raise ValueError(f"未安装官方 SkillOpt，请安装 skillopt=={SKILLOPT_VERSION}") from exc
    if installed != SKILLOPT_VERSION:
        raise ValueError(f"需要 skillopt=={SKILLOPT_VERSION}，当前为 {installed}")


def load_gepa():
    try:
        installed = metadata.version("gepa")
        if installed != GEPA_VERSION:
            raise ValueError(f"官方优化器要求 gepa=={GEPA_VERSION}，当前为 {installed}")
        return import_module("gepa")
    except (metadata.PackageNotFoundError, ImportError) as exc:
        raise ValueError(f"官方优化器不可用，请安装 gepa=={GEPA_VERSION} 及其依赖") from exc


class AcceptanceBudget(BaseModel):
    """One pool for the entire cohort, separate from each arm's search."""

    model_config = ConfigDict(extra="forbid", strict=True)

    max_target_calls: int = Field(gt=0)
    max_tokens: int = Field(gt=0)
    max_seconds: int = Field(gt=0)


class TrainingReview(BaseModel):
    """One-based positions within the ordered development split, never global DB IDs."""

    model_config = ConfigDict(extra="forbid", strict=True)

    version: str = Field(pattern=r"^[a-zA-Z0-9_-]{1,64}$")
    excluded_positions: list[int] = Field(min_length=1)
    fingerprint: str = Field(pattern=r"^[a-f0-9]{64}$")

    @staticmethod
    def signature(version, positions, rows):
        data = json.dumps([version, positions, rows], ensure_ascii=False, separators=(",", ":"))
        return hashlib.sha256(data.encode()).hexdigest()

    def eligible(self, train):
        positions = self.excluded_positions
        if (
            positions != sorted(set(positions))
            or positions[0] < 1
            or positions[-1] > len(train)
            or len(positions) >= len(train)
        ):
            raise ValueError("复核排除项必须是有序、不重复的开发题序号，并保留可用开发题")
        rows = [(row.question, row.expected_answer) for row in train]
        if self.signature(self.version, positions, rows) != self.fingerprint:
            raise ValueError("复核版本、排除项或开发题内容和顺序发生了变化")
        return [row for i, row in enumerate(train, 1) if i not in positions]


class OptimizerPlan(BaseModel):
    model_config = ConfigDict(extra="forbid", strict=True)

    engine: Literal["legacy", "gepa", "skillopt"]
    selection: Literal["pareto", "current_best"] | None = None
    reflection: Literal["standard", "contrastive"] = "standard"
    max_target_calls: int | None = Field(default=None, gt=0)
    max_optimizer_calls: int | None = Field(default=None, gt=0)
    defer_locked: bool = False
    acceptance_budget: AcceptanceBudget | None = None
    training_review: TrainingReview | None = None
    protected_text: list[str] = Field(default_factory=list)
    skillopt_profile: Literal["official_defaults", "legacy"] | None = None
    failure_only: bool = False
    skill_update_mode: Literal["patch", "rewrite_from_suggestions"] = "patch"
    skillopt_prompt_profile: Literal["official", "evidence_v1"] = "official"
    verify_suggestions: bool = False
    repeat_mode: Literal["off", "diagnostic", "feedback"] = "off"
    history_probes: bool = False
    mixed_case_count: int = Field(default=0, ge=0)
    train_batch_size: int | None = Field(default=None, gt=0)
    skill_aware: bool = False
    # None keeps the release wheel. Explicit booleans compare one pinned source build.
    skill_aware_gate_appendix: bool | None = None

    @model_validator(mode="after")
    def check_selection(self):
        if self.engine == "skillopt":
            # Only explicit experimental knobs select the older protocol. Resource
            # limits, the business document and user-protected text are independent.
            custom = (
                self.skill_aware
                or self.failure_only
                or self.skill_update_mode != "patch"
                or self.skillopt_prompt_profile != "official"
                or self.verify_suggestions
                or self.train_batch_size is not None
            )
            if self.skillopt_profile is None:
                self.skillopt_profile = "legacy" if custom else "official_defaults"
            if custom and self.skillopt_profile == "official_defaults":
                raise ValueError("官方默认配置与自定义实验参数冲突")
        elif self.skillopt_profile is not None:
            raise ValueError("skillopt_profile 仅适用于 SkillOpt")
        if self.skill_aware_gate_appendix is not None and not self.skill_aware:
            raise ValueError("附录联合验证需要开启 skill_aware")
        if self.skill_aware and self.engine != "skillopt":
            raise ValueError("技能感知反思仅用于 SkillOpt")
        if self.train_batch_size is not None and self.engine != "skillopt":
            raise ValueError("动态开发批次仅用于 SkillOpt")
        if self.verify_suggestions and self.engine != "skillopt":
            raise ValueError("逐建议试跑仅用于 SkillOpt")
        if (self.repeat_mode != "off" or self.history_probes) and not self.verify_suggestions:
            raise ValueError("开发复测和历史样本需要逐建议验证")
        if self.history_probes and self.train_batch_size is None:
            raise ValueError("历史样本需要动态开发批次")
        if self.mixed_case_count and not self.verify_suggestions:
            raise ValueError("混合题需要开启逐建议试跑")
        if self.skillopt_prompt_profile != "official" and self.engine != "skillopt":
            raise ValueError("SkillOpt 反思与合并提示仅适用于 SkillOpt")
        if self.skill_update_mode != "patch" and self.engine != "skillopt":
            raise ValueError("全文重写只适用于 SkillOpt")
        if self.failure_only and self.engine != "skillopt":
            raise ValueError("仅失败题反思只适用于 SkillOpt")
        if self.protected_text and self.engine != "skillopt":
            raise ValueError("正文保护只适用于 SkillOpt")
        if any(not text.strip() for text in self.protected_text):
            raise ValueError("每条受保护原文必须为非空文本")
        if self.acceptance_budget and not self.defer_locked:
            raise ValueError("独立验收预算仅适用于延后统一验收")
        if self.training_review and not self.acceptance_budget:
            raise ValueError("开发题复核需要明确分区并延后统一验收")
        if self.engine == "skillopt" and self.defer_locked:
            raise ValueError("SkillOpt 使用原站单次验收，不支持 GEPA 分组延后验收")
        if self.engine != "gepa" and self.selection is not None:
            raise ValueError("仅官方 GEPA 支持选择父版本策略")
        if self.engine == "gepa" and self.selection is None:
            self.selection = "pareto"
        if self.reflection == "contrastive" and self.selection != "pareto":
            raise ValueError("正反案例反思只支持官方 GEPA Pareto")
        if self.reflection == "contrastive" and self.defer_locked:
            raise ValueError("正反案例反思不能混入 G02 的三组冻结验收")
        return self

    def validate_task(self, mode, artifact, adapter, grader, count):
        if mode != "optimize":
            raise ValueError("优化器配置只适用于自动迭代")
        if self.engine == "skillopt":
            if artifact not in {"prompt", "skill"} or adapter != "llm_classifier":
                raise ValueError("SkillOpt 仅支持模型直答的 Prompt 或固定加载的 Skill 正文")
        elif artifact != "prompt" or adapter != "llm_classifier":
            raise ValueError("优化器对照仅支持无工具 Prompt 和模型直答")
        if not grader or grader.kind not in {"exact", "json", "strict_json", "numeric", "rules"}:
            raise ValueError("优化器对照需要确定性评分，不支持模型裁判或工具轨迹")
        if count < 6:
            raise ValueError("优化器对照至少需要 6 道独立题目，以分离开发、验证和锁定验收")
        if self.engine == "gepa":
            load_gepa()
        if self.engine == "skillopt":
            check_skillopt()
            if (
                self.skillopt_profile == "official_defaults"
                or self.skill_aware_gate_appendix is not None
            ):
                from packages.optimizers.skillopt_runtime import source_bytes

                source_bytes()
