"""API config parsing and model."""

import datetime
import os
import tomllib
from enum import StrEnum, auto
from functools import lru_cache
from pathlib import Path
from typing import Any, Literal, Self

from azure.core.credentials import AzureNamedKeyCredential
from pydantic import (
    BaseModel,
    Field,
    FilePath,
    HttpUrl,
    PostgresDsn,
    field_validator,
    model_validator,
)
from pydantic_settings import BaseSettings, SettingsConfigDict

from app.core.telemetry.logger import get_logger
from app.domain.references.models.models import (
    ExternalIdentifierType,
    RetrievalPolicyName,
)
from app.persistence.blob.models import BlobContainer, BlobStorageLocation
from app.utils.time_and_date import iso8601_duration_adapter

logger = get_logger(__name__)


class DatabaseConfig(BaseModel):
    """Database configuration."""

    db_fqdn: str | None = None
    db_user: str | None = None
    db_pass: str | None = None
    db_name: str | None = None
    azure_db_resource_url: HttpUrl | None = None
    db_url: PostgresDsn | None = None
    ssl_mode: str = "prefer"

    @property
    def passwordless(self) -> bool:
        """Return True if the database connection is passwordless."""
        return not (self.db_url or self.db_pass)

    @property
    def connection_string(self) -> str:
        """Return the connection string for the database."""
        if self.db_url:
            url = str(self.db_url)
        elif self.passwordless:
            url = f"postgresql+asyncpg://{self.db_user}@{self.db_fqdn}/{self.db_name}"
        else:
            url = f"postgresql+asyncpg://{self.db_user}:{self.db_pass}@{self.db_fqdn}/{self.db_name}"

        # ssl prefer allows us to connect locally without SSL, overwritable if needed
        return f"{url}?ssl={self.ssl_mode}"

    @model_validator(mode="after")
    def validate_parameters(self) -> Self:
        """Validate the given parameters."""
        if self.db_url:
            # DB URL provided
            if any(
                (
                    self.db_fqdn,
                    self.db_user,
                    self.db_pass,
                    self.db_name,
                    self.azure_db_resource_url,
                )
            ):
                msg = "If db_url is provided, nothing else should be provided."
                raise ValueError(msg)
        else:
            # DB URL not provided
            if not all((self.db_fqdn, self.db_user, self.db_name)):
                msg = """
If db_url is not provided, db_fqdn, db_user and db_name must be provided."""
                raise ValueError(msg)
            if self.db_pass and self.azure_db_resource_url:
                msg = """
If db_pass is provided, azure_db_resource_url must not be provided."""
                raise ValueError(msg)
            if not self.db_pass and not self.azure_db_resource_url:
                msg = "db_pass not provided, using default azure_db_resource_url."
                logger.warning(msg)
                self.azure_db_resource_url = HttpUrl(
                    "https://ossrdbms-aad.database.windows.net/.default"
                )
        return self


class ESConfig(BaseModel):
    """Elasticsearch configuration."""

    # Traditional authentication (for local development)
    es_url: HttpUrl | list[HttpUrl] | None = Field(
        default=None,
        description="If a list, connections will be created to all nodes in the list.",
    )
    es_user: str | None = None
    es_pass: str | None = None
    es_ca_path: FilePath | None = None

    es_insecure_url: HttpUrl | None = Field(
        default=None,
        description=(
            "For connecting to insecure Elasticsearch instances when testing."
        ),
    )
    # API key authentication (for production)
    cloud_id: str | None = None
    api_key: str | None = None

    # Other configuration
    timeout_seconds: int = 30
    max_retries: int = 5

    @property
    def retry_on_timeout(self) -> bool:
        """Return True if timed out requests should be retried."""
        return bool(self.max_retries)

    @property
    def uses_api_key(self) -> bool:
        """Return True if using API key authentication."""
        return self.cloud_id is not None and self.api_key is not None

    @property
    def es_hosts(self) -> list[str]:
        """Return the Elasticsearch host(s) as a list of strings."""
        if self.uses_api_key or self.es_url is None:
            msg = "Elasticsearch URL is not provided."
            raise ValueError(msg)
        return [
            str(url)
            for url in (self.es_url if isinstance(self.es_url, list) else [self.es_url])
        ]

    @model_validator(mode="after")
    def validate_authentication(self) -> Self:
        """Validate the Elasticsearch authentication method."""
        has_api_key = all([self.cloud_id, self.api_key])
        has_user_pass = any((self.es_url, self.es_user, self.es_pass, self.es_ca_path))

        # count how many auth methods are provided
        auth_methods = sum(
            [
                has_api_key,
                has_user_pass,
                bool(self.es_insecure_url),
            ]
        )

        if auth_methods != 1:
            msg = (
                "Exactly one of the following authentication methods must be provided: "
                "API key (cloud_id, api_key), traditional auth (es_url, es_user, "
                "es_pass, es_ca_path), or insecure URL (es_insecure_url)."
            )
            raise ValueError(msg)

        return self


class BlobBackendConfig(BaseModel):
    """Shared shape for blob storage backend configurations."""

    containers: dict[BlobContainer, str]
    presigned_url_expiry_seconds: int = 60 * 60  # 1 hour

    @field_validator("containers")
    @classmethod
    def _all_containers_required(
        cls, v: dict[BlobContainer, str]
    ) -> dict[BlobContainer, str]:
        missing = set(BlobContainer) - set(v)
        if missing:
            msg = (
                f"Blob backend config is missing containers: "
                f"{sorted(c.value for c in missing)}"
            )
            raise ValueError(msg)
        return v


class AzureBlobConfig(BlobBackendConfig):
    """Azure Blob Storage configuration."""

    location: Literal[BlobStorageLocation.AZURE] = BlobStorageLocation.AZURE

    storage_account_name: str
    credential: str | None = None
    user_delegation_key_duration: int = 60 * 60 * 24  # 1 day
    endpoint: str | None = Field(
        default=None,
        description=(
            "Account URL override, e.g. `http://azurite:10000/devstoreaccount1`. "
            "Defaults to `https://<storage_account_name>.blob.core.windows.net`."
        ),
    )
    public_endpoint: str | None = Field(
        default=None,
        description=(
            "Account URL used in signed URLs, if different from `endpoint`. "
            "Defaults to `account_url`."
        ),
    )

    @property
    def uses_managed_identity(self) -> bool:
        """Return True if the configuration uses managed identity."""
        return self.credential is None

    @property
    def account_url(self) -> str:
        """Return the account URL for Azure Blob Storage."""
        if self.endpoint:
            return self.endpoint.rstrip("/")
        return f"https://{self.storage_account_name}.blob.core.windows.net"

    @property
    def public_account_url(self) -> str:
        """Return the account URL used in signed URLs."""
        if self.public_endpoint:
            return self.public_endpoint.rstrip("/")
        return self.account_url

    @property
    def shared_key_credential(self) -> AzureNamedKeyCredential | None:
        """Return the account name and key credential, if an account key is set."""
        if self.credential is None:
            return None
        return AzureNamedKeyCredential(self.storage_account_name, self.credential)


class LogLevel(StrEnum):
    """Log level enum."""

    NOTSET = auto()
    DEBUG = auto()
    INFO = auto()
    WARNING = auto()
    ERROR = auto()
    CRITICAL = auto()


optimistic_fraction = Field(default=1.0, ge=0.0, le=1.0)
pessimistic_fraction = Field(default=0.0, ge=0.0, le=1.0)


class LogSamplingConfig(BaseModel):
    """Log level sampling configuration."""

    notset_sample_rate: float = pessimistic_fraction
    debug_sample_rate: float = pessimistic_fraction
    info_sample_rate: float = optimistic_fraction
    warning_sample_rate: float = optimistic_fraction
    error_sample_rate: float = optimistic_fraction
    critical_sample_rate: float = optimistic_fraction

    def get_rate(self, level: LogLevel | str) -> float:
        """Get the sample rate for a given log level."""
        if isinstance(level, str):
            try:
                level = LogLevel[level.upper()]
            except KeyError:
                return 1.0
        return self.rates.get(level, 1.0)

    @property
    def rates(self) -> dict[LogLevel, float]:
        """Get a mapping of log levels to their sample rates."""
        return {
            LogLevel.NOTSET: self.notset_sample_rate,
            LogLevel.DEBUG: self.debug_sample_rate,
            LogLevel.INFO: self.info_sample_rate,
            LogLevel.WARNING: self.warning_sample_rate,
            LogLevel.ERROR: self.error_sample_rate,
            LogLevel.CRITICAL: self.critical_sample_rate,
        }


class OTelConfig(BaseModel):
    """OpenTelemetry configuration."""

    trace_endpoint: HttpUrl
    meter_endpoint: HttpUrl
    log_endpoint: HttpUrl
    api_key: str | None = None

    timeout: int = 30

    # Flags to control low-level automatic instrumentation
    instrument_sql: bool = Field(
        default=False,
        description="Whether to instrument SQL operations automatically.",
    )
    instrument_taskiq: bool = Field(
        default=False,
        description="Whether to instrument TaskIQ tasks automatically. "
        "We have custom linking middleware in place already",
    )
    instrument_elasticsearch: bool = Field(
        default=False,
        description="Whether to instrument Elasticsearch operations automatically. ",
    )

    orphan_log_sample_config: LogSamplingConfig = Field(
        default=LogSamplingConfig(),
        description=(
            "Log level sampling configuration. "
            "This applies only to OpenTelemetry logs, and only to logs that are not "
            "a member of a trace."
        ),
    )


class Environment(StrEnum):
    """Environment enum."""

    PRODUCTION = auto()
    STAGING = auto()
    DEVELOPMENT = auto()
    LOCAL = auto()
    TEST = auto()

    @classmethod
    def local_envs(cls) -> set["Environment"]:
        """Get environment values that are for local development."""
        return {cls.LOCAL, cls.TEST}


class ESIndexingOperation(StrEnum):
    """Enum for Elasticsearch indexing operations."""

    REFERENCE_IMPORT = auto()


class ESPercolationOperation(StrEnum):
    """Enum for Elasticsearch percolation operations."""

    ROBOT_AUTOMATION = auto()


class UploadFile(StrEnum):
    """Enum for upload file types."""

    ENHANCEMENT_REQUEST_REFERENCE_DATA = auto()
    ROBOT_ENHANCEMENT_REFERENCE_DATA = auto()
    SEARCH_EXPORT = auto()


class TOML(BaseModel):
    """Information extracted from a pyproject.toml file."""

    toml_path: Path = Field(
        description=(
            "Path to the directroy where the pyproject.toml file"
            "is located from the settings file."
        )
    )

    @property
    def pyproject_toml(self) -> dict[str, Any]:
        """Get the contents of pyproject.toml."""
        return tomllib.load((self.toml_path / "pyproject.toml").open("rb"))

    @property
    def app_version(self) -> str:
        """
        Get the deployed version: the image's git SHA, or pyproject.toml's version.

        The image sets APP_VERSION at build time, as pyproject.toml's version
        isn't bumped between deploys.
        """
        return (
            os.environ.get("APP_VERSION") or self.pyproject_toml["project"]["version"]
        )


class FeatureFlags(BaseModel):
    """Feature flags for the application."""

    enable_percolation: bool = True
    enable_canonical_candidate_search: bool = True
    enable_deep_deduplication: bool = False
    enable_automatic_deduplication_decisions: bool = False


class DedupCandidateScoringConfig(BaseModel):
    """Configuration for deduplication candidate search scoring."""

    max_author_clauses: int = Field(
        default=25,
        ge=1,
        le=100,
        description="Maximum author clauses in the ES dis_max query.",
    )
    min_author_token_length: int = Field(
        default=2,
        ge=1,
        le=5,
        description="Minimum token length for author name matching.",
    )
    candidate_k: int = Field(
        default=10,
        ge=1,
        le=1000,
        description="Default number of candidate references to retrieve.",
    )
    retrieval_timeout_seconds: float = Field(
        default=5.0,
        gt=0,
        description="Per-request Elasticsearch budget for ingestion-driven retrieval.",
    )
    default_retrieval_policy: RetrievalPolicyName = Field(
        default=RetrievalPolicyName.CANDIDATE_SELECTION_V2,
        description="Candidate retrieval policy used when no override is supplied.",
    )
    retrieval_terminate_after: int | None = Field(
        default=50_000,
        ge=1,
        description=(
            "Documents a single shard may collect for one deep deduplication "
            "retrieval before Elasticsearch stops it. A stopped search is reported "
            "as truncated and its hits are discarded. None disables the cap."
        ),
    )
    retrieval_search_timeout_seconds: float | None = Field(
        default=4.0,
        gt=0,
        description=(
            "Server-side time limit for one deep deduplication retrieval. Unlike "
            "the client budget, Elasticsearch stops working when it expires. A "
            "timed-out search is reported as truncated. None disables the limit."
        ),
    )


# Width of the evidence sampler's digest. A sample rate needing more bits than the
# digest holds would select nothing, so it bounds the exponent as well.
EVIDENCE_SAMPLE_DIGEST_BITS = 64


class DedupAssessmentRecordingConfig(BaseModel):
    """Configuration for recording deduplication assessment evidence."""

    evidence_sample_rate_bits: int | None = Field(
        default=6,
        ge=0,
        le=EVIDENCE_SAMPLE_DIGEST_BITS,
        description="Rate at which uninteresting assessments also keep their "
        "evidence, one in 2 ** N. An assessment whose best score came within the "
        "near-miss margin of the threshold, or that failed to score a candidate, "
        "keeps its evidence regardless; this decides how many of the rest join them. "
        "0 keeps all of them, null keeps none of them. Every assessment records "
        "whether it was in the sample, interesting or not.",
    )
    # At the 0.85 threshold this reaches the 0.32 that a title, author and year
    # match alone scores, the largest group of near misses.
    near_miss_margin: float = Field(
        default=0.55,
        ge=0,
        description="How far below the threshold a best score still keeps its "
        "evidence, so reviewers can see what nearly matched as well as what did.",
    )


class TelemetrySettings(BaseSettings):
    """Settings for sending telemetry, shared by every process's settings."""

    toml: TOML
    env: Environment
    otel_config: OTelConfig | None = None
    otel_enabled: bool = False
    sentry_dsn: str | None = Field(
        default=None,
        description="Sentry DSN. Error logs are reported to Sentry when set.",
    )

    @property
    def trace_repr(self) -> str | None:
        """Get a string representation of the config for tracing."""
        return None


class Settings(TelemetrySettings):
    """Settings model for API."""

    model_config = SettingsConfigDict(
        env_file=".env", env_file_encoding="utf-8", extra="ignore"
    )

    project_root: Path = Path(__file__).joinpath("../../..").resolve()
    toml: TOML = TOML(toml_path=project_root)

    feature_flags: FeatureFlags = FeatureFlags()
    dedup_scoring: DedupCandidateScoringConfig = DedupCandidateScoringConfig()
    dedup_assessment_recording: DedupAssessmentRecordingConfig = (
        DedupAssessmentRecordingConfig()
    )

    db_config: DatabaseConfig
    es_config: ESConfig
    azure_blob_config: AzureBlobConfig | None = None

    # Authentication provider selection
    auth_provider: Literal["azure", "keycloak", "both"] = Field(
        default="azure",
        description=(
            "The authentication provider to use: "
            "'azure', 'keycloak', or 'both' for multi-issuer."
        ),
    )

    # Azure AD settings
    azure_application_id: str
    azure_login_url: str = "https://login.microsoftonline.com"

    # Keycloak settings (used when auth_provider is "keycloak" or "both")
    keycloak_url: str | None = Field(
        default=None,
        description="The base URL of the Keycloak server (used for JWKS fetching).",
    )
    keycloak_issuer_url: str | None = Field(
        default=None,
        description=(
            "The issuer URL for token validation. Defaults to keycloak_url if not set. "
            "Useful when the token issuer differs from the internal Keycloak URL "
            "(e.g., in Docker where tokens are issued with localhost but JWKS is "
            "fetched via internal network)."
        ),
    )
    keycloak_realm: str = Field(
        default="destiny",
        description="The Keycloak realm name.",
    )
    keycloak_client_id: str | None = Field(
        default=None,
        description="The Keycloak client ID for token validation.",
    )

    @model_validator(mode="after")
    def _validate_keycloak_settings(self) -> Self:
        if self.auth_provider in ("keycloak", "both") and (
            not self.keycloak_url or not self.keycloak_client_id
        ):
            msg = (
                f"auth_provider='{self.auth_provider}' requires "
                "keycloak_url and keycloak_client_id to be set"
            )
            raise ValueError(msg)
        return self

    message_broker_url: str | None = None
    message_broker_namespace: str | None = None
    message_broker_queue_name: str = "taskiq"
    message_broker_priority_queue_name: str = "taskiq-priority"
    message_broker_low_priority_queue_name: str = "taskiq-low-priority"
    message_broker_queue_max_wait: float = Field(
        default=0.2,
        description=(
            "Max time to wait to receive messages on each task queue (in seconds)."
        ),
    )
    message_broker_idle_sleep: float = Field(
        default=2,
        description=(
            "Time to sleep after polling every task queue without receiving a "
            "message (in seconds)."
        ),
    )
    message_broker_paused_queues: set[Literal["high", "normal", "low"]] = Field(
        default_factory=set,
        description=(
            "Task queues the workers stop receiving from. Messages sent to a paused "
            "queue wait on it until it is unpaused."
        ),
    )

    cli_client_id: str | None = None
    app_name: str

    max_pending_enhancements_batch_size: int = Field(
        default=10000,
        description=(
            "Maximum number of pending enhancements to return in a single batch."
        ),
    )

    expire_pending_enhancements_batch_size: int = Field(
        default=10000,
        description=(
            "Maximum number of stale pending enhancements expired and replaced by a "
            "single run of the expire_pending_enhancements job."
        ),
    )

    search_enhancement_scan_page_size: int = Field(
        default=10000,
        description=(
            "References scanned per page when collecting a search-based enhancement "
            "request. Each page is one Elasticsearch round-trip and one bulk insert; "
            "must not exceed the Elasticsearch result window (10,000)."
        ),
    )

    max_lookup_reference_query_length: int = Field(
        default=100,
        description=(
            "Maximum number of identifiers to allow in a single reference lookup query."
        ),
    )

    max_reference_export_size: int = Field(
        default=10000,
        description=(
            "Maximum number of reference IDs allowed in a single reference export "
            "request. Requests exceeding this are rejected."
        ),
    )

    max_single_file_search_export_size: int = Field(
        default=10_000,
        description=(
            "Maximum number of references a search export may match to be produced "
            "as a single file. Also the most a caller not entitled to large exports "
            "may export."
        ),
    )

    max_search_export_size: int = Field(
        default=20_000_000,
        description=(
            "Maximum number of references a search export may match, for callers "
            "entitled to large exports. Requests exceeding this are rejected."
        ),
    )

    search_export_chunk_size: int = Field(
        default=1000,
        gt=0,
        le=10_000,
        description=(
            "Number of references in each chunk of a search export too large to "
            "export as one file."
        ),
    )

    max_search_page_size: int = Field(
        default=100,
        ge=20,
        le=10_000,
        description="Maximum number of references a caller may request per page "
        "of search results. At least the default page size of 20, which callers "
        "get when they don't ask for one.",
    )

    default_es_indexing_chunk_size: int = Field(
        default=1000,
        description=(
            "Number of records to process in a single chunk when indexing to "
            "Elasticsearch."
        ),
    )
    es_indexing_chunk_size_override: dict[ESIndexingOperation, int] = Field(
        default_factory=dict,
        description=("Override the default Elasticsearch indexing chunk size."),
    )

    es_reference_repair_max_batch_size: int = Field(
        default=1000,
        description=(
            "Maximum number of reference records that may be repaired in a single "
            "task. Caps both the partition size used when distributing a full "
            "reference index repair and the size of a caller-supplied subset accepted "
            "by the repair endpoint. Be wary that if increased too far, then the "
            "`repair_reference_index_for_chunk` task will require `long_running=True` "
            "and subsequent lock management."
        ),
    )

    default_es_percolation_chunk_size: int = Field(
        default=1000,
        description=(
            "Number of records to process in a single chunk when percolating to "
            "Elasticsearch."
        ),
    )
    es_percolation_chunk_size_override: dict[ESPercolationOperation, int] = Field(
        default_factory=dict,
        description=("Override the default Elasticsearch percolation chunk size."),
    )

    import_reference_retry_count: int = Field(
        default=3,
        description=(
            "Number of times to retry importing a reference before marking it as "
            "failed. We only retry on errors we are confident can be resolved - eg "
            "network issues or inconsistent database state being loaded in parallel."
        ),
    )

    # Message lock renewal configuration
    message_lock_renewal_duration: int = Field(
        default=3600 * 3,  # 3 hours
        description=(
            "Duration in seconds to keep renewing message locks. "
            "Should be longer than expected processing time."
        ),
    )

    default_upload_file_chunk_size: int = Field(
        default=1,
        description=(
            "Number of records to process in a single file chunk when uploading."
        ),
    )
    upload_file_chunk_size_override: dict[UploadFile, int] = Field(
        default_factory=lambda: {UploadFile.SEARCH_EXPORT: 1000},
        description=("Override the default upload file chunk size."),
    )

    default_download_file_chunk_size: Literal[1] = Field(
        default=1,
        description=(
            "Number of records to process in a single file chunk when downloading."
            "Not configurable or used, just representing that we stream line-by-line "
            "at this point."
        ),
    )

    presigned_url_expiry_seconds: int = Field(
        default=3600,
        description="The number of seconds a signed URL is valid for.",
    )

    es_aggregation_max_buckets: int = Field(
        default=1000,
        ge=1,
        le=65_536,
        description=(
            "Maximum buckets returned per Elasticsearch terms aggregation. "
            "Capped at the Elasticsearch cluster default for `search.max_buckets`."
        ),
    )

    es_cross_facet_max_cells: int = Field(
        default=50_000,
        ge=1,
        le=65_536,
        description=(
            "Maximum aggregation buckets a cross-facet matrix may materialise "
            "(the nested terms agg counts parent buckets too, so for axes sized "
            "(a, b) this is a + a*b). Kept below the Elasticsearch cluster default "
            "for `search.max_buckets` so a large matrix is refused with a 400 rather "
            "than aborting the query server-side."
        ),
    )

    vocabulary_host: str = Field(
        default="evidence-repository.org",
        description=(
            "Base host for vocabulary URIs accepted by vocabulary URI inputs. The "
            "supplied URL must be a subdomain of this host."
        ),
    )

    full_text_max_byte_size: int = Field(
        default=1024**3,
        description=(
            "Maximum size in bytes accepted when fetching a remote full-text "
            "source. Aborts the stream and rejects the enhancement if exceeded."
        ),
    )

    default_pending_enhancement_lease_duration: datetime.timedelta = Field(
        default=iso8601_duration_adapter.validate_python("PT10M"),
        description=(
            "The default duration to lease pending enhancements for, provided "
            "in ISO 8601 duration format eg 'PT10M'."
        ),
    )

    env: Environment = Field(
        default=Environment.PRODUCTION,
        description="The environment the app is running in.",
    )

    tests_use_rabbitmq: bool = Field(
        default=False,
        description=(
            "Whether to use RabbitMQ for tests. Only used in test environment. "
            "If false, uses in-memory broker."
        ),
    )

    bypass_auth: bool | None = Field(
        default=None,
        description=(
            "Override auth bypass behavior. When None (default), auth is bypassed "
            "only when running locally (ENV=local/test). Set to False to enforce "
            "auth even locally."
        ),
    )

    log_level: LogLevel = Field(
        default=LogLevel.INFO,
        description="The log level for the application. "
        "This applies to both opentelemetry and standard logging.",
    )

    allowed_import_domains: list[str] = Field(
        default=["blob.core.windows.net"],
        description=(
            "Allowed domain suffixes for import storage URLs. "
            "URLs whose hostname does not match are rejected with 403. "
            "Empty list disables the check."
        ),
    )

    cors_allow_origins: list[str] = Field(
        default_factory=list,
        description="List of allowed origins for CORS.",
    )

    trusted_unique_identifier_types: set[ExternalIdentifierType] = Field(
        default_factory=set,
        description=(
            "Set of external identifier types that are considered trusted unique "
            "identifiers for references. These are used to shortcut deduplication. "
            "If empty, shortcutting is essentially feature-flagged off."
        ),
    )

    @property
    def running_locally(self) -> bool:
        """Return True if the app is running locally."""
        return self.env in Environment.local_envs()

    @property
    def should_bypass_auth(self) -> bool:
        """
        Return True if auth should be bypassed.

        Auth can only be bypassed when running locally (ENV=local/test).
        """
        if not self.running_locally:
            return False
        if self.bypass_auth is not None:
            return self.bypass_auth
        return True

    @property
    def trace_repr(self) -> str:
        """Get a string representation of the config for tracing."""
        return (
            f"feature_flags={self.feature_flags.model_dump_json()},"
            "trusted_unique_identifier_types="
            f"{[t.value for t in self.trusted_unique_identifier_types]}"
        )


@lru_cache(maxsize=1)
def get_settings() -> Settings:
    """Get a cached settings object."""
    return Settings()
