import sys
import tempfile
from functools import lru_cache
from pathlib import Path
from typing import Optional

from pydantic import AliasChoices, Field, SecretStr
from pydantic_settings import BaseSettings, SettingsConfigDict

PROJECT_ROOT = Path(__file__).resolve().parents[3]
_ROOT_ENV_FILE = PROJECT_ROOT / ".env"
_TESTS_ENV_FILE = PROJECT_ROOT / "tests" / ".env"


def _resolve_env_files() -> tuple[Path, ...]:
    """Resolve .env files: project-root .env first, then tests/.env during pytest runs."""
    env_files: list[Path] = [_ROOT_ENV_FILE]
    if "pytest" in sys.modules:
        env_files.append(_TESTS_ENV_FILE)
    cwd_env = Path(".env").resolve()
    if cwd_env not in (_ROOT_ENV_FILE, _TESTS_ENV_FILE):
        env_files.append(cwd_env)
    return tuple(env_files)


class Settings(BaseSettings):
    model_config = SettingsConfigDict(
        env_prefix="GOSMART_GS_",
        env_file=_resolve_env_files(),
        env_file_encoding="utf-8",
        extra="ignore",
    )

    # Server Core Settings
    APP_NAME: str = Field(default="Gosmart.Health GRAPHITE", description="Application Name")
    APP_VERSION: str = Field(default="0.1.5", description="API Version")
    DEBUG: bool = Field(default=False, description="Debug mode flag")
    DEV_MODE: bool = Field(
        default=False,
        description="Enable development mode (relaxes Neo4j offline connectivity failures during startup)",
    )
    HOST: str = Field(default="0.0.0.0", description="FastAPI host binding")
    PORT: int = Field(default=8086, description="FastAPI HTTP port")
    RELOAD: bool = Field(default=True, description="Uvicorn auto-reload")
    API_V1_PREFIX: str = Field(default="/api/v1", description="API v1 route prefix")

    # Logging Configuration (structlog & rotation)
    LOG_LEVEL: str = Field(default="INFO", description="Logging level (DEBUG, INFO, WARNING, ERROR, CRITICAL)")
    LOG_FORMAT: str = Field(default="json", description="Console log format: 'json' or 'console'")
    LOG_DIR: str = Field(default="./logs", description="Directory where rotating log files are saved")
    LOG_FILE: str = Field(default="gosmart_gs.log", description="Base name for log file")
    LOG_ROTATION_DAYS: int = Field(default=7, description="Auto-rotate log files every N days (default: 7)")
    LOG_BACKUP_COUNT: int = Field(default=8, description="Number of rotated 7-day backup files to keep")
    LOG_TO_FILE: bool = Field(default=True, description="Enable rotating file logging")

    # Graph Database (Neo4j)
    DB_CONNECTION_URI: str = Field(
        default="bolt://localhost:7687",
        validation_alias=AliasChoices(
            "GOSMART_GS_DB_CONNECTION_URI",
            "NEO4J_URI",
        ),
        description="Neo4j connection URI (e.g. bolt://localhost:7687 or neo4j://...)",
    )
    DB_USER: str = Field(
        default="neo4j",
        validation_alias=AliasChoices(
            "GOSMART_GS_DB_USER",
            "NEO4J_USERNAME",
        ),
        description="Neo4j username",
    )
    #
    # NOTE: To read SecretStr from environment variables, use .get_secret_value() method,
    # e.g. os.environ.get("GOSMART_GS_DB_PASSWORD").get_secret_value()
    DB_PASSWORD: SecretStr = Field(
        default=SecretStr("password"),
        validation_alias=AliasChoices(
            "GOSMART_GS_DB_PASSWORD",
            "NEO4J_PASSWORD",
        ),
        description="Neo4j password",
    )
    DB_DATABASE: str = Field(
        default="neo4j",
        validation_alias=AliasChoices(
            "GOSMART_GS_DB_DATABASE",
            "NEO4J_DATABASE",
        ),
        description="Neo4j database name",
    )
    DB_MAX_CONNECTION_LIFETIME: int = Field(default=3600, description="Max connection lifetime in seconds")
    DB_MAX_CONNECTION_POOL_SIZE: int = Field(default=50, description="Max connection pool size")
    DB_CONNECT_RETRY_TIMEOUT_SEC: int = Field(
        default=600,
        ge=0,
        description=(
            "Maximum total seconds to retry Neo4j connectivity in production mode "
            "(when DEV_MODE is False) before failing startup; 0 retries indefinitely"
        ),
    )
    DB_CONNECT_RETRY_INITIAL_DELAY_SEC: float = Field(
        default=2.0,
        gt=0.0,
        description="Initial backoff delay in seconds between Neo4j connectivity retries",
    )
    DB_CONNECT_RETRY_MAX_DELAY_SEC: float = Field(
        default=30.0,
        gt=0.0,
        description="Maximum backoff delay in seconds between Neo4j connectivity retries",
    )
    DB_AURA_INSTANCE_ID: Optional[str] = Field(
        default=None,
        validation_alias=AliasChoices(
            "GOSMART_GS_DB_AURA_INSTANCE_ID",
            "GOSMART_GS_AURA_INSTANCEID",
            "AURA_INSTANCEID",
        ),
        description="Neo4j Aura Instance ID (optional metadata)",
    )
    DB_AURA_INSTANCE_NAME: Optional[str] = Field(
        default=None,
        validation_alias=AliasChoices(
            "GOSMART_GS_DB_AURA_INSTANCE_NAME",
            "GOSMART_GS_AURA_INSTANCENAME",
            "AURA_INSTANCENAME",
        ),
        description="Neo4j Aura Instance Name (optional metadata)",
    )

    # FHIR Integration Settings
    FHIR_BASE_URL: str = Field(default="", description="FHIR URL root. Empty disables FHIR")
    FHIR_POLL_SEC: int = Field(default=120, description="FHIR polling interval to check for DiagnosticReport")
    FHIR_ACCESSION_SYSTEM: str = Field(
        default="",
        description="System for the Accession Number",
    )
    FHIR_PATIENT_ID_SYSTEM: str = Field(
        default="urn:oid:2.16.840.1.113883.4.3.25",
        description="System for the Patient ID/ MRN",
    )
    FHIR_CONTEXT_CACHE_TTL_SEC: int = Field(
        default=300,
        ge=0,
        description="TTL in seconds for the in-memory Encounter clinical context cache (0 disables caching)",
    )
    FHIR_CONTEXT_CACHE_MAX_SIZE: int = Field(
        default=256,
        ge=1,
        description="Maximum number of Encounter clinical contexts retained in the in-memory TTL cache",
    )

    # HL7 v2 MLLP Settings (base defaults; overridden per-group by HL7Configuration nodes)
    HL7_ENABLED: bool = Field(
        default=False,
        description="Enable HL7 v2 plain MLLP TCP listeners on startup",
    )
    HL7_HOST: str = Field(
        default="0.0.0.0",
        description="Default bind host for HL7 v2 MLLP listeners",
    )
    HL7_PORT: int = Field(
        default=2575,
        ge=1,
        le=65535,
        description="Default TCP port for fallback HL7 v2 MLLP listener (default: 2575)",
    )
    HL7_APP_NAME: str = Field(
        default="GOSMART_GRAPHITE",
        description="Default Receiving Application name (MSH-5 / ACK MSH-3)",
    )
    HL7_FACILITY: str = Field(
        default="GOSMART_HEALTH",
        description="Default Receiving Facility name (MSH-6 / ACK MSH-4)",
    )
    HL7_FETCH_MAX_RETRIES: int = Field(
        default=3,
        ge=0,
        description="Max internal retries in FhirActor for transient downstream FHIR errors",
    )
    HL7_FETCH_RETRY_BACKOFF_SEC: float = Field(
        default=1.0,
        gt=0.0,
        description="Base exponential backoff delay (seconds) for FhirActor transient error retries",
    )

    # Dynamic LLM Configuration Security Settings
    LLM_CONFIG_ENCRYPTION_KEY: Optional[SecretStr] = Field(
        default=None,
        description=(
            "Optional Fernet key or passphrase for encrypting stored LLM_Config api_key values at rest in Neo4j"
        ),
    )

    # Clinical NLU Settings (gosmart-clinical-nlu)
    NLU_MODEL_PATH: str = Field(
        default="./nlu_models/intent_models.zip",
        description="Path to the bundled gosmart-clinical-nlu intent models ZIP archive",
    )

    # Storage Root URI
    STORAGE_ROOT_URI: str = Field(
        default="file:///tmp/gosmart_dicom_storage",
        description="Storage root URI (e.g. file:///path, gs://..., s3://..., az://..., \\\\unc\\share)",
    )
    DICOM_STAGING_DIR: str = Field(
        default_factory=lambda: str(Path(tempfile.gettempdir()) / "gosmart_graphite" / "staging"),
        description="Local temporary staging directory for incoming DICOM C-STORE capture before actor ingestion",
    )

    # Storage Migration Settings (local <-> cloud)
    STORAGE_MIGRATION_MAX_WORKERS: int = Field(
        default=4,
        ge=1,
        description="Worker pool size for StorageMigrationActor",
    )
    STORAGE_MIGRATION_CHUNK_BYTES: int = Field(
        default=8 * 1024 * 1024,
        ge=64 * 1024,
        description="Streaming chunk size in bytes for storage migration (default: 8 MiB)",
    )
    STORAGE_MIGRATION_VERIFY_MODE: str = Field(
        default="zero_egress",
        description="Default integrity verification mode: 'zero_egress' or 'sha256_readback'",
    )
    STORAGE_MIGRATION_MAX_RETRIES: int = Field(
        default=3,
        ge=0,
        description="Maximum transient-error retries per object during storage migration",
    )
    STORAGE_MIGRATION_RETRY_BACKOFF_SEC: float = Field(
        default=2.0,
        gt=0.0,
        description="Base exponential backoff delay in seconds between storage migration retries",
    )
    STORAGE_MIGRATION_MAX_BANDWIDTH_MBPS: float = Field(
        default=0.0,
        ge=0.0,
        description="Optional bandwidth throttle in Mbps for storage migration (0 = unlimited)",
    )
    STORAGE_MIGRATION_DELETE_SOURCE_DEFAULT: bool = Field(
        default=False,
        description="Default delete_source flag for storage migrations (kept False to prevent data loss)",
    )
    STORAGE_MIGRATION_BATCH_SIZE: int = Field(
        default=100,
        ge=1,
        description="Neo4j pagination batch size for storage migration queries",
    )
    STORAGE_MIGRATION_ALLOW_LOCAL_ROOTS: str = Field(
        default="",
        description=(
            "Comma-separated allowlist of local filesystem roots permitted for storage migration "
            "(empty defaults to STORAGE_ROOT_URI + active DICOMConfiguration storage_root_uri roots)"
        ),
    )

    # Cloud Storage Credentials & Endpoints (Supports both standard SDK env vars and GOSMART_GS_ prefix)
    GOOGLE_APPLICATION_CREDENTIALS: Optional[SecretStr] = Field(
        default=None,
        validation_alias=AliasChoices("GOOGLE_APPLICATION_CREDENTIALS", "GOSMART_GS_GOOGLE_APPLICATION_CREDENTIALS"),
        description="Path to Google Cloud Service Account credentials JSON",
    )
    GOOGLE_CLOUD_PROJECT: Optional[str] = Field(
        default=None,
        validation_alias=AliasChoices("GOOGLE_CLOUD_PROJECT", "GCP_PROJECT", "GOSMART_GS_GOOGLE_CLOUD_PROJECT"),
        description="Google Cloud Project ID",
    )
    GCS_ENDPOINT_URL: Optional[str] = Field(
        default=None,
        validation_alias=AliasChoices("GCS_ENDPOINT_URL", "STORAGE_EMULATOR_HOST", "GOSMART_GS_GCS_ENDPOINT_URL"),
        description="Custom GCS endpoint or emulator host",
    )

    AWS_ACCESS_KEY_ID: Optional[str] = Field(
        default=None,
        validation_alias=AliasChoices("AWS_ACCESS_KEY_ID", "GOSMART_GS_AWS_ACCESS_KEY_ID"),
        description="AWS Access Key ID",
    )
    AWS_SECRET_ACCESS_KEY: Optional[SecretStr] = Field(
        default=None,
        validation_alias=AliasChoices("AWS_SECRET_ACCESS_KEY", "GOSMART_GS_AWS_SECRET_ACCESS_KEY"),
        description="AWS Secret Access Key",
    )
    AWS_SESSION_TOKEN: Optional[SecretStr] = Field(
        default=None,
        validation_alias=AliasChoices("AWS_SESSION_TOKEN", "GOSMART_GS_AWS_SESSION_TOKEN"),
        description="AWS Temporary Session Token",
    )
    AWS_DEFAULT_REGION: Optional[str] = Field(
        default=None,
        validation_alias=AliasChoices("AWS_DEFAULT_REGION", "AWS_REGION", "GOSMART_GS_AWS_DEFAULT_REGION"),
        description="AWS Region name",
    )
    AWS_PROFILE: Optional[str] = Field(
        default=None,
        validation_alias=AliasChoices("AWS_PROFILE", "GOSMART_GS_AWS_PROFILE"),
        description="AWS shared credentials profile name",
    )
    AWS_ENDPOINT_URL: Optional[str] = Field(
        default=None,
        validation_alias=AliasChoices("AWS_ENDPOINT_URL", "AWS_S3_ENDPOINT_URL", "GOSMART_GS_AWS_ENDPOINT_URL"),
        description="Custom S3 endpoint URL (MinIO/LocalStack)",
    )

    AZURE_STORAGE_CONNECTION_STRING: Optional[str] = Field(
        default=None,
        validation_alias=AliasChoices("AZURE_STORAGE_CONNECTION_STRING", "GOSMART_GS_AZURE_STORAGE_CONNECTION_STRING"),
        description="Azure Blob Storage Connection String",
    )
    AZURE_STORAGE_ACCOUNT_NAME: Optional[str] = Field(
        default=None,
        validation_alias=AliasChoices("AZURE_STORAGE_ACCOUNT_NAME", "GOSMART_GS_AZURE_STORAGE_ACCOUNT_NAME"),
        description="Azure Storage Account Name",
    )
    AZURE_STORAGE_ACCOUNT_KEY: Optional[SecretStr] = Field(
        default=None,
        validation_alias=AliasChoices("AZURE_STORAGE_ACCOUNT_KEY", "GOSMART_GS_AZURE_STORAGE_ACCOUNT_KEY"),
        description="Azure Storage Account Key",
    )
    AZURE_STORAGE_SAS_TOKEN: Optional[SecretStr] = Field(
        default=None,
        validation_alias=AliasChoices("AZURE_STORAGE_SAS_TOKEN", "GOSMART_GS_AZURE_STORAGE_SAS_TOKEN"),
        description="Azure Storage SAS Token",
    )

    # DICOM Network (pynetdicom) Settings
    DICOM_AE_TITLE: str = Field(default="GOSMART_GRAPHITE", description="Application Entity Title")
    DICOM_SCP_PORT: int = Field(default=11112, description="DICOM C-STORE/C-ECHO SCP Port")
    DICOM_MAX_PDU: int = Field(default=16382, description="Maximum PDU length in bytes")
    DICOM_TRANSCODE_MAX_WORKERS: int = Field(
        default=4,
        ge=1,
        description="Worker pool size for DicomTranscodeActor",
    )
    DICOM_TRANSCODE_TIMEOUT_SEC: float = Field(
        default=60.0,
        gt=0.0,
        description="Timeout in seconds for synchronous transcode actor requests",
    )
    DICOM_JPEG_QUALITY: int = Field(
        default=90,
        ge=1,
        le=100,
        description="Default JPEG quality (1-100) for Color US JPEG Process 1 and WADO-RS JPEG rendering",
    )

    # Authentication & JWT Security Settings
    JWT_SECRET_KEY: SecretStr = Field(
        default=SecretStr("gosmart-graphite-dev-jwt-secret-key-change-in-production-min32chars"),
        description="Secret key for signing and verifying JWT tokens",
    )
    JWT_ALGORITHM: str = Field(default="HS256", description="JWT signing algorithm (e.g. HS256, RS256)")
    JWT_ACCESS_TOKEN_EXPIRE_MINUTES: int = Field(
        default=60, description="Access token expiration time in minutes (default: 60)"
    )
    JWT_REFRESH_TOKEN_EXPIRE_DAYS: int = Field(
        default=30, description="Refresh token expiration time in days (default: 30)"
    )
    API_KEY_PREFIX: str = Field(default="gs_live_", description="Standard prefix for generated API keys")
    GOOGLE_OAUTH_CLIENT_ID: Optional[str] = Field(
        default=None, description="Google OAuth2 / OIDC Client ID for federated authentication"
    )
    GOOGLE_OAUTH_CLIENT_SECRET: Optional[SecretStr] = Field(default=None, description="Google OAuth2 Client Secret")

    # Initial Platform Admin Bootstrapping & Recovery
    INITIAL_ADMIN_EMAIL: Optional[str] = Field(
        default="admin@gosmart.health",
        description="Initial bootstrap Platform Admin email",
    )
    INITIAL_ADMIN_PASSWORD: Optional[SecretStr] = Field(
        default=None,
        description="Initial bootstrap Platform Admin password (if set, auto-creates superuser on startup)",
    )
    INITIAL_ADMIN_USERNAME: str = Field(
        default="admin",
        description="Initial bootstrap Platform Admin username",
    )
    INITIAL_ADMIN_DISPLAY_NAME: str = Field(
        default="System Administrator",
        description="Initial Platform Admin display name",
    )
    FORCE_ADMIN_PASSWORD_RESET: bool = Field(
        default=False,
        description="Force reset admin password to INITIAL_ADMIN_PASSWORD on startup if account already exists",
    )

    # Audit Tracking Settings
    AUDIT_RETENTION_DAYS: int = Field(
        default=365,
        description="Audit log retention period in days (default: 365 days / 1 year)",
    )
    AUDIT_LOG_TO_DB: bool = Field(
        default=True,
        description="Enable Neo4j database persistence for audit logs",
    )

    # MCP Transport Security Settings
    MCP_ENABLE_DNS_REBINDING_PROTECTION: bool = Field(
        default=False,
        description=(
            "Enable MCP SDK DNS rebinding protection (Host/Origin header validation). "
            "Disabled by default so remote LAN/Tailscale MCP clients can connect; "
            "MCP endpoints remain protected by MCPAuthMiddleware."
        ),
    )
    MCP_ALLOWED_HOSTS: str = Field(
        default="127.0.0.1:*,localhost:*,[::1]:*",
        description=(
            "Comma-separated list of allowed Host header patterns when "
            "MCP_ENABLE_DNS_REBINDING_PROTECTION is enabled (e.g. 'localhost:*,manabusb3.local:*')."
        ),
    )
    MCP_ALLOWED_ORIGINS: str = Field(
        default="http://127.0.0.1:*,http://localhost:*,http://[::1]:*",
        description=(
            "Comma-separated list of allowed Origin header patterns when "
            "MCP_ENABLE_DNS_REBINDING_PROTECTION is enabled."
        ),
    )


@lru_cache
def get_settings() -> Settings:
    """Return cached application settings."""
    return Settings()
