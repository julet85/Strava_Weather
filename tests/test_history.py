"""Tests for app.history — activity history cache and analytics."""

from __future__ import annotations

from datetime import datetime, timedelta, timezone
from unittest.mock import MagicMock

from app.history import ActivityHistory, StreakInfo


def _ride(
    id: int,
    when_utc: datetime,
    distance_m: float = 20000,
    elev_m: float = 200,
    moving: int = 3000,
    lat: float = -31.95,
    lng: float = 115.85,
) -> dict:
    return {
        "id": id,
        "sport_type": "Ride",
        "start_date": when_utc.isoformat().replace("+00:00", "Z"),
        "distance": distance_m,
        "total_elevation_gain": elev_m,
        "moving_time": moving,
        "start_latlng": [lat, lng],
    }


def _make_history(activities: list[dict]) -> ActivityHistory:
    strava = MagicMock()
    strava.list_recent_activities.return_value = activities
    h = ActivityHistory(strava)
    h.ensure_fresh()
    return h


def test_ytd_totals() -> None:
    ref = datetime(2026, 5, 14, 12, 0, tzinfo=timezone.utc)
    activities = [
        _ride(1, ref - timedelta(days=10), distance_m=30000, elev_m=300, moving=3600),
        _ride(2, ref - timedelta(days=30), distance_m=20000, elev_m=200, moving=2400),
        # A ride from earlier this year (Feb).
        _ride(3, datetime(2026, 2, 14, tzinfo=timezone.utc), distance_m=40000, elev_m=400, moving=4800),
        # One ride from last year — should be excluded.
        _ride(4, datetime(2025, 12, 28, tzinfo=timezone.utc), distance_m=50000),
    ]
    h = _make_history(activities)
    totals = h.ytd_totals(ref)
    assert totals.count == 3
    assert totals.distance_m == 90000
    assert totals.elevation_gain_m == 900


def test_current_streak_three_consecutive_days() -> None:
    ref = datetime(2026, 5, 14, 18, 0, tzinfo=timezone.utc)
    # Three rides on three consecutive days, last one today.
    activities = [
        _ride(1, ref),                              # today
        _ride(2, ref - timedelta(days=1)),          # yesterday
        _ride(3, ref - timedelta(days=2)),          # day before
        _ride(4, ref - timedelta(days=5)),          # gap then earlier ride
    ]
    h = _make_history(activities)
    streak = h.current_streak(ref)
    assert streak.days == 3
    assert streak.ended_today is True


def test_current_streak_zero_when_no_recent_ride() -> None:
    ref = datetime(2026, 5, 14, 18, 0, tzinfo=timezone.utc)
    # Last ride was 5 days ago — no current streak.
    activities = [_ride(1, ref - timedelta(days=5))]
    h = _make_history(activities)
    streak = h.current_streak(ref)
    assert streak.days == 0


def test_current_streak_counts_in_local_timezone() -> None:
    """A 11pm AWST ride on Mon = 15:00 UTC Mon, but local date matters."""
    # Ride at 23:30 AWST on Mon = 15:30 UTC Mon.
    # Reference Tue 06:00 AWST = Mon 22:00 UTC.
    ride_time = datetime(2026, 5, 11, 15, 30, tzinfo=timezone.utc)  # Mon AWST 23:30
    ref = datetime(2026, 5, 11, 22, 0, tzinfo=timezone.utc)         # Mon AWST 06:00 next day
    # Without timezone awareness, both would be on Mon UTC. With AWST offset:
    # ride local = Mon, ref local = Tue — so streak from Mon back is 1, ended yesterday.
    h = _make_history([_ride(1, ride_time)])
    streak = h.current_streak(ref, tz_offset_seconds=8 * 3600)
    assert streak.days == 1
    assert streak.ended_today is False


def test_rides_this_week_counts_distinct_days() -> None:
    # Reference: Thu 14 May 2026 (ISO week Mon 11 to Sun 17 May).
    ref = datetime(2026, 5, 14, 12, 0, tzinfo=timezone.utc)
    activities = [
        _ride(1, datetime(2026, 5, 11, 8, 0, tzinfo=timezone.utc)),   # Mon
        _ride(2, datetime(2026, 5, 12, 8, 0, tzinfo=timezone.utc)),   # Tue
        _ride(3, datetime(2026, 5, 12, 18, 0, tzinfo=timezone.utc)),  # Tue — same day
        _ride(4, datetime(2026, 5, 14, 6, 0, tzinfo=timezone.utc)),   # Thu
        _ride(5, datetime(2026, 5, 10, 8, 0, tzinfo=timezone.utc)),   # Sun — prev week
    ]
    h = _make_history(activities)
    # Mon, Tue, Thu — Tue's two rides count once.
    assert h.rides_this_week(ref) == 3


def test_month_median_distance_returns_none_when_too_few_rides() -> None:
    ref = datetime(2026, 5, 14, 12, 0, tzinfo=timezone.utc)
    # Only 2 rides this month — not enough signal.
    activities = [
        _ride(1, ref - timedelta(days=2), distance_m=10000),
        _ride(2, ref - timedelta(days=5), distance_m=20000),
    ]
    h = _make_history(activities)
    assert h.month_median_distance(ref) is None


def test_month_median_distance_excludes_current_ride() -> None:
    ref = datetime(2026, 5, 14, 12, 0, tzinfo=timezone.utc)
    # Five prior rides this month + something at exactly ref (should be excluded).
    activities = [
        _ride(99, ref, distance_m=99999),  # current
        _ride(1, ref - timedelta(days=1), distance_m=10000),
        _ride(2, ref - timedelta(days=2), distance_m=15000),
        _ride(3, ref - timedelta(days=3), distance_m=20000),
        _ride(4, ref - timedelta(days=4), distance_m=25000),
        _ride(5, ref - timedelta(days=5), distance_m=30000),
    ]
    h = _make_history(activities)
    # Median of [10, 15, 20, 25, 30] = 20.
    assert h.month_median_distance(ref) == 20000


def test_find_same_route_matches_nearby_similar_ride() -> None:
    ref = datetime(2026, 5, 14, 12, 0, tzinfo=timezone.utc)
    current = _ride(99, ref, distance_m=20000, elev_m=200, moving=3000)
    prior_match = _ride(
        50,
        ref - timedelta(days=7),
        distance_m=20300,  # within 5%
        elev_m=210,
        moving=3120,       # 2 min slower
        lat=-31.9501,      # within 500 m
        lng=115.8501,
    )
    prior_different = _ride(
        51,
        ref - timedelta(days=3),
        distance_m=50000,  # very different distance
        elev_m=200,
    )
    h = _make_history([current, prior_match, prior_different])
    match = h.find_same_route(current)
    assert match is not None
    assert match.activity_id == 50
    assert match.moving_seconds == 3120


def test_find_same_route_returns_none_when_no_match() -> None:
    ref = datetime(2026, 5, 14, 12, 0, tzinfo=timezone.utc)
    current = _ride(99, ref, distance_m=20000)
    far_away = _ride(50, ref - timedelta(days=7), distance_m=20000,
                     lat=-33.87, lng=151.21)  # Sydney
    h = _make_history([current, far_away])
    assert h.find_same_route(current) is None
