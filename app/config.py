import os
import secrets
import uuid
from typing import Any, List, Union, Optional, Mapping
from pathlib import Path
from urllib.parse import quote_plus
from pydantic import field_validator
from pydantic import AliasChoices, Field
from pydantic_settings import BaseSettings
from app.utils.redaction import install_log_redaction

# Every entry point (the app, db-upgrade, the admin scripts) imports this
# module before anything can log, including import-time work such as the
# archive cache connecting to Redis. Installing here covers all of them.
install_log_redaction()


def normalize_no_proxy(value: str) -> str:
    """Rewrite NO_PROXY entries that httpx 0.28 cannot parse.

    httpx builds a URL pattern for every NO_PROXY entry when any client is
    created, so one bracketed IPv6 entry ("[::1]") or IPv6 range ("::1/128")
    makes every outbound request fail with InvalidURL ("Invalid port: ':1]'"),
    OIDC sign-in included. Brackets are dropped; an IPv6 range keeps only its
    address, since httpx matches no ranges anyway. Only httpx sees the result.
    """
    entries = []
    for entry in value.split(","):
        entry = entry.strip()
        if entry.startswith("[") and entry.endswith("]"):
            entry = entry[1:-1]
        if ":" in entry and "/" in entry and "://" not in entry:
            entry = entry.split("/", 1)[0]
        entries.append(entry)
    return ",".join(entries)


def _install_httpx_no_proxy_fix() -> None:
    """Normalize NO_PROXY for httpx alone. os.environ stays as set, so rclone
    and other subprocesses keep IPv6 ranges they can match."""
    try:
        import httpx._utils as httpx_utils
    except ImportError:
        return
    original = getattr(httpx_utils, "getproxies", None)
    if original is None or getattr(original, "_borg_ui_no_proxy", False):
        return

    def getproxies() -> dict:
        proxies = original()
        if proxies.get("no"):
            proxies = {**proxies, "no": normalize_no_proxy(proxies["no"])}
        return proxies

    getproxies._borg_ui_no_proxy = True
    httpx_utils.getproxies = getproxies


_install_httpx_no_proxy_fix()


def _packaged_version() -> str:
    """Read the version from VERSION, the one place it is written down.

    Resolved relative to this file rather than as an absolute /app/VERSION, so it
    is found in a checkout as well as in the image. With the absolute path,
    everything outside the container fell through to a hardcoded default and
    silently reported whatever that default last said.
    """
    try:
        return (Path(__file__).resolve().parents[1] / "VERSION").read_text().strip()
    except OSError:
        return ""


def resolve_database_url(env: Mapping[str, str], data_dir: str) -> str:
    """Work out which database to use, from most explicit to least.

    DATABASE_URL wins, so nothing existing changes. Otherwise DB_HOST switches
    to Postgres and the DSN is assembled here rather than handed over ready-made:
    a generated password may contain "/", "@", ":" or "%", any of which silently
    breaks a URL, and the resulting error points at the host or the credentials
    rather than at the quoting. Assembling it in one place means it is escaped
    exactly once.

    With neither, the database is a SQLite file under data_dir, as before.
    """
    if env.get("DATABASE_URL"):
        return env["DATABASE_URL"]

    host = env.get("DB_HOST")
    if not host:
        return f"sqlite:///{data_dir}/borg.db"

    missing = [name for name in ("DB_USER", "DB_PASSWORD") if not env.get(name)]
    if missing:
        # Falling back to SQLite here would start the application on a local
        # file while the real database sits untouched, and the two would drift
        # apart until someone noticed the data was missing.
        raise RuntimeError(
            f"DB_HOST is set but {' and '.join(missing)} "
            f"{'is' if len(missing) == 1 else 'are'} not. Refusing to fall back "
            "to SQLite, which would quietly run on the wrong database."
        )

    user = quote_plus(env["DB_USER"])
    password = quote_plus(env["DB_PASSWORD"])
    port = env.get("DB_PORT", "5432")
    name = env.get("DB_NAME", "borg")
    return f"postgresql+psycopg://{user}:{password}@{host}:{port}/{name}"


def resolve_ssh_home_dir(env: Mapping[str, str], ssh_keys_dir: str) -> str:
    """Directory the system SSH key pair is deployed to on disk.

    Defaults to ssh_keys_dir (``$DATA_DIR/ssh_keys``), so a native install
    (for example the Proxmox LXC running from /opt/borg-ui as root) keeps its
    keys next to the rest of its data without any extra configuration.

    SSH_HOME_DIR overrides it. The Docker entrypoint exports it as
    /home/borg/.ssh: normally that is a symlink to /data/ssh_keys, so both names
    are the same directory, but when a user bind-mounts /home/borg/.ssh the
    entrypoint keeps the mount and the keys must still land there so plain
    ``ssh`` in hooks finds them under ~/.ssh.
    """
    return env.get("SSH_HOME_DIR") or ssh_keys_dir


def resolve_instance_id(env: Mapping[str, str]) -> Optional[str]:
    """The licence instance id pinned by BORG_UI_INSTANCE_ID, or None.

    A malformed value raises instead of being ignored: ignoring it would mint
    a random id and take a fresh licence seat, the failure pinning prevents.
    """
    value = (env.get("BORG_UI_INSTANCE_ID") or "").strip()
    if not value:
        return None
    try:
        return str(uuid.UUID(value))
    except ValueError:
        raise ValueError(f"BORG_UI_INSTANCE_ID must be a UUID, got {value!r}") from None


def _csv_list(value: str) -> List[str]:
    return [item.strip() for item in (value or "").split(",") if item.strip()]


def resolve_secret_key_file(data_dir: str) -> Path:
    """Path of the persisted auto-generated SECRET_KEY under data_dir."""
    return Path(data_dir) / ".secret_key"


class Settings(BaseSettings):
    """Application settings"""

    # Application settings
    app_name: str = "Borg UI"
    debug: bool = False
    environment: str = "production"  # Default to production for safety

    # Data directory (for all persistent data) - this is the ONLY path users need to configure
    data_dir: str = "/data"

    # Security settings - auto-generated if not provided
    secret_key: str = ""  # Will be auto-generated on first run
    algorithm: str = "HS256"
    access_token_expire_minutes: int = 1440  # 24 hours
    # A login session ends this long after the sign-in, however often its
    # token is refreshed; the user signs in again.
    session_max_lifetime_minutes: int = 10080  # 7 days
    auth_rate_limit_enabled: bool = True
    auth_rate_limit_window_seconds: int = 900
    auth_rate_limit_max_attempts: int = 5
    auth_rate_limit_lockout_seconds: int = 900

    # Proxy authentication settings
    disable_authentication: bool = (
        False  # Disable built-in auth, trust reverse proxy headers
    )
    allow_insecure_no_auth: bool = False  # Disable all auth checks and impersonate a local user; unsafe outside local/dev use
    proxy_auth_header: str = (
        "X-Forwarded-User"  # Header containing authenticated username
    )
    proxy_auth_role_header: Optional[str] = (
        None  # Optional header containing global role
    )
    proxy_auth_all_repositories_role_header: Optional[str] = (
        None  # Optional header containing repository-wide role
    )
    proxy_auth_email_header: Optional[str] = (
        None  # Optional header containing authenticated email
    )
    proxy_auth_full_name_header: Optional[str] = (
        None  # Optional header containing authenticated full name
    )

    # Error reports to the analytics ingest (still skipped when a user opted out)
    error_reporting_enabled: bool = True

    # Licensing / activation settings
    activation_service_url: Optional[str] = "https://license.borgui.com"
    activation_public_key: Optional[str] = (
        "MCowBQYDK2VwAyEATF7UOvYKrNF6M8hZCrGwTRQjj7nhygMUr84AOYE7Zf8="
    )
    activation_timeout_seconds: int = 10
    activation_refresh_interval_hours: int = 24
    # Pins the licence instance id (BORG_UI_INSTANCE_ID), so a fresh database
    # keeps the same seat and entitlement. Read from the environment or .env.
    borg_ui_instance_id: Optional[str] = None

    @field_validator("borg_ui_instance_id", mode="before")
    @classmethod
    def _validate_instance_id(cls, value: Any) -> Optional[str]:
        return resolve_instance_id({"BORG_UI_INSTANCE_ID": value or ""})

    enable_startup_license_sync: bool = False

    # Database settings - auto-derived from data_dir
    database_url: str = ""  # Will be auto-derived from data_dir

    # SSH keys directory - auto-derived from data_dir
    ssh_keys_dir: str = ""  # Will be auto-derived from data_dir
    ssh_home_dir: str = ""  # Where the system key is deployed; see resolve_ssh_home_dir

    # Logging settings
    log_level: str = "INFO"
    log_file: str = ""  # Will be auto-derived from data_dir

    # Comma-separated lists, read from CORS_ORIGINS, TRUSTED_PROXIES and
    # OIDC_ALLOWED_RETURN_ORIGINS; the properties below give the parsed lists.
    cors_origins_csv: str = Field(
        default="http://localhost:7879,http://localhost:8000",
        validation_alias=AliasChoices("CORS_ORIGINS", "cors_origins_csv"),
    )
    trusted_proxies_csv: str = Field(
        default="127.0.0.1,::1",
        validation_alias=AliasChoices("TRUSTED_PROXIES", "trusted_proxies_csv"),
    )
    oidc_allowed_return_origins_csv: str = Field(
        default="",
        validation_alias=AliasChoices(
            "OIDC_ALLOWED_RETURN_ORIGINS", "oidc_allowed_return_origins_csv"
        ),
    )
    public_base_url: Optional[str] = None

    @property
    def cors_origins(self) -> List[str]:
        """Get CORS origins as list"""
        return _csv_list(self.cors_origins_csv)

    @cors_origins.setter
    def cors_origins(self, value: Union[str, List[str]]):
        """Set CORS origins from string or list"""
        if isinstance(value, list):
            self.cors_origins_csv = ",".join(value)
        else:
            self.cors_origins_csv = value

    @property
    def trusted_proxies(self) -> List[str]:
        if not self.trusted_proxies_csv.strip():
            return _csv_list(type(self).model_fields["trusted_proxies_csv"].default)
        return _csv_list(self.trusted_proxies_csv)

    @property
    def trusted_proxies_configured(self) -> bool:
        """Whether TRUSTED_PROXIES was set, rather than left at its default.
        A blank value counts as not set; a wrong one does not."""
        return "trusted_proxies_csv" in self.model_fields_set and bool(
            self.trusted_proxies_csv.strip()
        )

    @property
    def oidc_allowed_return_origins(self) -> List[str]:
        return [
            origin.rstrip("/")
            for origin in _csv_list(self.oidc_allowed_return_origins_csv)
        ]

    def get_local_mount_points(self) -> List[str]:
        """Get local mount points as list"""
        if not self.local_mount_points:
            return []
        return [
            path.strip() for path in self.local_mount_points.split(",") if path.strip()
        ]

    # Server settings
    host: str = "0.0.0.0"
    port: int = 8081
    workers: int = 2

    # Cache settings (legacy browse.py, being replaced by Redis cache)
    cache_enabled: bool = True
    cache_ttl: int = 300  # 5 minutes

    # Redis/Archive cache settings
    # Option 1: External Redis URL (takes precedence if set)
    # Format: redis://[password@]hostname:port/db, rediss:// for TLS, or unix:// for Unix sockets
    # Example: redis://192.168.1.100:6379/0 or redis://:password@remote-host:6379/0 or unix:///run/redis-socket/redis.sock?db=0
    redis_url: Optional[str] = None

    # Option 2: Local Redis (used if redis_url not set)
    redis_host: str = "localhost"
    redis_port: int = 6379
    redis_db: int = 0
    redis_password: Optional[str] = None

    # Cache behavior settings
    cache_ttl_seconds: int = 7200  # 2 hours
    cache_max_size_mb: int = 2048  # 2GB

    # Operations index: per-archive `borg info` calls per archive_sync run
    index_archive_info_per_run: int = 20

    # Operations index: change rows stored per archive before the rest is
    # collapsed into per-subtree summary rows (spec 6.7)
    index_history_max_rows: int = 200000

    # Operations index: wall-clock budget for one history_index run. Archives
    # past it stay `pending` for the next reconcile run, so a long backfill
    # cannot hold an index worker (and the index work of every other
    # repository) for hours. 0 disables the budget.
    index_history_seconds_per_run: int = 900

    # Backup settings
    max_backup_jobs: int = 5
    backup_timeout: int = 3600  # 1 hour

    # Borg operation timeouts (in seconds)
    # These can be increased for very large repositories (e.g., 830TB with 166 min cache build)
    borg_mount_timeout: int = (
        120  # 2 minutes - for borg mount operations (archive browsing)
    )
    borg_info_timeout: int = (
        600  # 10 minutes - for borg info operations (repo verification, stats)
    )
    borg_list_timeout: int = (
        600  # 10 minutes - for borg list operations (archives, files)
    )
    borg_init_timeout: int = (
        300  # 5 minutes - for borg init operations (new repo creation)
    )
    borg_extract_timeout: int = 3600  # 1 hour - for borg extract operations (restore)
    script_timeout: int = 120  # 2 minutes - for pre/post backup scripts
    source_size_timeout: int = (
        3600  # 1 hour - for du-based source size calculation (large datasets)
    )
    scan_timeout_seconds: int = 15  # Source discovery database scan timeout

    # Rclone-backed repository storage
    rclone_config_root: str = ""
    rclone_cache_root: str = ""
    rclone_sync_timeout: int = 14400
    rclone_hydrate_timeout: int = 14400
    rclone_default_transfers: int = 4
    rclone_default_checkers: int = 8

    # Whether "This machine" (host protection, first-start welcome, recovery
    # kit) is offered. False hides it; an existing plan stays an ordinary plan.
    this_machine_enabled: bool = True

    # Health check settings
    health_check_interval: int = 30
    health_check_timeout: int = 10

    # File browser settings
    # Comma-separated list of container paths where host directories are mounted
    # Used to highlight these paths in the file browser (like SSH mount points)
    local_mount_points: str = "/local"

    # Whether Borg UI runs in a container. Unset: detected (Docker,
    # Kubernetes). In a container, "This machine" protects the host only
    # through a mounted host root and never takes the container's own
    # filesystem for it. Set it where the detection is wrong.
    running_in_container: Optional[bool] = None

    class Config:
        env_file = ".env"
        case_sensitive = False
        extra = "ignore"

    def model_post_init(self, __context: Any) -> None:
        if not self.rclone_config_root:
            self.rclone_config_root = f"{self.data_dir}/rclone"
        if not self.rclone_cache_root:
            self.rclone_cache_root = f"{self.data_dir}/rclone-cache"


def derive_ssh_dirs(settings: "Settings", env: Mapping[str, str]) -> None:
    """Derive the SSH key directories from data_dir and the environment.

    Kept out of the module body so it can be exercised on a fresh Settings
    without re-importing the module.
    """
    settings.ssh_keys_dir = f"{settings.data_dir}/ssh_keys"
    settings.ssh_home_dir = resolve_ssh_home_dir(env, settings.ssh_keys_dir)


# Create settings instance
settings = Settings()

# Override data_dir from environment if provided
settings.data_dir = os.getenv("DATA_DIR", settings.data_dir)
if not os.getenv("RCLONE_CONFIG_ROOT"):
    settings.rclone_config_root = f"{settings.data_dir}/rclone"
if not os.getenv("RCLONE_CACHE_ROOT"):
    settings.rclone_cache_root = f"{settings.data_dir}/rclone-cache"

# AUTO-DERIVE all paths from data_dir
# Users only need to configure data_dir (via volume mount), everything else is automatic

# 1. Database URL
settings.database_url = resolve_database_url(os.environ, settings.data_dir)

# 2. SSH keys directory - always derived from data_dir
derive_ssh_dirs(settings, os.environ)

# 3. Log file - always derived from data_dir
settings.log_file = f"{settings.data_dir}/logs/borg-ui.log"

# 4. SECRET_KEY - auto-generate on first run if not provided
secret_key_file = resolve_secret_key_file(settings.data_dir)
env_secret_key = os.getenv("SECRET_KEY")

if env_secret_key:
    # Use environment variable if provided
    settings.secret_key = env_secret_key
elif secret_key_file.exists():
    # Load from persistent file
    settings.secret_key = secret_key_file.read_text().strip()
else:
    # Auto-generate and persist
    settings.secret_key = secrets.token_urlsafe(32)
    # Create data directory if it doesn't exist
    secret_key_file.parent.mkdir(parents=True, exist_ok=True)
    secret_key_file.write_text(settings.secret_key)
    secret_key_file.chmod(0o600)  # Secure permissions
    import logging

    logger = logging.getLogger(__name__)
    logger.info(f"Auto-generated SECRET_KEY and saved to {secret_key_file}")

# Other environment overrides
settings.environment = os.getenv("ENVIRONMENT", settings.environment)
settings.log_level = os.getenv("LOG_LEVEL", settings.log_level)
settings.port = int(os.getenv("PORT", settings.port))
settings.activation_service_url = os.getenv(
    "ACTIVATION_SERVICE_URL", settings.activation_service_url
)
settings.activation_public_key = os.getenv(
    "ACTIVATION_PUBLIC_KEY", settings.activation_public_key
)
settings.activation_timeout_seconds = int(
    os.getenv("ACTIVATION_TIMEOUT_SECONDS", settings.activation_timeout_seconds)
)


# Development checkouts and CI runners report the released version they were
# built from, so only production installs outside CI send error reports.
def error_reporting_allowed(environment: str, environ: Mapping[str, str]) -> bool:
    return environment == "production" and not environ.get("CI")


settings.error_reporting_enabled = settings.error_reporting_enabled and (
    error_reporting_allowed(settings.environment, os.environ)
)
settings.enable_startup_license_sync = os.getenv(
    "ENABLE_STARTUP_LICENSE_SYNC",
    "true" if settings.environment == "production" else "false",
).strip().lower() in {"1", "true", "yes", "on"}


def get_runtime_app_version() -> str:
    """The VERSION file wins over APP_VERSION.

    The image defaults APP_VERSION to "dev" (Dockerfile ARG), so reading the
    environment first would report "dev" for any image built without an explicit
    --build-arg.
    """
    return _packaged_version() or os.getenv("APP_VERSION", "0.0.0")


# Environment-specific overrides
if settings.environment == "production":
    settings.debug = False
elif settings.environment == "development":
    settings.debug = True
    settings.log_level = os.getenv("LOG_LEVEL", "DEBUG")


# Security validation
def validate_security_settings():
    """Validate critical security settings"""
    issues = []

    # Minimal validation - most security concerns are now auto-handled
    if settings.environment == "production":
        if len(settings.secret_key) < 32:
            issues.append(
                "WARNING: SECRET_KEY is too short (< 32 characters). "
                "Auto-generation failed or manual override is weak."
            )

        if settings.debug:
            issues.append(
                "WARNING: Debug mode is enabled in production. "
                "Set DEBUG=false or ENVIRONMENT=production to disable."
            )

    # Log warnings
    if issues:
        import logging

        logger = logging.getLogger(__name__)
        for issue in issues:
            logger.warning(issue)


# Run validation
validate_security_settings()
