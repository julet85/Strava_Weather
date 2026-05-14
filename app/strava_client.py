"""
Strava API client.

Responsibilities:
- Exchange the long-lived refresh token for a short-lived access token,
  caching it in memory until shortly before expiry.
- Provide typed-ish helpers for the two endpoints we actually use:
  GET /activities/{id} and PUT /activities/{id}.

Design notes:
- We don't persist the access token to disk. Strava access tokens last six
  hours; on each restart we just refresh once. This avoids any token-on-disk
  concerns for the single-athlete deployment.
- All HTTP calls have a timeout; we never let the webhook handler hang
  forever waiting for Strava.
- We raise StravaAPIError on non-2xx responses so callers can decide whether
  to log and drop or propagate.
"""

from __future__ import annotations

import logging
import time
from typing import Any

import httpx

logger = logging.getLogger(__name__)

# Strava API endpoints. Kept as module constants so tests can patch them.
TOKEN_URL = "https://www.strava.com/api/v3/oauth/token"
API_BASE = "https://www.strava.com/api/v3"

# We refresh slightly before actual expiry to avoid racing the clock.
TOKEN_REFRESH_LEEWAY_SECONDS = 60

# Network timeout for every Strava call. Strava's API is normally fast;
# anything beyond this is almost certainly a problem worth surfacing.
HTTP_TIMEOUT_SECONDS = 15.0


class StravaAPIError(RuntimeError):
    """Raised when Strava returns a non-success response."""

    def __init__(self, status_code: int, message: str) -> None:
        super().__init__(f"Strava API error {status_code}: {message}")
        self.status_code = status_code


class StravaClient:
    """Thin wrapper around the Strava REST API.

    The client is safe to reuse across requests; it holds an httpx.Client
    internally and caches the current access token.
    """

    def __init__(
        self,
        client_id: str,
        client_secret: str,
        refresh_token: str,
        http_client: httpx.Client | None = None,
    ) -> None:
        self._client_id = client_id
        self._client_secret = client_secret
        # The refresh token can itself be rotated by Strava on refresh; we
        # keep the latest one in memory. If Strava rotates it, the operator
        # must update STRAVA_REFRESH_TOKEN to survive a process restart.
        # We log a warning when rotation happens so this is visible.
        self._refresh_token = refresh_token
        self._access_token: str | None = None
        self._access_expires_at: float = 0.0
        # Allow injection for tests; otherwise build our own client.
        self._http = http_client or httpx.Client(timeout=HTTP_TIMEOUT_SECONDS)

    # ------------------------------------------------------------------
    # Token management
    # ------------------------------------------------------------------

    def _refresh_access_token(self) -> None:
        """Exchange the refresh token for a new access token."""
        logger.info("Refreshing Strava access token")
        response = self._http.post(
            TOKEN_URL,
            data={
                "client_id": self._client_id,
                "client_secret": self._client_secret,
                "grant_type": "refresh_token",
                "refresh_token": self._refresh_token,
            },
        )
        if response.status_code != 200:
            raise StravaAPIError(response.status_code, response.text)

        payload = response.json()
        self._access_token = payload["access_token"]
        # `expires_at` is an absolute UNIX timestamp from Strava.
        self._access_expires_at = float(payload["expires_at"])

        new_refresh = payload.get("refresh_token")
        if new_refresh and new_refresh != self._refresh_token:
            # Strava occasionally rotates refresh tokens. The new one is only
            # held in memory; the operator must persist it manually if they
            # want it to survive a restart. We surface this loudly.
            logger.warning(
                "Strava rotated the refresh token. Update STRAVA_REFRESH_TOKEN "
                "in your environment to: %s",
                new_refresh,
            )
            self._refresh_token = new_refresh

    def _ensure_access_token(self) -> str:
        """Return a valid access token, refreshing if needed."""
        now = time.time()
        if (
            self._access_token is None
            or now >= self._access_expires_at - TOKEN_REFRESH_LEEWAY_SECONDS
        ):
            self._refresh_access_token()
        # mypy: after refresh, this is non-None.
        assert self._access_token is not None
        return self._access_token

    def _auth_headers(self) -> dict[str, str]:
        return {"Authorization": f"Bearer {self._ensure_access_token()}"}

    # ------------------------------------------------------------------
    # Public endpoints
    # ------------------------------------------------------------------

    def get_activity(self, activity_id: int) -> dict[str, Any]:
        """Fetch a single activity by ID.

        Returns the full activity payload as a dict.
        """
        url = f"{API_BASE}/activities/{activity_id}"
        response = self._http.get(url, headers=self._auth_headers())
        if response.status_code != 200:
            raise StravaAPIError(response.status_code, response.text)
        return response.json()

    def get_activity_streams(
        self,
        activity_id: int,
        keys: list[str],
    ) -> dict[str, list[float]]:
        """Fetch time-series streams for an activity.

        Strava's streams endpoint returns arrays of values sampled at each
        recorded point. We request only the keys we need (altitude, heartrate,
        cadence, etc.) to keep responses small.

        Returns a dict mapping each requested key to its data array. Keys not
        available for this activity (no HRM connected, no cadence sensor)
        will be missing from the returned dict.
        """
        url = f"{API_BASE}/activities/{activity_id}/streams"
        response = self._http.get(
            url,
            headers=self._auth_headers(),
            params={"keys": ",".join(keys), "key_by_type": "true"},
        )
        if response.status_code != 200:
            # Streams may be missing for very old activities. Don't make a
            # missing stream fatal — return an empty dict instead of raising.
            if response.status_code == 404:
                return {}
            raise StravaAPIError(response.status_code, response.text)
        payload = response.json() or {}
        out: dict[str, list[float]] = {}
        # With key_by_type=true Strava returns {key: {"data": [...], ...}, ...}
        for key, stream in payload.items():
            if isinstance(stream, dict) and isinstance(stream.get("data"), list):
                out[key] = stream["data"]
        return out

    def list_recent_activities(
        self,
        after_epoch: int,
        *,
        per_page: int = 30,
        max_pages: int = 10,
    ) -> list[dict[str, Any]]:
        """List the athlete's activities started after `after_epoch`.

        Strava's `/athlete/activities` endpoint returns summary objects
        (less data than `get_activity`). For backfill we only need each
        activity's `id` and `sport_type`; the processor re-fetches the
        full payload before enriching.

        Pagination: we walk pages until either an empty page is returned
        or `max_pages` is reached. The cap is a safety net for an
        unexpectedly noisy account.
        """
        url = f"{API_BASE}/athlete/activities"
        out: list[dict[str, Any]] = []
        for page in range(1, max_pages + 1):
            response = self._http.get(
                url,
                headers=self._auth_headers(),
                params={
                    "after": after_epoch,
                    "page": page,
                    "per_page": per_page,
                },
            )
            if response.status_code != 200:
                raise StravaAPIError(response.status_code, response.text)
            batch = response.json()
            if not batch:
                break
            out.extend(batch)
            if len(batch) < per_page:
                # Last page reached; no need to ask for another.
                break
        return out

    def update_activity(
        self,
        activity_id: int,
        *,
        name: str | None = None,
        description: str | None = None,
    ) -> dict[str, Any]:
        """Update an activity's name and/or description.

        Only the fields explicitly passed are sent. Strava treats omitted
        fields as unchanged, which is exactly what we want.
        """
        payload: dict[str, Any] = {}
        if name is not None:
            payload["name"] = name
        if description is not None:
            payload["description"] = description

        if not payload:
            # Nothing to do; don't waste a request.
            return {}

        url = f"{API_BASE}/activities/{activity_id}"
        response = self._http.put(
            url,
            headers=self._auth_headers(),
            data=payload,
        )
        if response.status_code != 200:
            raise StravaAPIError(response.status_code, response.text)
        return response.json()

    def close(self) -> None:
        """Release the underlying HTTP client."""
        self._http.close()
