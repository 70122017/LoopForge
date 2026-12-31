"""Use an injected, caller-owned client. Never resolve runtime keys or register a web run."""

import json

from sqlalchemy import create_engine
from sqlalchemy.orm import sessionmaker

from apps.api.app.api.routes.optimization import create_search_run
from apps.api.app.core.database import Base
from apps.api.app.models import Report, Run
from packages.adapters.llm_classifier_adapter import LLMClassifierAdapter
from packages.loop_core.llm_client import LLMConfig
from packages.loop_core.progress import ProgressEmitter
from packages.loop_core.runner import LoopRunner


class IsolatedRunner(LoopRunner):
    def __init__(self, sessions, client):
        def adapter(project, config, log):
            target = LLMClassifierAdapter(config, full_output=True)
            target.llm = client
            return target

        super().__init__(
            sessions,
            adapter_factory=adapter,
            llm_client_factory=lambda *_: client,
            progress_emitter=ProgressEmitter(),
        )

    def _load_llm_config(self, run_config):
        return self._config(run_config["gepa_model"])

    def _load_test_llm_config(self, run_config):
        return self._config(run_config["test_model"])

    @staticmethod
    def _config(values):
        return LLMConfig(
            model_name=values["model_name"],
            api_base=values["api_base"],
            max_tokens=values.get("output_limit", 4096),
            json_output=values.get("json_output", False),
            thinking_disabled=values.get("thinking_disabled", False),
        )


async def deferred_search(body, client):
    """Keep candidates in an independent SQLite database, never in the site's run history."""
    if not body.optimizer.defer_locked:
        raise ValueError("必须延后验收")
    engine = create_engine("sqlite://")
    try:
        Base.metadata.create_all(engine)
        sessions = sessionmaker(bind=engine)
        job = create_search_run(body, lambda _: None, isolated_sessions=sessions)
        if "error" in job:
            raise ValueError(job["error"])
        ident = job["run_id"]
        await IsolatedRunner(sessions, client).execute(ident)
        with sessions() as db:
            run = db.get(Run, ident)
            report = db.query(Report).filter_by(run_id=ident).one()
            summary = json.loads(report.summary)
            if summary["recommendation"] != "pending_acceptance":
                raise ValueError("搜索未完成或提前验收")
            trace = report.candidate_comparison["search"]
            prompts = {c.id: c.artifact_version.content for c in run.candidates}
            prompts[None] = body.prompt_content
            return trace, prompts, summary["validation_winner_id"], run.stop_reason
    finally:
        engine.dispose()
