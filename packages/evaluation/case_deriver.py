"""Test case auto-derivation from seed cases.

Generates variants through synonym replacement, expression style changes,
term substitution, and boundary conditions.

Per D11: user provides seed cases, platform auto-derives more.
Per D12: derived cases inherit expected answers and metadata from seeds.
Per D14: confidence-based tiering (high-confidence → main set, low → observation).
"""

import random
from dataclasses import dataclass
from typing import ClassVar


@dataclass
class DerivedCase:
    """A test case derived from a seed case."""
    question: str
    expected_answer: str
    derivation_method: str
    confidence: float
    inferred_intent: str | None = None
    inferred_target_fields: dict | None = None
    inferred_tool_params: dict | None = None


class CaseDeriver:
    """Generates test case variants from seed cases.

    Supports multiple derivation strategies with configurable confidence.
    """

    # Synonym mappings for Chinese financial domain
    SYNONYMS: ClassVar[dict[str, list[str]]] = {
        "查询": ["查", "看一下", "帮我看看", "查一下", "查询一下"],
        "多少": ["是多少", "有多少", "多少笔", "什么数量"],
        "成交": ["交易", "买卖", "撮合", "成交情况"],
        "中介": ["经纪人", "中介机构", "中介渠道"],
        "债券": ["债", "固收", "固定收益"],
        "收益率": ["利率", "回报率", "收益", "YTM"],
        "价格": ["价钱", "价位", "报价", "净价"],
        "发行": ["发售", "发行量", "募集"],
        "笔数": ["数量", "次数", "频次", "有多少"],
    }

    # Expression style templates
    STYLE_TEMPLATES: ClassVar[dict[str, str]] = {
        "direct": "{question}",
        "polite": "请问{question}",
        "casual": "{question}啊",
        "verbose": "我想了解一下，{question}",
        "terse": "{core}",
        "question_form": "{question}吗？",
    }

    def __init__(self, max_derived_per_seed: int = 5):
        self.max_derived_per_seed = max_derived_per_seed

    def derive(self, question: str, expected_answer: str,
               inferred_intent: str | None = None,
               inferred_target_fields: dict | None = None,
               inferred_tool_params: dict | None = None) -> list[DerivedCase]:
        """Generate derived test cases from a single seed case.

        Returns a list of DerivedCase with varying confidence levels.
        """
        derived = []

        # 1. Synonym replacement (high confidence)
        derived.extend(self._synonym_variants(question, expected_answer))

        # 2. Expression style changes (high confidence)
        derived.extend(self._style_variants(question, expected_answer))

        # 3. Term substitution for domain terms (medium confidence)
        derived.extend(self._term_variants(question, expected_answer))

        # 4. Boundary / edge cases (lower confidence)
        derived.extend(self._boundary_variants(question, expected_answer))

        # Inherit metadata from seed
        for case in derived:
            case.inferred_intent = inferred_intent
            case.inferred_target_fields = inferred_target_fields
            case.inferred_tool_params = inferred_tool_params

        # Limit and deduplicate
        seen = {question}
        unique = []
        for case in derived:
            if case.question not in seen and len(unique) < self.max_derived_per_seed:
                seen.add(case.question)
                unique.append(case)

        return unique

    def _synonym_variants(self, question: str, expected: str) -> list[DerivedCase]:
        """Replace words with synonyms."""
        variants = []
        for word, synonyms in self.SYNONYMS.items():
            if word in question:
                for syn in random.sample(synonyms, min(2, len(synonyms))):
                    new_q = question.replace(word, syn, 1)
                    if new_q != question:
                        variants.append(DerivedCase(
                            question=new_q,
                            expected_answer=expected,
                            derivation_method="synonym",
                            confidence=0.9,
                        ))
        return variants

    def _style_variants(self, question: str, expected: str) -> list[DerivedCase]:
        """Generate different expression styles."""
        variants = []
        # Extract core (remove question words)
        core = question.replace("？", "").replace("吗", "").replace("请问", "").strip()

        styles = ["polite", "casual"]
        for style in styles:
            template = self.STYLE_TEMPLATES.get(style, "{question}")
            new_q = template.format(question=question, core=core)
            if new_q != question:
                variants.append(DerivedCase(
                    question=new_q,
                    expected_answer=expected,
                    derivation_method="style",
                    confidence=0.95,
                ))
        return variants

    def _term_variants(self, question: str, expected: str) -> list[DerivedCase]:
        """Substitute domain-specific terms."""
        variants = []
        # Business term substitutions
        term_map = {
            "中介成交": ["XBOND成交", "经纪人成交", "中介交易"],
            "XBOND成交": ["中介成交", "电子交易", "XBOND交易"],
        }
        for term, alts in term_map.items():
            if term in question:
                for alt in alts[:2]:
                    new_q = question.replace(term, alt)
                    variants.append(DerivedCase(
                        question=new_q,
                        expected_answer=expected,
                        derivation_method="term_substitution",
                        confidence=0.7,  # Medium confidence — different term may need different field
                    ))
        return variants

    def _boundary_variants(self, question: str, expected: str) -> list[DerivedCase]:
        """Generate boundary/edge case variants."""
        variants = []

        # Add typos or missing characters
        if len(question) > 4:
            # Drop a character
            idx = random.randint(1, len(question) - 2)
            new_q = question[:idx] + question[idx+1:]
            variants.append(DerivedCase(
                question=new_q,
                expected_answer=expected,
                derivation_method="boundary_typo",
                confidence=0.5,  # Lower confidence — missing char may change meaning
            ))

        # Add extra context
        prefixes = ["你好，", "帮我看看，", "麻烦，"]
        new_q = random.choice(prefixes) + question
        variants.append(DerivedCase(
            question=new_q,
            expected_answer=expected,
            derivation_method="boundary_prefix",
            confidence=0.85,
        ))

        return variants


class CaseDeriverService:
    """Service for deriving test cases within a database session."""

    def __init__(self, deriver: CaseDeriver | None = None):
        self.deriver = deriver or CaseDeriver()

    def derive_from_seeds(self, db, dataset_id: int, seed_case_ids: list[int] | None = None) -> dict:
        """Derive test cases from seed cases in a dataset.

        Returns stats about how many were created.
        """
        from apps.api.app.models import CaseType, TestCase

        query = db.query(TestCase).filter(
            TestCase.dataset_id == dataset_id,
            TestCase.case_type == CaseType.SEED,
        )
        if seed_case_ids:
            query = query.filter(TestCase.id.in_(seed_case_ids))
        seeds = query.all()

        stats = {"seeds_processed": len(seeds), "derived": 0, "observation": 0}

        for seed in seeds:
            derived_cases = self.deriver.derive(
                question=seed.question,
                expected_answer=seed.expected_answer or "",
                inferred_intent=seed.inferred_intent,
                inferred_target_fields=seed.inferred_target_fields,
                inferred_tool_params=seed.inferred_tool_params,
            )

            for dc in derived_cases:
                case_type = CaseType.DERIVED if dc.confidence >= 0.7 else CaseType.OBSERVATION
                new_case = TestCase(
                    dataset_id=dataset_id,
                    case_type=case_type,
                    question=dc.question,
                    expected_answer=dc.expected_answer,
                    inferred_intent=dc.inferred_intent,
                    inferred_target_fields=dc.inferred_target_fields,
                    inferred_tool_params=dc.inferred_tool_params,
                    confidence=dc.confidence,
                    parent_case_id=seed.id,
                    weight=dc.confidence,
                )
                db.add(new_case)

                if case_type == CaseType.DERIVED:
                    stats["derived"] += 1
                else:
                    stats["observation"] += 1

        db.commit()
        return stats
