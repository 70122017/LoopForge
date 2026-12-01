"""Prompt-specific optimization strategy.

Handles Prompt-specific parsing, validation, mutation, and evaluation concerns.
"""

from dataclasses import dataclass
from typing import Optional


@dataclass
class PromptContext:
    """Parsed context for Prompt optimization."""
    raw_text: str
    sections: dict[str, str]
    estimated_tokens: int = 0


class PromptStrategy:
    """Prompt-specific optimization logic.

    Prompt optimization focuses on:
    - Intent understanding (D3, D4)
    - Answer correctness
    - Format compliance
    - Hallucination reduction
    """

    @staticmethod
    def parse(prompt_text: str) -> PromptContext:
        """Parse a Prompt into structured sections for targeted mutation."""
        sections: dict[str, str] = {}
        current_section = "body"
        current_lines: list[str] = []

        for line in prompt_text.split("\n"):
            stripped = line.strip().lower()
            if stripped.startswith("# role") or stripped.startswith("role:"):
                if current_lines:
                    sections[current_section] = "\n".join(current_lines)
                current_section = "role"
                current_lines = [line]
            elif stripped.startswith("# ") or stripped.startswith("## "):
                if current_lines:
                    sections[current_section] = "\n".join(current_lines)
                current_section = stripped.lstrip("# ").strip()
                current_lines = [line]
            else:
                current_lines.append(line)

        if current_lines:
            sections[current_section] = "\n".join(current_lines)

        return PromptContext(
            raw_text=prompt_text,
            sections=sections,
            estimated_tokens=len(prompt_text.split()) + len(prompt_text) // 4,
        )

    @staticmethod
    def validate_structure(prompt_text: str) -> tuple[bool, Optional[str]]:
        """Validate that the prompt has a usable structure."""
        if not prompt_text or not prompt_text.strip():
            return False, "Prompt is empty"
        if len(prompt_text) < 20:
            return False, "Prompt is too short (minimum 20 characters)"
        return True, None

    @staticmethod
    def get_mutation_guidance() -> str:
        """Guidance for the GEPA mutator when optimizing Prompts."""
        return (
            "When modifying this Prompt, focus on:\n"
            "1. Clarifying role and task description\n"
            "2. Adding explicit handling for edge cases\n"
            "3. Providing more precise examples for ambiguous inputs\n"
            "4. Strengthening output format constraints\n"
            "5. Maintaining the original intent and scope\n"
            "Do NOT change the fundamental task or add unrelated capabilities."
        )
