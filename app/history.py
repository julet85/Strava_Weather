"""
Activity-history cache and analysis helpers.

Powers the context-aware enrichment features:
  - Year-to-date totals
  - "More than usual" comparisons against your monthly median
  - Riding streaks
  - "Same as last time on this route" comparisons

The cache holds summary activities (lightweight, ~1 KB each) for the trailing
365 days. It's fetched lazily on first use and refreshed when an enrichment
request needs activities newer than what's cached.

This is in-memory only — a container restart re-fetches. That's fine for a
personal service: the refetch is one paginated list call, takes a second.
"""

from __future__ import annotations

import logging
import threading
import time
from collections import defaultdict
from dataclasses import dataclass
from datetime import date, datetime, timedelta, timezone
from typing import Any

from .enrichment import is_cycling_activity
from .strava_client import StravaAPIError, StravaClient

logger = logging.getLogger(__name__)

# How far back the cache reaches. One year covers YTD plus a generous window
# for same-route matching against rides earlier this year.
CACHE_WINDOW_DAYS = 365

# When the cache is older than this, refresh it before answering questions.
# Strava list calls are cheap; we just want to avoid hammering it.
REFRESH_INTERVAL_SECONDS = 600  # 10 minutes


@dataclass(frozen=True)
class StreakInfo:
    """A consecutive run of ride days ending recently."""

    days: int
    ended_today: bool  # if False, the streak ended yesterday (still counts)


@dataclass(frozen=True)
class Totals:
    """Aggregate ride totals over some period."""

    count: int
    distance_m: float
    elevation_gain_m: float
    moving_seconds: int


@dataclass(frozen=True)
class SameRouteMatch:
    """A prior ride judged to be on the same route as the current one."""

    activity_id: int
    when: datetime          # start time, UTC
    moving_seconds: int     # what we'll compare to


class ActivityHistory:
    """In-memory cache of recent summary activities for a single athlete."""

    def __init__(self, strava: StravaClient) -> None:
        self._strava = strava
        self._activities: list[dict[str, Any]] = []  # newest-first
        self._lock = threading.Lock()
        self._last_refresh: float = 0.0  # epoch seconds

    # ------------------------------------------------------------------
    # Cache management
    # ------------------------------------------------------------------

    def _refresh(self) -> None:
        """Fetch (or re-fetch) the trailing-365-day activity list."""
        after_epoch = int(time.time() - CACHE_WINDOW_DAYS * 86400)
        try:
            # list_recent_activities returns newest-first as Strava does.
            # max_pages is generous: 30 pages × 30 = 900 activities covers any
            # plausible personal account over a year.
            activities = self._strava.list_recent_activities(
                after_epoch=after_epoch,
                per_page=30,
                max_pages=30,
            )
        except StravaAPIError as exc:
            logger.warning("History refresh failed: %s", exc)
            return
        self._activities = activities
        self._last_refresh = time.time()
        logger.info("History cache refreshed: %d activities", len(activities))

    def ensure_fresh(self) -> None:
        """Refresh the cache if it's stale or empty.

        Thread-safe: callers can invoke this from concurrent webhook handlers.
        """
        with self._lock:
            stale = (
                not self._activities
                or (time.time() - self._last_refresh) > REFRESH_INTERVAL_SECONDS
            )
            if stale:
                self._refresh()

    def _rides(self) -> list[dict[str, Any]]:
        """All cached entries that are cycling activities, newest-first."""
        return [a for a in self._activities if is_cycling_activity(a)]

    # ------------------------------------------------------------------
    # Public queries
    # ------------------------------------------------------------------

    def totals_since(self, since_utc: datetime) -> Totals:
        """Aggregate ride totals from `since_utc` to now."""
        rides = [
            a for a in self._rides()
            if _parse_start(a) and _parse_start(a) >= since_utc
        ]
        return Totals(
            count=len(rides),
            distance_m=sum((a.get("distance") or 0) for a in rides),
            elevation_gain_m=sum((a.get("total_elevation_gain") or 0) for a in rides),
            moving_seconds=int(sum((a.get("moving_time") or 0) for a in rides)),
        )

    def ytd_totals(self, reference_utc: datetime) -> Totals:
        """Year-to-date totals counting from Jan 1 of the reference year."""
        year_start = datetime(reference_utc.year, 1, 1, tzinfo=timezone.utc)
        return self.totals_since(year_start)

    def current_streak(self, reference_utc: datetime, tz_offset_seconds: int = 0) -> StreakInfo:
        """Count consecutive ride days ending today (or yesterday).

        `tz_offset_seconds` lets us evaluate "ride day" in the athlete's local
        timezone rather than UTC. Without it, a 9 PM AWST ride looks like a
        UTC ride one day earlier than it actually was.
        """
        offset = timedelta(seconds=tz_offset_seconds)
        today_local = (reference_utc + offset).date()

        # Build the set of local dates that have at least one ride.
        ride_days: set[date] = set()
        for a in self._rides():
            start = _parse_start(a)
            if start is None:
                continue
            ride_days.add((start + offset).date())

        # Walk back from today (or yesterday) until we miss a day.
        if today_local in ride_days:
            cursor = today_local
            ended_today = True
        elif (today_local - timedelta(days=1)) in ride_days:
            cursor = today_local - timedelta(days=1)
            ended_today = False
        else:
            return StreakInfo(days=0, ended_today=False)

        count = 0
        while cursor in ride_days:
            count += 1
            cursor -= timedelta(days=1)
        return StreakInfo(days=count, ended_today=ended_today)

    def rides_this_week(self, reference_utc: datetime, tz_offset_seconds: int = 0) -> int:
        """Number of ride days in the current ISO week containing reference."""
        offset = timedelta(seconds=tz_offset_seconds)
        local_ref = (reference_utc + offset).date()
        week_start = local_ref - timedelta(days=local_ref.weekday())  # Monday
        ride_days: set[date] = set()
        for a in self._rides():
            start = _parse_start(a)
            if start is None:
                continue
            local_date = (start + offset).date()
            if local_date >= week_start and local_date <= local_ref:
                ride_days.add(local_date)
        return len(ride_days)

    def month_median_distance(self, reference_utc: datetime) -> float | None:
        """Median ride distance (in metres) for the current month so far.

        Excludes the activity being processed (caller should pass a reference
        that's strictly before the current ride's start). Returns None if
        there are fewer than 3 prior rides this month — not enough signal
        for a meaningful comparison.
        """
        month_start = datetime(
            reference_utc.year, reference_utc.month, 1, tzinfo=timezone.utc
        )
        distances: list[float] = []
        for a in self._rides():
            start = _parse_start(a)
            if start is None:
                continue
            if start < month_start or start >= reference_utc:
                continue
            d = a.get("distance")
            if isinstance(d, (int, float)) and d > 0:
                distances.append(float(d))
        if len(distances) < 3:
            return None
        distances.sort()
        n = len(distances)
        if n % 2 == 1:
            return distances[n // 2]
        return (distances[n // 2 - 1] + distances[n // 2]) / 2

    def find_same_route(
        self,
        current: dict[str, Any],
        *,
        max_distance_pct: float = 5.0,
        max_elev_pct: float = 15.0,
        start_radius_m: float = 500.0,
    ) -> SameRouteMatch | None:
        """Find the most recent prior ride judged to be on the same route.

        Criteria (heuristic, configurable):
          - Same start point: within `start_radius_m` metres
          - Same distance: within `max_distance_pct`%
          - Same elevation gain: within `max_elev_pct`%

        Returns the most recent matching ride, or None. The current activity
        is excluded by ID, so it can't match itself.
        """
        start = _extract_start_latlng(current)
        if start is None:
            return None
        cur_distance = current.get("distance")
        cur_elev = current.get("total_elevation_gain") or 0.0
        if not isinstance(cur_distance, (int, float)) or cur_distance <= 0:
            return None
        cur_id = current.get("id")

        best: SameRouteMatch | None = None
        for a in self._rides():
            if a.get("id") == cur_id:
                continue
            other_start = _extract_start_latlng(a)
            if other_start is None:
                continue
            if _haversine_m(start, other_start) > start_radius_m:
                continue
            other_distance = a.get("distance")
            if not isinstance(other_distance, (int, float)) or other_distance <= 0:
                continue
            if abs(other_distance - cur_distance) / cur_distance * 100 > max_distance_pct:
                continue
            other_elev = a.get("total_elevation_gain") or 0.0
            if cur_elev > 50:  # only enforce elevation match when there's meaningful climbing
                if abs(other_elev - cur_elev) / max(cur_elev, 1) * 100 > max_elev_pct:
                    continue
            when = _parse_start(a)
            if when is None:
                continue
            moving = int(a.get("moving_time") or 0)
            if moving <= 0:
                continue
            candidate = SameRouteMatch(
                activity_id=int(a["id"]),
                when=when,
                moving_seconds=moving,
            )
            # Cached list is newest-first; the first match IS the most recent.
            best = candidate
            break
        return best


# ---------------------------------------------------------------------------
# Local helpers — duplicated minimally from enrichment to avoid circular import
# ---------------------------------------------------------------------------


def _parse_start(activity: dict[str, Any]) -> datetime | None:
    raw = activity.get("start_date")
    if not raw:
        return None
    try:
        return datetime.fromisoformat(raw.replace("Z", "+00:00"))
    except ValueError:
        return None


def _extract_start_latlng(activity: dict[str, Any]) -> tuple[float, float] | None:
    coords = activity.get("start_latlng")
    if not coords or len(coords) != 2:
        return None
    try:
        lat, lng = float(coords[0]), float(coords[1])
    except (TypeError, ValueError):
        return None
    if lat == 0.0 and lng == 0.0:
        return None
    return lat, lng


def _haversine_m(p1: tuple[float, float], p2: tuple[float, float]) -> float:
    """Great-circle distance in metres."""
    from math import asin, cos, radians, sin, sqrt
    r = 6371000.0
    lat1, lng1 = radians(p1[0]), radians(p1[1])
    lat2, lng2 = radians(p2[0]), radians(p2[1])
    dlat = lat2 - lat1
    dlng = lng2 - lng1
    a = sin(dlat / 2) ** 2 + cos(lat1) * cos(lat2) * sin(dlng / 2) ** 2
    return 2 * r * asin(sqrt(a))
