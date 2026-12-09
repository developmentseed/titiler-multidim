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
    cors_allow_methods: str = "GET,POST"
    cachecontrol: str = "public, max-age=3600"
    root_path: str = ""
    debug: bool = False
    telemetry_enabled: bool = False
    authorized_chunk_access: dict[str, AnyChunkAccess] = {}
    earthdata_secret_arn: str | None = None
    # comma-separated directory prefixes datasets may be opened from; empty =
    # any. Matching rules live in factory.DatasetPathParams
    allowed_url_prefixes: Annotated[list[str], NoDecode] = []

    # Zonal time series budgets (/timeseries/statistics and /openeo/result).
    # Estimated decompressed bytes of storage chunks one request may read;
    # checked against the read plan before any data is read. Tune from
    # benchmarks against real stores: the default is sized for the 30 s
    # Lambda timeout.
    timeseries_max_read_bytes: int = 1024**3
    # Memory the computation may use. Each chunk being processed needs about
    # 8x its decoded size; concurrency is reduced to fit, and a store whose
    # single chunk does not fit is rejected. Default leaves headroom on the
    # 3009 MB Lambda.
    timeseries_max_memory_bytes: int = 1536 * 1024**2
    # Most Dask threads reading and reducing chunks concurrently
    timeseries_workers: int = 4
    timeseries_max_time_steps: int = 100_000
    timeseries_max_features: int = 20
    # Stop between blocks after this many seconds, returning 504 with a
    # message, before Lambda/API Gateway kill the request. 0 disables.
    timeseries_deadline_seconds: float = 25.0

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

    model_config = SettingsConfigDict(
        env_file=".env", extra="ignore", env_prefix="TITILER_MULTIDIM_"
    )

    def model_post_init(self, __context: Any) -> None:
        """Add authorized_chunk_access to additional_env if set."""
        if self.authorized_chunk_access:
            self.additional_env["TITILER_MULTIDIM_AUTHORIZED_CHUNK_ACCESS"] = (
                self.authorized_chunk_access
            )
        if self.earthdata_secret_arn:
            self.additional_env["TITILER_MULTIDIM_EARTHDATA_SECRET_ARN"] = (
                self.earthdata_secret_arn
            )
