"""
Reverse geocoding via OpenStreetMap Nominatim.

Nominatim's usage policy requires:
  - A descriptive User-Agent identifying the application
  - At most 1 request per second
  - No bulk/heavy use

For our case (≤2 lookups per activity, activities arrive at most every few
minutes) this is well within personal-use limits.

Reference: https://operations.osmfoundation.org/policies/nominatim/
"""

from __future__ import annotations

import logging
import time
from dataclasses import dataclass
from threading import Lock

import httpx

logger = logging.getLogger(__name__)

ENDPOINT = "https://nominatim.openstreetmap.org/reverse"
USER_AGENT = "strava-webhook/1.0 (personal cycling enrichment)"
HTTP_TIMEOUT_SECONDS = 10.0
MIN_INTERVAL_SECONDS = 1.0  # Nominatim TOS


@dataclass(frozen=True)
class Place:
    """A human-readable place name with progressively-coarser fields."""

    suburb: str | None
    city: str | None
    state: str | None

    def short_label(self) -> str:
        """Pick the most specific non-empty label, e.g. 'South Perth'."""
        return self.suburb or self.city or self.state or "Unknown"


class GeocoderClient:
    """Thread-safe Nominatim client with a built-in rate limit."""

    def __init__(self, http_client: httpx.Client | None = None) -> None:
        self._http = http_client or httpx.Client(
            timeout=HTTP_TIMEOUT_SECONDS,
            headers={"User-Agent": USER_AGENT},
        )
        self._last_call: float = 0.0
        self._lock = Lock()

    def reverse(self, latitude: float, longitude: float) -> Place | None:
        """Resolve a coordinate to a Place.

        Returns None on any error — geocoding is best-effort.
        """
        # Respect Nominatim's 1 req/sec rate limit, even across threads.
        with self._lock:
            wait = self._last_call + MIN_INTERVAL_SECONDS - time.monotonic()
            if wait > 0:
                time.sleep(wait)
            self._last_call = time.monotonic()

        try:
            response = self._http.get(
                ENDPOINT,
                params={
                    "lat": f"{latitude:.5f}",
                    "lon": f"{longitude:.5f}",
                    "format": "jsonv2",
                    # zoom=14 ≈ suburb-level granularity, which is what we
                    # want — too high and you get street names, too low and
                    # everything becomes "Perth".
                    "zoom": "14",
                    "addressdetails": "1",
                },
            )
        except httpx.HTTPError as exc:
            logger.warning("Geocoder request failed: %s", exc)
            return None

        if response.status_code != 200:
            logger.warning("Geocoder returned %s", response.status_code)
            return None

        try:
            data = response.json()
        except ValueError:
            return None
        addr = data.get("address") or {}

        # Nominatim's address fields vary by country; pull the best candidate
        # from a priority list.
        suburb = (
            addr.get("suburb")
            or addr.get("neighbourhood")
            or addr.get("village")
            or addr.get("hamlet")
        )
        city = (
            addr.get("city")
            or addr.get("town")
            or addr.get("municipality")
            or addr.get("county")
        )
        state = addr.get("state")

        return Place(suburb=suburb, city=city, state=state)

    def close(self) -> None:
        self._http.close()
