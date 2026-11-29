from functools import lru_cache
from typing import Any

from pydantic import Field, model_validator
from pydantic_settings import BaseSettings, SettingsConfigDict

LOCAL_DEFAULT_PROJECT_KEY = "argus_local_development_key_change_me"
LOCAL_DEFAULT_ACTOR_TOKEN = "argus_local_actor_token_change_me"


class Settings(BaseSettings):
    model_config = SettingsConfigDict(env_prefix="ARGUS_", env_file=".env", extra="ignore")

    env: str = "development"
    database_url: str = "sqlite:///./argus-dev.db"
    queue_backend: str = "memory"
    sqs_endpoint_url: str | None = None
    sqs_queue_url: str | None = None
    aws_region: str = "us-east-1"
    aws_access_key_id: str | None = None
    aws_secret_access_key: str | None = None
    cors_origins: str = "http://localhost:3000"
    project_api_key: str | None = Field(default=None, min_length=16)
    demo_actor_token: str | None = Field(default=None, min_length=16)
    max_event_batch_size: int = Field(default=100, ge=1, le=500)

    @property
    def deployed_environment(self) -> bool:
        return self.env.strip().lower() not in {"development", "test"}

    @model_validator(mode="after")
    def validate_environment_safety(self) -> "Settings":
        if bool(self.aws_access_key_id) != bool(self.aws_secret_access_key):
            raise ValueError("AWS access key id and secret must be configured together")
        if not self.deployed_environment:
            return self
        errors: list[str] = []
        if self.project_api_key is not None:
            errors.append("ARGUS_PROJECT_API_KEY must not be configured; use tenant database rows")
        if self.demo_actor_token is not None:
            errors.append("ARGUS_DEMO_ACTOR_TOKEN must not be configured")
        if self.aws_access_key_id is not None or self.aws_secret_access_key is not None:
            errors.append("static AWS credentials are forbidden; use the ECS task role")
        if self.sqs_endpoint_url is not None:
            errors.append("a custom SQS endpoint is forbidden")
        if self.database_url.startswith("sqlite"):
            errors.append("SQLite is forbidden")
        if any(
            origin.startswith(("http://localhost", "http://127.0.0.1"))
            for origin in self.cors_origins.split(",")
        ):
            errors.append("localhost CORS origins are forbidden")
        if errors:
            raise ValueError(f"Unsafe {self.env} configuration: {'; '.join(errors)}")
        return self


def aws_client_kwargs(settings: Settings) -> dict[str, Any]:
    """Use boto3's credential provider chain unless local credentials are explicitly set."""
    kwargs: dict[str, Any] = {"region_name": settings.aws_region}
    if settings.sqs_endpoint_url is not None:
        kwargs["endpoint_url"] = settings.sqs_endpoint_url
    if settings.aws_access_key_id is not None:
        kwargs["aws_access_key_id"] = settings.aws_access_key_id
        kwargs["aws_secret_access_key"] = settings.aws_secret_access_key
    return kwargs


@lru_cache
def get_settings() -> Settings:
    return Settings()
