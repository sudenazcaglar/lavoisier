"""Server-side configuration. Never expose settings through an API response."""

import os
from pathlib import Path
from typing import Literal
from urllib.parse import urlsplit
from uuid import UUID
import re

from pydantic import SecretStr, model_validator
from pydantic_settings import BaseSettings, SettingsConfigDict


class Settings(BaseSettings):
    model_config = SettingsConfigDict(
        env_prefix="LAVOISIER_",
        env_ignore_empty=True,
        extra="ignore",
        hide_input_in_errors=True,
    )

    environment: Literal["development", "test", "production"] = "development"
    session_signing_key: SecretStr | None = None
    public_origin: str | None = None
    hosted_ingestion_enabled: bool = False
    public_showrooms_enabled: bool = False
    public_inquiries_enabled: bool = False
    showroom_assistant_enabled: bool = False
    assistant_input_rate_microusd_per_million: int | None = None
    assistant_output_rate_microusd_per_million: int | None = None
    assistant_input_token_ceiling: int | None = None
    github_oauth_client_id: str | None = None
    github_oauth_client_secret: SecretStr | None = None
    email_api_key: SecretStr | None = None
    azure_search_api_key: SecretStr | None = None
    azure_openai_endpoint: str | None = None
    azure_sql_server: str | None = None
    azure_sql_database: str = "lavoisier"
    azure_storage_account: str | None = None
    azure_runtime_client_id: UUID | None = None
    azure_generation_deployment: str = 'catalog-generation'
    azure_embedding_deployment: str = 'catalog-embedding'

    @model_validator(mode="after")
    def validate_configuration(self) -> "Settings":
        if self.environment == "production" and self.session_signing_key is None:
            raise ValueError("A session signing key is required in production.")
        if self.session_signing_key is not None:
            if len(self.session_signing_key.get_secret_value().encode("utf-8")) < 32:
                raise ValueError("The session signing key must contain at least 32 bytes.")
        if self.showroom_assistant_enabled:
            rates = (self.assistant_input_rate_microusd_per_million, self.assistant_output_rate_microusd_per_million)
            if (not self.public_origin or not self.azure_sql_server or not self.azure_openai_endpoint
                    or any(type(rate) is not int or rate <= 0 for rate in rates)
                    or type(self.assistant_input_token_ceiling) is not int
                    or not 1 <= self.assistant_input_token_ceiling <= 160000):
                raise ValueError("Assistant requires a configured private application and approved bounded pricing.")
        if self.public_inquiries_enabled and not self.public_showrooms_enabled:
            raise ValueError("Public inquiries require public showrooms.")
        if self.public_showrooms_enabled and not self.public_origin:
            raise ValueError("Public showrooms require a configured origin.")
        if self.public_origin is not None:
            parsed = urlsplit(self.public_origin)
            local = parsed.hostname in ("localhost", "127.0.0.1", "::1")
            if (not parsed.hostname or parsed.username or parsed.password or parsed.path or parsed.query or parsed.fragment
                    or (parsed.scheme != "https" and not (self.environment != "production" and local and parsed.scheme == "http"))):
                raise ValueError("Use an HTTPS public origin, or local HTTP in development.")
            if self.session_signing_key is None:
                raise ValueError("Browser access requires a session signing key.")
        if bool(self.github_oauth_client_id) != bool(self.github_oauth_client_secret):
            raise ValueError("GitHub OAuth requires both a client ID and a client secret.")
        if self.azure_openai_endpoint is not None:
            parsed = urlsplit(self.azure_openai_endpoint)
            if (
                parsed.scheme != "https"
                or not re.fullmatch(r"[a-z0-9-]+\.openai\.azure\.com", parsed.netloc)
                or parsed.path not in ("", "/")
                or parsed.query
                or parsed.fragment
            ):
                raise ValueError("Azure OpenAI requires an HTTPS Azure resource endpoint.")
        if self.azure_sql_server is not None and not re.fullmatch(r"[a-z0-9-]+\.database\.windows\.net", self.azure_sql_server):
            raise ValueError("Azure SQL requires a resource server hostname.")
        if not re.fullmatch(r"[a-zA-Z0-9][a-zA-Z0-9_-]{0,127}", self.azure_sql_database):
            raise ValueError("Invalid Azure SQL database name.")
        if self.azure_storage_account is not None and not re.fullmatch(r"[a-z0-9]{3,24}", self.azure_storage_account):
            raise ValueError("Invalid Azure Storage account name.")
        if self.environment == "production" and any((self.azure_openai_endpoint, self.azure_sql_server, self.azure_storage_account)) and self.azure_runtime_client_id is None:
            raise ValueError("The Azure runtime managed identity client ID is required.")
        for deployment in (self.azure_generation_deployment, self.azure_embedding_deployment):
            if not re.fullmatch(r"[a-zA-Z0-9][a-zA-Z0-9_.-]{0,63}", deployment):
                raise ValueError("Invalid Azure model deployment name.")
        return self


def load_settings(*, local_env_file: Path | None = None) -> Settings:
    """Read .env only in development; deployed apps use injected environment values.

    The process environment controls whether local files can be read, and has
    precedence over the local file. Azure will inject Key Vault secret references.
    """
    environment = os.environ.get("LAVOISIER_ENVIRONMENT", "development")
    env_file = None
    if environment == "development":
        env_file = local_env_file or Path(__file__).resolve().parents[2] / ".env"
    return Settings(environment=environment, _env_file=env_file, _env_file_encoding="utf-8")
