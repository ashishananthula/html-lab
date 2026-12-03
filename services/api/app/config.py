from pydantic import SecretStr
from pydantic_settings import BaseSettings, SettingsConfigDict


class Settings(BaseSettings):
    model_config = SettingsConfigDict(env_file=".env", extra="ignore")

    database_url: str = "postgresql+psycopg://forgeflow:forgeflow_dev@localhost:5432/forgeflow"
    redis_url: str = "redis://localhost:6379/0"
    llm_api_base_url: str = "https://api.openai.com/v1"
    llm_api_key: SecretStr = SecretStr("")
    llm_model: str = ""
    llm_input_cost_per_million_tokens: float = 0.0
    llm_output_cost_per_million_tokens: float = 0.0
    llm_fallback_model: str = ""
    llm_fallback_input_cost_per_million_tokens: float = 0.0
    llm_fallback_output_cost_per_million_tokens: float = 0.0
    llm_max_cost_usd: float = 1.0
    llm_max_calls_per_task: int = 20
    llm_max_input_tokens_per_task: int = 120_000
    llm_max_output_tokens_per_call: int = 4_000
    api_auth_token: SecretStr = SecretStr("")
    web_session_secret: SecretStr = SecretStr("")
    app_env: str = "development"
    github_api_url: str = "https://api.github.com"
    github_app_id: str = ""
    github_app_private_key_base64: SecretStr = SecretStr("")
    sandbox_docker_host: str = ""
    sandbox_image: str = "forgeflow/sandbox:latest"
    sandbox_runtime: str = "runsc"
    sandbox_timeout_seconds: int = 600
    sandbox_memory_limit: str = "2g"
    sandbox_cpu_limit: float = 2.0
    sandbox_pids_limit: int = 256
    sandbox_docker_cert_path: str = ""
    sandbox_network_enabled: bool = False

    @property
    def github_is_configured(self) -> bool:
        return self.github_app_is_configured

    @property
    def github_app_is_configured(self) -> bool:
        return bool(self.github_app_id.strip() and self.github_app_private_key_base64.get_secret_value().strip())

    @property
    def sandbox_is_configured(self) -> bool:
        return bool(self.sandbox_docker_host.strip())

    @property
    def llm_is_configured(self) -> bool:
        return bool(
            self.llm_api_key.get_secret_value().strip()
            and self.llm_model.strip()
            and self.llm_input_cost_per_million_tokens > 0
            and self.llm_output_cost_per_million_tokens > 0
            and self.llm_max_cost_usd > 0
        )


settings = Settings()
