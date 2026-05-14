"""
Application configuration.

All settings are read from environment variables. This is a deliberate choice
for the single-athlete deployment described in the README; for multi-athlete
setups a database would be more appropriate.

The `Settings` object is instantiated once at import time and reused. If a
required variable is missing, the process fails fast at startup rather than
later during a webhook delivery.
"""

from __future__ import annotations

import os
from dataclasses import dataclass


class ConfigError(RuntimeError):
    """Raised when a required environment variable is missing or invalid."""


def _required(name: str) -> str:
    """Read a required env var or raise a clear error."""
    value = os.environ.get(name)
    if not value:
        raise ConfigError(
            f"Required environment variable {name!r} is not set. "
            f"See README.md for setup instructions."
        )
    return value


def _optional(name: str, default: str) -> str:
    return os.environ.get(name, default)


def _bool(name: str, default: bool) -> bool:
    raw = os.environ.get(name)
    if raw is None:
        return default
    return raw.strip().lower() in {"1", "true", "yes", "on"}


@dataclass(frozen=True)
class Settings:
    """Immutable application settings.

    Attributes:
        strava_client_id: OAuth client ID from your Strava API application.
        strava_client_secret: OAuth client secret. Treat as a password.
        strava_refresh_token: Long-lived refresh token for the single athlete
            whose activities this service will enrich.
        strava_athlete_id: Numeric Strava athlete ID. Used to reject webhook
            events that aren't for this user.
        strava_verify_token: Arbitrary secret string used during the Strava
            webhook subscription handshake. We pick this; Strava echoes it.
        strava_subscription_id: The numeric ID Strava assigned when the
            webhook subscription was created. Used to reject spoofed events.
            Optional — if not set, subscription_id is not validated (useful
            during first-time setup).
        rewrite_title: If True, the service will overwrite activity titles.
            Defaults to False because auto-renaming is easy to regret.
        host: Bind address for the HTTP server.
        port: Bind port for the HTTP server.
        state_file: Path to a JSON file that records processed activity IDs
            so re-delivered webhooks don't double-append to descriptions.
        log_level: Python logging level name.
        poll_interval_hours: How often the backfill runner sweeps recent
            activities. Defaults to 6. Set to 0 to disable polling entirely
            (webhook-only mode).
        poll_lookback_days: How far back each backfill sweep looks. Defaults
            to 7. The processor's idempotency checks make a generous
            lookback safe.
    """

    strava_client_id: str
    strava_client_secret: str
    strava_refresh_token: str
    strava_athlete_id: int
    strava_verify_token: str
    strava_subscription_id: int | None
    rewrite_title: bool
    host: str
    port: int
    state_file: str
    log_level: str
    poll_interval_hours: float
    poll_lookback_days: int

    @classmethod
    def from_env(cls) -> "Settings":
        """Construct settings from the current process environment."""
        try:
            athlete_id = int(_required("STRAVA_ATHLETE_ID"))
        except ValueError as exc:
            raise ConfigError("STRAVA_ATHLETE_ID must be an integer") from exc

        sub_id_raw = os.environ.get("STRAVA_SUBSCRIPTION_ID")
        subscription_id: int | None
        if sub_id_raw:
            try:
                subscription_id = int(sub_id_raw)
            except ValueError as exc:
                raise ConfigError(
                    "STRAVA_SUBSCRIPTION_ID must be an integer if set"
                ) from exc
        else:
            subscription_id = None

        try:
            port = int(_optional("PORT", "8000"))
        except ValueError as exc:
            raise ConfigError("PORT must be an integer") from exc

        try:
            poll_interval_hours = float(_optional("POLL_INTERVAL_HOURS", "6"))
        except ValueError as exc:
            raise ConfigError("POLL_INTERVAL_HOURS must be numeric") from exc
        if poll_interval_hours < 0:
            raise ConfigError("POLL_INTERVAL_HOURS must be >= 0")

        try:
            poll_lookback_days = int(_optional("POLL_LOOKBACK_DAYS", "7"))
        except ValueError as exc:
            raise ConfigError("POLL_LOOKBACK_DAYS must be an integer") from exc
        if poll_lookback_days < 1:
            raise ConfigError("POLL_LOOKBACK_DAYS must be >= 1")

        return cls(
            strava_client_id=_required("STRAVA_CLIENT_ID"),
            strava_client_secret=_required("STRAVA_CLIENT_SECRET"),
            strava_refresh_token=_required("STRAVA_REFRESH_TOKEN"),
            strava_athlete_id=athlete_id,
            strava_verify_token=_required("STRAVA_VERIFY_TOKEN"),
            strava_subscription_id=subscription_id,
            rewrite_title=_bool("REWRITE_TITLE", default=False),
            host=_optional("HOST", "0.0.0.0"),
            port=port,
            state_file=_optional("STATE_FILE", "/data/processed.json"),
            log_level=_optional("LOG_LEVEL", "INFO"),
            poll_interval_hours=poll_interval_hours,
            poll_lookback_days=poll_lookback_days,
        )
