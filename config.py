"""Settings for the Tesla voice command service.

Secrets come from .env (gitignored -- this repo is public); everything else has
a default here. Required keys are collected and reported together at startup so
a fresh deployment fails once with a full list instead of one key at a time.

Some names are accepted under two spellings. The design doc calls them
PROXY_BASE / TOKEN_FILE / VEHICLE_VIN; the .env written during the Postman
phase used TESLA_-prefixed names. Both work, doc name wins.
"""

from __future__ import annotations

import os
from dataclasses import dataclass
from pathlib import Path

from dotenv import load_dotenv

BASE_DIR = Path(__file__).resolve().parent

load_dotenv(BASE_DIR / ".env")

DEFAULT_FLEET_API_BASE = "https://fleet-api.prd.na.vn.cloud.tesla.com"
DEFAULT_PROXY_BASE = "https://localhost:4443"
TESLA_TOKEN_URL = "https://auth.tesla.com/oauth2/v3/token"

# The endpoint sits on the public internet behind nothing but this token, so a
# short one is a real risk rather than a style preference.
MIN_BEARER_TOKEN_LENGTH = 16


class ConfigError(RuntimeError):
    """Required settings are missing or unusable."""


def _env(*names: str, default: str | None = None) -> str | None:
    for name in names:
        value = os.environ.get(name)
        if value is not None and value.strip():
            return value.strip()
    return default


def _env_bool(*names: str, default: bool) -> bool:
    value = _env(*names)
    if value is None:
        return default
    return value.lower() in {"1", "true", "yes", "on"}


def _env_float(*names: str, default: float) -> float:
    value = _env(*names)
    if value is None:
        return default
    try:
        return float(value)
    except ValueError as exc:
        raise ConfigError(f"{names[0]} must be a number, got {value!r}") from exc


def _env_int(*names: str, default: int) -> int:
    return int(_env_float(*names, default=float(default)))


def _resolve(path_value: str) -> Path:
    path = Path(path_value).expanduser()
    return path if path.is_absolute() else (BASE_DIR / path)


@dataclass(frozen=True)
class Settings:
    # Tesla OAuth app
    client_id: str
    client_secret: str
    token_url: str
    fleet_api_base: str

    # This vehicle
    vin: str

    # Local command-signing proxy
    proxy_base: str
    proxy_tls_cert: Path | None
    proxy_verify_ssl: bool
    proxy_tls_check_hostname: bool

    # Inbound auth (phone -> server)
    endpoint_bearer_token: str
    rate_limit_max: int
    rate_limit_window: float

    # Token persistence and refresh-ahead
    token_file: Path
    refresh_buffer_seconds: float
    min_refresh_delay_seconds: float

    # Timeouts and wake polling
    proxy_timeout: float
    fleet_timeout: float
    wake_poll_interval: float
    wake_poll_attempts: int

    # Logging
    log_file: Path
    log_max_bytes: int
    log_backup_count: int
    log_level: str

    @property
    def audience(self) -> str:
        """Tesla's token endpoint wants the Fleet API host as the audience."""
        return self.fleet_api_base

    @property
    def proxy_verify(self) -> str | bool:
        """The `verify` value for requests when hostname checking is on.

        When hostname checking is off, tesla_client builds its own SSL context
        from proxy_tls_cert instead and this is not consulted.
        """
        if not self.proxy_verify_ssl:
            return False
        if self.proxy_tls_cert is not None:
            return str(self.proxy_tls_cert)
        return True


def load_settings() -> Settings:
    missing: list[str] = []

    def required(*names: str) -> str:
        value = _env(*names)
        if value is None:
            missing.append(names[0])
            return ""
        return value

    client_id = required("TESLA_CLIENT_ID")
    client_secret = required("TESLA_CLIENT_SECRET")
    vin = required("VEHICLE_VIN", "TESLA_VIN")
    endpoint_bearer_token = required("ENDPOINT_BEARER_TOKEN")

    if missing:
        raise ConfigError(
            "Missing required setting(s) in .env: "
            + ", ".join(missing)
            + ". See .env.example."
        )

    if len(endpoint_bearer_token) < MIN_BEARER_TOKEN_LENGTH:
        raise ConfigError(
            f"ENDPOINT_BEARER_TOKEN must be at least {MIN_BEARER_TOKEN_LENGTH} "
            "characters. Generate one with: python -c "
            '"import secrets; print(secrets.token_urlsafe(32))"'
        )

    cert_value = _env("PROXY_TLS_CERT", "TESLA_PROXY_TLS_CERT")
    if cert_value is not None:
        proxy_tls_cert: Path | None = _resolve(cert_value)
    else:
        default_cert = BASE_DIR / "tesla-proxy" / "config" / "tls-cert.pem"
        proxy_tls_cert = default_cert if default_cert.exists() else None

    if proxy_tls_cert is not None and not proxy_tls_cert.exists():
        raise ConfigError(f"PROXY_TLS_CERT points at a missing file: {proxy_tls_cert}")

    return Settings(
        client_id=client_id,
        client_secret=client_secret,
        token_url=_env("TESLA_TOKEN_URL", default=TESLA_TOKEN_URL),
        fleet_api_base=_env(
            "TESLA_FLEET_API_BASE", "FLEET_API_BASE", default=DEFAULT_FLEET_API_BASE
        ).rstrip("/"),
        vin=vin,
        proxy_base=_env(
            "PROXY_BASE", "TESLA_PROXY_BASE", default=DEFAULT_PROXY_BASE
        ).rstrip("/"),
        proxy_tls_cert=proxy_tls_cert,
        proxy_verify_ssl=_env_bool(
            "PROXY_VERIFY_SSL", "TESLA_PROXY_VERIFY_SSL", default=True
        ),
        # Tesla's documented cert command produces CN=localhost with no
        # subjectAltName, and urllib3 v2 dropped the CN fallback, so hostname
        # matching cannot succeed against a stock proxy cert. Pinning that exact
        # certificate as the trust root is the control that actually matters on
        # a loopback connection; hostname matching adds nothing on 127.0.0.1.
        # Set true only if the cert was regenerated with a SAN (see README).
        proxy_tls_check_hostname=_env_bool("PROXY_TLS_CHECK_HOSTNAME", default=False),
        endpoint_bearer_token=endpoint_bearer_token,
        rate_limit_max=_env_int("RATE_LIMIT_MAX", default=5),
        rate_limit_window=_env_float("RATE_LIMIT_WINDOW_SECONDS", default=60.0),
        token_file=_resolve(_env("TOKEN_FILE", "TESLA_TOKEN_FILE", default="token.json")),
        refresh_buffer_seconds=_env_float("REFRESH_BUFFER_SECONDS", default=1800.0),
        min_refresh_delay_seconds=_env_float("MIN_REFRESH_DELAY_SECONDS", default=60.0),
        proxy_timeout=_env_float("PROXY_TIMEOUT_SECONDS", default=10.0),
        fleet_timeout=_env_float("FLEET_TIMEOUT_SECONDS", default=15.0),
        wake_poll_interval=_env_float("WAKE_POLL_INTERVAL_SECONDS", default=3.0),
        wake_poll_attempts=_env_int("WAKE_POLL_ATTEMPTS", default=10),
        log_file=_resolve(_env("LOG_FILE", default="logs/tesla-voice.log")),
        log_max_bytes=_env_int("LOG_MAX_BYTES", default=1_000_000),
        log_backup_count=_env_int("LOG_BACKUP_COUNT", default=5),
        log_level=_env("LOG_LEVEL", default="INFO").upper(),
    )
