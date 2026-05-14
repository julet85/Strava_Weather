"""
Bureau of Meteorology (BoM) observations client.

For Australian rides, BoM provides far more accurate weather than a gridded
global model. We use BoM's public JSON observation feeds.

Trade-offs:
- BoM only serves the most recent ~72 hours of observations. For older
  activities (backfill of week-old rides), this client returns None and
  the caller falls back to Open-Meteo.
- We hardcode a small list of Perth-area stations. Add stations to
  `_PERTH_STATIONS` to extend coverage.
- BoM publishes data at hh:00 and hh:30. We pick the observation closest
  in time to the activity's start.

Public BoM JSON endpoints don't have formal terms for programmatic use,
but personal/low-volume use is widely accepted. We identify ourselves with
a polite user-agent and cache per-station results for the session.
"""

from __future__ import annotations

import logging
import math
from dataclasses import dataclass
from datetime import datetime, timezone

import httpx

from .weather import WeatherSnapshot

logger = logging.getLogger(__name__)

HTTP_TIMEOUT_SECONDS = 10.0
USER_AGENT = "strava-webhook/1.0 (personal use)"


@dataclass(frozen=True)
class _Station:
    """A BoM observation station and its JSON URL."""

    name: str
    latitude: float
    longitude: float
    json_url: str


# Perth metro and nearby stations. Station IDs and JSON paths verified
# against bom.gov.au's product pages. Extend this list to add coverage for
# rides outside Perth metro.
#
# All URLs use https because BoM redirects http→https; the client follows
# redirects, but starting at the https URL saves a round trip.
_PERTH_STATIONS: list[_Station] = [
    _Station(
        name="Perth Metro",
        latitude=-31.9192,
        longitude=115.8728,
        json_url="https://www.bom.gov.au/fwo/IDW60901/IDW60901.94608.json",
    ),
    _Station(
        name="Perth Airport",
        latitude=-31.9275,
        longitude=115.9764,
        json_url="https://www.bom.gov.au/fwo/IDW60901/IDW60901.94610.json",
    ),
    _Station(
        name="Swanbourne",
        latitude=-31.9594,
        longitude=115.7619,
        json_url="https://www.bom.gov.au/fwo/IDW60901/IDW60901.94614.json",
    ),
    _Station(
        name="Jandakot",
        latitude=-32.0975,
        longitude=115.8814,
        json_url="https://www.bom.gov.au/fwo/IDW60901/IDW60901.94609.json",
    ),
    _Station(
        name="Garden Island",
        latitude=-32.2406,
        longitude=115.6803,
        json_url="https://www.bom.gov.au/fwo/IDW60901/IDW60901.95607.json",
    ),
    _Station(
        name="Gooseberry Hill",
        latitude=-31.9542,
        longitude=116.0556,
        json_url="https://www.bom.gov.au/fwo/IDW60901/IDW60901.94615.json",
    ),
    _Station(
        name="Bickley",
        latitude=-32.0050,
        longitude=116.1372,
        json_url="https://www.bom.gov.au/fwo/IDW60901/IDW60901.95610.json",
    ),
    _Station(
        name="Mandurah",
        latitude=-32.5256,
        longitude=115.7400,
        json_url="https://www.bom.gov.au/fwo/IDW60901/IDW60901.94605.json",
    ),
]


def _haversine_km(lat1: float, lng1: float, lat2: float, lng2: float) -> float:
    """Great-circle distance between two points in kilometres."""
    r = 6371.0
    p1, p2 = math.radians(lat1), math.radians(lat2)
    dp = math.radians(lat2 - lat1)
    dl = math.radians(lng2 - lng1)
    a = math.sin(dp / 2) ** 2 + math.cos(p1) * math.cos(p2) * math.sin(dl / 2) ** 2
    return 2 * r * math.asin(math.sqrt(a))


def _nearest_station(lat: float, lng: float) -> _Station | None:
    """Find the closest known BoM station to a coordinate, within ~50 km.

    Returns None if no station is within range — the caller should then fall
    back to a different weather source.
    """
    best: tuple[float, _Station] | None = None
    for st in _PERTH_STATIONS:
        d = _haversine_km(lat, lng, st.latitude, st.longitude)
        if best is None or d < best[0]:
            best = (d, st)
    if best is None or best[0] > 50:
        return None
    return best[1]


class BomClient:
    """BoM observations client. Returns None when data isn't available."""

    def __init__(self, http_client: httpx.Client | None = None) -> None:
        self._http = http_client or httpx.Client(
            timeout=HTTP_TIMEOUT_SECONDS,
            headers={"User-Agent": USER_AGENT},
            # BoM redirects http→https; without this we get a 301 that we
            # treat as a failure and fall back to Open-Meteo unnecessarily.
            follow_redirects=True,
        )

    def get_weather_at(
        self,
        latitude: float,
        longitude: float,
        when_utc: datetime,
    ) -> tuple[WeatherSnapshot, str] | None:
        """Fetch the BoM observation closest in time to `when_utc`.

        Returns a tuple of (snapshot, station_name) on success, or None
        when no nearby station has data for that time (typically because
        the ride is older than BoM's 72-hour observation window).
        """
        station = _nearest_station(latitude, longitude)
        if station is None:
            logger.info("No BoM station within 50 km of (%.3f, %.3f)", latitude, longitude)
            return None

        try:
            response = self._http.get(station.json_url)
        except httpx.HTTPError as exc:
            logger.warning("BoM fetch failed for %s: %s", station.name, exc)
            return None
        if response.status_code != 200:
            logger.warning(
                "BoM returned %s for %s", response.status_code, station.name
            )
            return None

        try:
            payload = response.json()
        except ValueError:
            logger.warning("BoM response was not JSON")
            return None

        observations = (payload.get("observations") or {}).get("data") or []
        if not observations:
            return None

        # Find the observation closest in time to when_utc.
        if when_utc.tzinfo is None:
            when_utc = when_utc.replace(tzinfo=timezone.utc)
        when_utc = when_utc.astimezone(timezone.utc)

        best_obs = None
        best_delta = float("inf")
        for obs in observations:
            obs_time_str = obs.get("aifstime_utc")  # e.g. "20260511090000"
            if not obs_time_str:
                continue
            try:
                obs_time = datetime.strptime(
                    obs_time_str, "%Y%m%d%H%M%S"
                ).replace(tzinfo=timezone.utc)
            except ValueError:
                continue
            delta = abs((obs_time - when_utc).total_seconds())
            if delta < best_delta:
                best_delta = delta
                best_obs = obs

        if best_obs is None:
            return None
        # Reject if the closest observation is more than 90 minutes off —
        # better to fall back than to report stale data.
        if best_delta > 90 * 60:
            logger.info(
                "Closest BoM obs for %s is %.0f min off target time; skipping",
                station.name,
                best_delta / 60,
            )
            return None

        snapshot = _obs_to_snapshot(best_obs)
        if snapshot is None:
            return None
        return snapshot, station.name

    def close(self) -> None:
        self._http.close()


def _obs_to_snapshot(obs: dict) -> WeatherSnapshot | None:
    """Convert a BoM observation dict to our internal WeatherSnapshot.

    Returns None if temperature is missing (a fairly basic completeness
    check — without temp, the snapshot is useless).
    """
    temp = obs.get("air_temp")
    if temp is None:
        return None
    apparent = obs.get("apparent_t")
    humidity = obs.get("rel_hum")
    wind_kmh = obs.get("wind_spd_kmh")
    wind_dir = obs.get("wind_dir")  # compass string like "SSW"
    rain_since_9am = obs.get("rain_trace") or "0"

    # Convert compass string to degrees (rough — sufficient for a description).
    deg = _compass_to_degrees(wind_dir) if isinstance(wind_dir, str) else 0.0

    # BoM provides cloud cover summary text but no WMO code; we synthesise
    # a code from `cloud` text and `weather` fields. Default to "Clear" (0).
    code = _bom_weather_code(obs)

    try:
        rain_mm = float(rain_since_9am)
    except (TypeError, ValueError):
        rain_mm = 0.0

    return WeatherSnapshot(
        temperature_c=float(temp),
        apparent_temperature_c=float(apparent) if apparent is not None else float(temp),
        wind_speed_kmh=float(wind_kmh) if wind_kmh is not None else 0.0,
        wind_direction_deg=deg,
        # BoM publishes only cumulative rain since 9 am, not hourly. This is
        # an approximation; for an hour-precise value we'd need to diff two
        # observations. For the description it's "wet or not", which is enough.
        precipitation_mm=rain_mm,
        humidity_pct=float(humidity) if humidity is not None else 0.0,
        weather_code=code,
    )


_COMPASS_DEGREES: dict[str, float] = {
    "N": 0, "NNE": 22.5, "NE": 45, "ENE": 67.5,
    "E": 90, "ESE": 112.5, "SE": 135, "SSE": 157.5,
    "S": 180, "SSW": 202.5, "SW": 225, "WSW": 247.5,
    "W": 270, "WNW": 292.5, "NW": 315, "NNW": 337.5,
}


def _compass_to_degrees(s: str) -> float:
    return _COMPASS_DEGREES.get(s.upper().strip(), 0.0)


def _bom_weather_code(obs: dict) -> int:
    """Map BoM's `cloud` / `weather` text to a WMO-ish code.

    Very approximate. Used only for the human label.
    """
    weather = (obs.get("weather") or "").lower()
    cloud = (obs.get("cloud") or "").lower()

    if "thunder" in weather:
        return 95
    if "heavy rain" in weather or "showers" in weather:
        return 65
    if "rain" in weather or "shower" in weather:
        return 63
    if "drizzle" in weather:
        return 53
    if "fog" in weather:
        return 45
    if "overcast" in cloud:
        return 3
    if "cloudy" in cloud or "partly" in cloud:
        return 2
    if "mostly clear" in cloud or "fine" in weather:
        return 1
    return 0  # Clear
