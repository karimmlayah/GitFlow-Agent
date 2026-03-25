from pydantic_settings import BaseSettings, SettingsConfigDict
from pydantic import Field


class Settings(BaseSettings):
    model_config = SettingsConfigDict(env_file=".env", extra="ignore")

    # GitLab webhook validation
    gitlab_webhook_secret: str = Field("", alias="GITLAB_WEBHOOK_SECRET")
    gitlab_private_token: str = Field("", alias="GITLAB_PRIVATE_TOKEN")
    gitlab_api_base_url: str = Field("https://gitlab.com/api/v4", alias="GITLAB_API_BASE_URL")

    # LLM
    llm_api_key: str = Field("", alias="LLM_API_KEY")
    llm_base_url: str = Field("https://api.groq.com/openai/v1", alias="LLM_BASE_URL")
    # Keep a currently supported Groq model by default.
    llm_model: str = Field("llama-3.3-70b-versatile", alias="LLM_MODEL")

    # Runtime
    host: str = Field("0.0.0.0", alias="HOST")
    port: int = Field(8000, alias="PORT")
    log_level: str = Field("INFO", alias="LOG_LEVEL")

    # Storage
    database_url: str = Field("sqlite:///./data/gitflow_guardian.sqlite3", alias="DATABASE_URL")

    # Git integration (for HTML UI tool “push”)
    git_executable: str = Field("", alias="GIT_EXECUTABLE")

    # Safety gates
    auto_branch_create: bool = Field(True, alias="AUTO_BRANCH_CREATE")
    auto_commit_amend: bool = Field(False, alias="AUTO_COMMIT_AMEND")
    auto_conflict_resolve: bool = Field(False, alias="AUTO_CONFLICT_RESOLVE")
    auto_test_generate: bool = Field(False, alias="AUTO_TEST_GENERATE")

    # CI gating via GitLab Commit Status (for branch protection).
    ci_block_on_medium: bool = Field(False, alias="CI_BLOCK_ON_MEDIUM")
    ci_commit_status_context: str = Field("gitflow-guardian/push", alias="CI_COMMIT_STATUS_CONTEXT")
    ci_status_target_url: str = Field("", alias="CI_STATUS_TARGET_URL")


settings = Settings()

