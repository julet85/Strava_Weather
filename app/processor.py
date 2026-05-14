"""
Activity processing orchestrator.

For each eligible activity:
  1. Fetch the activity itself.
  2. Fetch streams (altitude / HR / cadence) — best-effort.
  3. Reverse-geocode start (and end, when different) — best-effort.
  4. Look up weather (BoM first, Open-Meteo fallback) — best-effort.
  5. Compute astronomy locally (sunrise/sunset/moon).
  6. Build the enriched description from the bundle.
  7. PUT the new description back to Strava.

Failure modes are kept granular: any single source failing degrades the
description but doesn't abort the whole update.
"""

from __future__ import annotations

import logging
from typing import Any

from .astronomy import moon_phase, sun_times
from .bom import BomClient
from .enrichment import (
    EnrichmentBundle,
    already_enriched,
    build_enriched_description,
    extract_end_latlng,
    extract_start_latlng,
    is_cycling_activity,
    parse_start_datetime,
)
from .geocoder import GeocoderClient, Place
from .history import ActivityHistory
from .polyline import decode_polyline, sample_evenly
from .state import ProcessedStore
from .strava_client import StravaAPIError, StravaClient
from .weather import WeatherClient, WeatherSnapshot

logger = logging.getLogger(__name__)


class ActivityProcessor:
    """Apply enrichment to a single activity, if eligible."""

    def __init__(
        self,
        strava: StravaClient,
        weather: WeatherClient,
        store: ProcessedStore,
        rewrite_title: bool,
        bom: BomClient | None = None,
        geocoder: GeocoderClient | None = None,
        history: ActivityHistory | None = None,
        suburb_sample_count: int = 6,
    ) -> None:
        self._strava = strava
        self._weather = weather
        self._bom = bom
        self._geocoder = geocoder
        self._history = history
        self._suburb_sample_count = suburb_sample_count
        self._store = store
        self._rewrite_title = rewrite_title

    def process(self, activity_id: int) -> None:
        """Fetch, enrich, and update an activity.

        Any error is logged but never raised; the webhook handler must
        always return 200 to Strava regardless of downstream issues.
        """
        if self._store.contains(activity_id):
            logger.info("Activity %s already processed; skipping", activity_id)
            return

        try:
            activity = self._strava.get_activity(activity_id)
        except StravaAPIError as exc:
            logger.error("Could not fetch activity %s: %s", activity_id, exc)
            return

        if not is_cycling_activity(activity):
            logger.info(
                "Activity %s is %s, not a ride; skipping",
                activity_id,
                activity.get("sport_type") or activity.get("type"),
            )
            self._store.add(activity_id)
            return

        existing_desc: str | None = activity.get("description")
        if already_enriched(existing_desc):
            logger.info(
                "Activity %s already contains an enrichment block; skipping",
                activity_id,
            )
            self._store.add(activity_id)
            return

        bundle = self._build_bundle(activity_id, activity, existing_desc)
        new_description = build_enriched_description(bundle)

        if new_description == (existing_desc or "").rstrip():
            logger.info(
                "Activity %s yielded no enrichment content; skipping update",
                activity_id,
            )
            self._store.add(activity_id)
            return

        update_kwargs: dict[str, Any] = {"description": new_description}
        if self._rewrite_title:
            update_kwargs["name"] = self._build_title(activity)

        try:
            self._strava.update_activity(activity_id, **update_kwargs)
        except StravaAPIError as exc:
            logger.error("Could not update activity %s: %s", activity_id, exc)
            return

        self._store.add(activity_id)
        logger.info("Enriched activity %s", activity_id)

    # ------------------------------------------------------------------
    # Data gathering
    # ------------------------------------------------------------------

    def _build_bundle(
        self,
        activity_id: int,
        activity: dict[str, Any],
        existing_desc: str | None,
    ) -> EnrichmentBundle:
        """Collect every optional enrichment input. Each step is best-effort."""
        start_coords = extract_start_latlng(activity)
        end_coords = extract_end_latlng(activity)
        when = parse_start_datetime(activity)

        weather, weather_source = self._lookup_weather(start_coords, when)
        start_place, end_place = self._lookup_places(start_coords, end_coords)
        sun = self._lookup_sun(start_coords, when)
        moon = self._lookup_moon(when)
        altitude, hr, cadence = self._lookup_streams(activity_id, activity)
        suburbs = self._lookup_suburbs(activity)
        history_fields = self._lookup_history(activity, when)

        return EnrichmentBundle(
            activity=activity,
            existing_description=existing_desc,
            weather=weather,
            weather_source=weather_source,
            start_place=start_place,
            end_place=end_place,
            sun_times=sun,
            moon=moon,
            altitude_stream=altitude,
            hr_stream=hr,
            cadence_stream=cadence,
            suburbs_crossed=suburbs,
            **history_fields,
        )

    def _lookup_weather(
        self,
        coords: tuple[float, float] | None,
        when: Any | None,
    ) -> tuple[WeatherSnapshot | None, str | None]:
        """Try BoM first, fall back to Open-Meteo."""
        if coords is None or when is None:
            return None, None
        lat, lng = coords

        # BoM: preferred for Australian rides.
        if self._bom is not None:
            try:
                result = self._bom.get_weather_at(lat, lng, when)
            except Exception:  # noqa: BLE001 — best effort
                logger.exception("BoM lookup raised; falling back")
                result = None
            if result is not None:
                snapshot, station_name = result
                return snapshot, f"BoM {station_name}"

        # Fall back to Open-Meteo (gridded model).
        try:
            snapshot = self._weather.get_weather_at(lat, lng, when)
        except Exception:  # noqa: BLE001
            logger.exception("Open-Meteo lookup raised")
            return None, None
        if snapshot is None:
            return None, None
        return snapshot, "Open-Meteo (modelled)"

    def _lookup_places(
        self,
        start_coords: tuple[float, float] | None,
        end_coords: tuple[float, float] | None,
    ) -> tuple[Place | None, Place | None]:
        if self._geocoder is None:
            return None, None
        start_place = None
        end_place = None
        if start_coords is not None:
            try:
                start_place = self._geocoder.reverse(*start_coords)
            except Exception:  # noqa: BLE001
                logger.exception("Geocoder failed for start")
        if end_coords is not None:
            # Skip the second geocode when start and end are basically the
            # same point — common for loops, and saves a rate-limited call.
            same = (
                start_coords is not None
                and abs(end_coords[0] - start_coords[0]) < 0.005
                and abs(end_coords[1] - start_coords[1]) < 0.005
            )
            if not same:
                try:
                    end_place = self._geocoder.reverse(*end_coords)
                except Exception:  # noqa: BLE001
                    logger.exception("Geocoder failed for end")
        return start_place, end_place

    def _lookup_sun(
        self,
        coords: tuple[float, float] | None,
        when: Any | None,
    ):
        if coords is None or when is None:
            return None
        try:
            return sun_times(when, coords[0], coords[1])
        except Exception:  # noqa: BLE001
            logger.exception("Sun-times calculation failed")
            return None

    def _lookup_moon(self, when: Any | None):
        if when is None:
            return None
        try:
            return moon_phase(when)
        except Exception:  # noqa: BLE001
            logger.exception("Moon-phase calculation failed")
            return None

    def _lookup_streams(
        self,
        activity_id: int,
        activity: dict[str, Any],
    ) -> tuple[list[float], list[float], list[float]]:
        """Fetch altitude, HR, and cadence streams. Returns empty lists on miss."""
        needs_hr = bool(activity.get("has_heartrate"))
        keys = ["altitude"]
        if needs_hr:
            keys.append("heartrate")
        keys.append("cadence")

        try:
            streams = self._strava.get_activity_streams(activity_id, keys)
        except StravaAPIError as exc:
            logger.warning("Streams unavailable for %s: %s", activity_id, exc)
            return [], [], []

        return (
            streams.get("altitude", []),
            streams.get("heartrate", []),
            streams.get("cadence", []),
        )

    def _lookup_suburbs(self, activity: dict[str, Any]) -> list[str]:
        """Sample the route polyline and reverse-geocode each point.

        Returns a deduplicated list of suburb names, preserving order so the
        first/last names roughly match the start/end of the ride.

        Each Nominatim call is rate-limited to 1/sec; sampling N points adds
        ~N seconds to processing. Configurable via suburb_sample_count.
        """
        if self._geocoder is None:
            return []
        map_obj = activity.get("map") or {}
        encoded = map_obj.get("summary_polyline") or map_obj.get("polyline")
        if not encoded:
            return []
        points = decode_polyline(encoded)
        if len(points) < 2:
            return []
        samples = sample_evenly(points, self._suburb_sample_count)

        seen: list[str] = []
        for lat, lng in samples:
            try:
                place = self._geocoder.reverse(lat, lng)
            except Exception:  # noqa: BLE001
                logger.exception("Geocoder failed during suburb sweep")
                continue
            if place is None:
                continue
            name = place.suburb or place.city
            if name and name not in seen:
                seen.append(name)
        return seen

    def _lookup_history(
        self,
        activity: dict[str, Any],
        when: Any | None,
    ) -> dict[str, Any]:
        """Gather all history-derived fields. Returns kwargs for EnrichmentBundle."""
        empty: dict[str, Any] = {
            "ytd_distance_m": None,
            "ytd_elevation_m": None,
            "ytd_ride_count": None,
            "streak_days": None,
            "rides_this_week": None,
            "month_median_distance_m": None,
            "same_route_previous_seconds": None,
            "same_route_previous_when": None,
        }
        if self._history is None or when is None:
            return empty

        try:
            self._history.ensure_fresh()
        except Exception:  # noqa: BLE001
            logger.exception("History refresh failed")
            return empty

        out = dict(empty)

        # Extract the athlete's timezone offset from the activity if we have
        # it — Strava provides utc_offset on detailed responses.
        tz_offset = int(activity.get("utc_offset") or 0)

        try:
            ytd = self._history.ytd_totals(when)
            out["ytd_distance_m"] = ytd.distance_m
            out["ytd_elevation_m"] = ytd.elevation_gain_m
            out["ytd_ride_count"] = ytd.count
        except Exception:  # noqa: BLE001
            logger.exception("YTD computation failed")

        try:
            streak = self._history.current_streak(when, tz_offset)
            out["streak_days"] = streak.days
        except Exception:  # noqa: BLE001
            logger.exception("Streak computation failed")

        try:
            out["rides_this_week"] = self._history.rides_this_week(when, tz_offset)
        except Exception:  # noqa: BLE001
            logger.exception("Week count failed")

        try:
            out["month_median_distance_m"] = self._history.month_median_distance(when)
        except Exception:  # noqa: BLE001
            logger.exception("Median computation failed")

        try:
            match = self._history.find_same_route(activity)
            if match is not None:
                out["same_route_previous_seconds"] = match.moving_seconds
                out["same_route_previous_when"] = match.when
        except Exception:  # noqa: BLE001
            logger.exception("Same-route lookup failed")

        return out

    # ------------------------------------------------------------------

    def _build_title(self, activity: dict[str, Any]) -> str:
        """Title used only when REWRITE_TITLE=1. Default leaves titles alone.

        Uses the athlete's local time, NOT UTC. Strava itself gets this wrong
        for non-UTC users (a 7:49 AM AWST ride becomes "Night Ride" because
        Strava classifies by UTC, and 7:49 AM AWST = 23:49 UTC the previous
        day). We use the activity's `utc_offset` field to do the right thing.
        """
        from datetime import timedelta

        sport = activity.get("sport_type") or "Ride"
        start = parse_start_datetime(activity)
        time_of_day = ""
        if start is not None:
            # utc_offset is in seconds, e.g. 28800 for AWST (UTC+8).
            tz_offset = int(activity.get("utc_offset") or 0)
            local_start = start + timedelta(seconds=tz_offset)
            hour = local_start.hour
            if 5 <= hour < 12:
                time_of_day = "Morning "
            elif 12 <= hour < 17:
                time_of_day = "Afternoon "
            elif 17 <= hour < 21:
                time_of_day = "Evening "
            else:
                time_of_day = "Night "
        return f"{time_of_day}{sport}".strip()
