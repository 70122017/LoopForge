"""Skills-specific optimization strategy.

Handles SKILL.md parsing, tool orchestration validation, and mutation guidance.
"""

from dataclasses import dataclass, field
from typing import Optional


@dataclass
class SkillContext:
    """Parsed context for Skills optimization."""
    raw_text: str
    name: Optional[str] = None
    description: Optional[str] = None
    tools: list[str] = field(default_factory=list)
    steps: list[str] = field(default_factory=list)
    constraints: list[str] = field(default_factory=list)


class SkillStrategy:
    """Skills-specific optimization logic.

    Skills optimization focuses on:
    - Tool selection accuracy (D37)
    - Parameter correctness
    - Field mapping from natural language to tool parameters
    - Call ordering and orchestration
    - Result interpretation
    """

    @staticmethod
    def parse(skill_md: str) -> SkillContext:
        """Parse SKILL.md into structured sections."""
        ctx = SkillContext(raw_text=skill_md)
        current_section = ""
        current_lines: list[str] = []

        for line in skill_md.split("\n"):
            stripped = line.strip()
            lower = stripped.lower()

            if lower.startswith("name:"):
                ctx.name = stripped.split(":", 1)[1].strip()
            elif lower.startswith("description:"):
                ctx.description = stripped.split(":", 1)[1].strip()
            elif lower.startswith("# tools") or lower.startswith("tools:"):
                if current_section == "steps" and current_lines:
                    ctx.steps = current_lines
                current_section = "tools"
                current_lines = []
            elif lower.startswith("# steps") or lower.startswith("## steps"):
                if current_section == "tools" and current_lines:
                    ctx.tools = current_lines
                current_section = "steps"
                current_lines = []
            elif current_section == "tools" and stripped.startswith("-"):
                ctx.tools.append(stripped.lstrip("- ").strip())
            elif current_section == "steps" and stripped:
                current_lines.append(stripped)

        if current_section == "steps" and current_lines:
            ctx.steps = current_lines

        return ctx

    @staticmethod
    def validate_tool_calls(trace: dict) -> tuple[bool, list[str]]:
        """Validate that tool calls in an execution trace are well-formed.

        Required for Skills optimization (D37).
        """
        issues: list[str] = []
        tool_calls = trace.get("tool_calls", [])

        if not tool_calls:
            issues.append("No tool calls found in trace")
            return False, issues

        for i, call in enumerate(tool_calls):
            if "tool" not in call:
                issues.append("Tool call {}: missing 'tool' field".format(i))
            if "params" not in call:
                issues.append("Tool call {}: missing 'params' field".format(i))

        return len(issues) == 0, issues

    @staticmethod
    def get_mutation_guidance() -> str:
        """Guidance for the GEPA mutator when optimizing Skills."""
        return (
            "When modifying this SKILL.md, focus on:\n"
            "1. Clarifying when to use each tool and why\n"
            "2. Adding explicit mapping from user expressions to tool parameters\n"
            "3. Handling ambiguous or overlapping tool choices\n"
            "4. Specifying tool call ordering and dependencies\n"
            "5. Adding error handling and fallback strategies\n"
            "6. Ensuring tool parameters are correctly typed and described\n"
            "Do NOT remove existing tools or change the fundamental workflow."
        )
