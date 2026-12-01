"""Application configuration loaded from environment variables."""

from pydantic_settings import BaseSettings


class Settings(BaseSettings):
    """LoopForge platform settings."""

    # Application
    app_name: str = "LoopForge"
    app_version: str = "0.1.0"
    debug: bool = False

    # Database
    database_url: str = "mysql+pymysql://loopforge:loopforge@localhost:3306/loopforge"

    # Redis / Celery
    redis_url: str = "redis://localhost:6379/0"
    celery_broker_url: str = "redis://localhost:6379/1"
    celery_result_backend: str = "redis://localhost:6379/2"

    # Loop defaults
    default_max_rounds: int = 6
    default_max_candidates_per_round: int = 8
    default_candidate_local_repair_ratio: float = 0.7
    default_timeout_seconds: int = 60

    # Model defaults (reflection/mutation/judge model)
    gepa_model_provider: str = "openai"
    gepa_model_name: str = "gpt-4o"
    gepa_model_api_base: str = ""
    gepa_model_api_key: str = ""

    model_config = {"env_prefix": "LOOPFORGE_", "case_sensitive": False}


settings = Settings()
