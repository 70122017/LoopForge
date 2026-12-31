"""Combine NVIDIA's local sandbox and Chat Completions OpenCode wrappers (1.5.0)."""

from skillevaluator.tier3.harbor.local_agents import (
    SkillEvaluatorGatewayOpenCode,
    SkillEvaluatorLocalOpenCode,
)


class LocalGateway(SkillEvaluatorLocalOpenCode, SkillEvaluatorGatewayOpenCode):
    """Preserve local permissions while using an OpenAI-compatible provider."""


if __name__ == "__main__":
    from skillevaluator.cli import cli
    from skillevaluator.tier3.harbor import LOCAL_AGENT_IMPORT_PATHS

    LOCAL_AGENT_IMPORT_PATHS["opencode"] = "nvidia_local_gateway:LocalGateway"
    cli()
