"""Titiler-multidim API and deployment settings."""

import json
from getpass import getuser
from typing import Annotated, Any

from pydantic import Field, field_validator
from pydantic_settings import BaseSettings, NoDecode, SettingsConfigDict

from titiler.multidim.chunk_access import AnyChunkAccess, parse_chunk_access


class ApiSettings(BaseSettings):
    """FastAPI application settings."""

    name: str = "titiler-multidim"
    cors_origins: str = "*"
    cors_allow_methods: str = "GET"
    cachecontrol: str = "public, max-age=3600"
    root_path: str = ""
    debug: bool = False
    telemetry_enabled: bool = False
    authorized_chunk_access: dict[str, AnyChunkAccess] = {}
    earthdata_secret_arn: str | None = None
    # comma-separated directory prefixes datasets may be opened from; empty =
    # any. Matching rules live in factory.DatasetPathParams
    allowed_url_prefixes: Annotated[list[str], NoDecode] = []

    model_config = SettingsConfigDict(
        env_prefix="TITILER_MULTIDIM_", env_file=".env", extra="ignore"
    )

    @field_validator("allowed_url_prefixes", mode="before")
    def parse_allowed_url_prefixes(cls, v):
        """Parse allowed url prefixes from a comma-separated string."""
        if isinstance(v, str):
            v = v.split(",")
        return [p.strip() for p in v if p.strip()]

    @field_validator("cors_origins")
    def parse_cors_origin(cls, v):
        """Parse CORS origins."""
        return [origin.strip() for origin in v.split(",")]

    @field_validator("cors_allow_methods")
    def parse_cors_allow_methods(cls, v):
        """Parse CORS allowed methods."""
        return [method.strip().upper() for method in v.split(",")]

    @field_validator("authorized_chunk_access", mode="before")
    def parse_authorized_chunk_access(cls, v):
        """Parse authorized_chunk_access from JSON string or dict into models."""
        if isinstance(v, str):
            try:
                v = json.loads(v)
            except json.JSONDecodeError as e:
                raise ValueError(f"Invalid JSON in authorized_chunk_access: {e}") from e
        return parse_chunk_access(v)


class StackSettings(BaseSettings):
    """CDK stack settings."""

    titiler_multidim_stack_name: str = "titiler-multidim"
    stage: str = Field(..., description="Deployment stage, e.g. dev, staging, prod")
    owner: str = Field(default_factory=getuser)
    veda_custom_host: str | None = Field(
        None, description="Custom host URL override for API Gateway integration"
    )
    permissions_boundary_policy_name: str | None = Field(
        None,
        description="Name of the IAM policy to define stack permissions boundary",
    )

    model_config = SettingsConfigDict(env_file=".env", extra="ignore")


class AppSettings(BaseSettings):
    """Lambda and application deployment settings."""

    reader_role_arn: str
    additional_env: dict = {}
    key: str = "*"
    timeout: int = 30
    memory: int = Field(
        10240,
        ge=128,
        le=10240,
        description="Lambda memory size in MB",
    )
    max_decompress_bytes: int | None = Field(
        None,
        gt=0,
        description=(
            "Largest output, in bytes, that decoding one Blosc, Zstd or LZ4 "
            "buffer with numcodecs may produce. Forwarded to the Lambda as "
            "NUMCODECS_MAX_DECOMPRESS_BYTES; unset means no limit."
        ),
    )
    telemetry_enabled: bool = False
    max_concurrent: int | None = None
    alarm_email: str | None = ""
    root_path: str = Field("", description="Optional root path for all API endpoints")
    authorized_chunk_access: str | None = Field(
        None,
        description="JSON string for authorizing virtual chunk access in icechunk datasets",
    )
    earthdata_secret_arn: str | None = Field(
        None,
        description=(
            "ARN of a Secrets Manager secret holding EDL credentials (a "
            "plain token string, or JSON with EARTHDATA_TOKEN or "
            "EARTHDATA_USERNAME/EARTHDATA_PASSWORD). Resolved lazily at "
            "runtime, so rotating the secret needs no redeploy. The "
            "externally-managed reader role must allow "
            "secretsmanager:GetSecretValue on this ARN."
        ),
    )

    allowed_url_prefixes: str | None = Field(
        None,
        description=(
            "Comma-separated URL prefixes datasets may be opened from. "
            "Forwarded to the Lambda, where an empty value allows any URL."
        ),
    )

    model_config = SettingsConfigDict(
        env_file=".env", extra="ignore", env_prefix="TITILER_MULTIDIM_"
    )

    def model_post_init(self, __context: Any) -> None:
        """Forward the settings the Lambda reads at runtime, when set."""
        if self.authorized_chunk_access:
            self.additional_env["TITILER_MULTIDIM_AUTHORIZED_CHUNK_ACCESS"] = (
                self.authorized_chunk_access
            )
        if self.max_decompress_bytes:
            self.additional_env["NUMCODECS_MAX_DECOMPRESS_BYTES"] = str(
                self.max_decompress_bytes
            )
        if self.earthdata_secret_arn:
            self.additional_env["TITILER_MULTIDIM_EARTHDATA_SECRET_ARN"] = (
                self.earthdata_secret_arn
            )
        if self.allowed_url_prefixes:
            self.additional_env["TITILER_MULTIDIM_ALLOWED_URL_PREFIXES"] = (
                self.allowed_url_prefixes
            )
