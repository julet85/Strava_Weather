"""
Open-Meteo weather client.

Open-Meteo is a free weather API requiring no key. We use the archive/historical
forecast endpoint to retrieve conditions at the activity's start time and
starting coordinates.

Only the hourly fields we actually render are requested, keeping responses
small and obvious.
"""

from __future__ import annotations

import logging
from dataclasses import dataclass
from datetime import datetime, timezone

import httpx

logger = logging.getLogger(__name__)

# We use the "forecast" endpoint with past_days because the "archive" endpoint
# has a lag of several days, but the forecast endpoint serves recent past
# hours for the same location. This is the same trick most enrichment tools
# use to handle "just finished a ride" cases.
FORECAST_URL = "https://api.open-meteo.com/v1/forecast"

HTTP_TIMEOUT_SECONDS = 10.0


@dataclass(frozen=True)
class WeatherSnapshot:
    """A single hour's weather conditions at the ride's start."""

    temperature_c: float
    apparent_temperature_c: float
    wind_speed_kmh: float
    wind_direction_deg: float
    precipitation_mm: float
    humidity_pct: float
    weather_code: int
    uv_index: float = 0.0  # 0–11+; 0 when at night or unavailable


# Mapping from Open-Meteo WMO weather codes to a short human label.
# Sourced from https://open-meteo.com/en/docs. Kept minimal on purpose:
# the description line should be terse.
_WEATHER_CODE_LABELS: dict[int, str] = {
    0: "Clear",
    1: "Mainly clear",
    2: "Partly cloudy",
    3: "Overcast",
    45: "Fog",
    48: "Rime fog",
    51: "Light drizzle",
    53: "Drizzle",
    55: "Heavy drizzle",
    61: "Light rain",
    63: "Rain",
    65: "Heavy rain",
    66: "Freezing rain",
    67: "Heavy freezing rain",
    71: "Light snow",
    73: "Snow",
    75: "Heavy snow",
    77: "Snow grains",
    80: "Light showers",
    81: "Showers",
    82: "Heavy showers",
    85: "Snow showers",
    86: "Heavy snow showers",
    95: "Thunderstorm",
    96: "Thunderstorm with hail",
    99: "Severe thunderstorm",
}


def describe_weather_code(code: int) -> str:
    """Return a short human label for a WMO weather code."""
    return _WEATHER_CODE_LABELS.get(code, f"Code {code}")


class WeatherClient:
    """Fetches historical hourly weather from Open-Meteo."""

    def __init__(self, http_client: httpx.Client | None = None) -> None:
        self._http = http_client or httpx.Client(timeout=HTTP_TIMEOUT_SECONDS)

    def get_weather_at(
        self,
        latitude: float,
        longitude: float,
        when_utc: datetime,
    ) -> WeatherSnapshot | None:
        """Get weather at a given location and UTC time.

        Returns None if the API returns no data for that hour (e.g., the
        coordinates fall outside the dataset). Callers must handle None
        gracefully — weather enrichment is best-effort.
        """
        # Open-Meteo wants the timezone to match how we query times.
        # We pass UTC consistently to avoid ambiguity.
        if when_utc.tzinfo is None:
            when_utc = when_utc.replace(tzinfo=timezone.utc)
        when_utc = when_utc.astimezone(timezone.utc)

        date_str = when_utc.strftime("%Y-%m-%d")

        params = {
            "latitude": f"{latitude:.4f}",
            "longitude": f"{longitude:.4f}",
            "hourly": ",".join(
                [
                    "temperature_2m",
                    "apparent_temperature",
                    "relative_humidity_2m",
                    "precipitation",
                    "weather_code",
                    "wind_speed_10m",
                    "wind_direction_10m",
                    "uv_index",
                ]
            ),
            "wind_speed_unit": "kmh",
            "timezone": "UTC",
            "start_date": date_str,
            "end_date": date_str,
        }

        try:
            response = self._http.get(FORECAST_URL, params=params)
        except httpx.HTTPError as exc:
            logger.warning("Weather lookup failed: %s", exc)
            return None

        if response.status_code != 200:
            logger.warning(
                "Weather API returned %s: %s",
                response.status_code,
                response.text,
            )
            return None

        data = response.json()
        hourly = data.get("hourly") or {}
        times: list[str] = hourly.get("time") or []
        if not times:
            return None

        # Open-Meteo returns ISO timestamps like "2025-05-11T07:00".
        # We want the hour that contains the activity's start time.
        target_hour_str = when_utc.strftime("%Y-%m-%dT%H:00")
        try:
            idx = times.index(target_hour_str)
        except ValueError:
            logger.info(
                "No exact hourly match for %s; weather skipped",
                target_hour_str,
            )
            return None

        def _at(key: str) -> float:
            series = hourly.get(key) or []
            return float(series[idx]) if idx < len(series) else float("nan")

        return WeatherSnapshot(
            temperature_c=_at("temperature_2m"),
            apparent_temperature_c=_at("apparent_temperature"),
            wind_speed_kmh=_at("wind_speed_10m"),
            wind_direction_deg=_at("wind_direction_10m"),
            precipitation_mm=_at("precipitation"),
            humidity_pct=_at("relative_humidity_2m"),
            weather_code=int(_at("weather_code")),
            uv_index=_at("uv_index"),
        )

    def close(self) -> None:
        self._http.close()
