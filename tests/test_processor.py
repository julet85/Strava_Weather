"""Tests for ActivityProcessor._build_title — particularly the timezone fix."""

from __future__ import annotations

from unittest.mock import MagicMock

from app.processor import ActivityProcessor


def _processor() -> ActivityProcessor:
    """Minimal processor — only the title builder is exercised."""
    return ActivityProcessor(
        strava=MagicMock(),
        weather=MagicMock(),
        store=MagicMock(),
        rewrite_title=True,
    )


def test_title_morning_in_local_time() -> None:
    """7:49 AM AWST = 23:49 UTC prev day. Naive UTC code calls it Night;
    we want Morning."""
    activity = {
        "sport_type": "Ride",
        "start_date": "2026-05-11T23:49:00Z",
        "utc_offset": 28800,  # AWST: UTC+8
    }
    assert _processor()._build_title(activity) == "Morning Ride"


def test_title_evening_in_local_time() -> None:
    """6 PM AWST = 10:00 UTC same day."""
    activity = {
        "sport_type": "Ride",
        "start_date": "2026-05-11T10:00:00Z",
        "utc_offset": 28800,
    }
    assert _processor()._build_title(activity) == "Evening Ride"


def test_title_afternoon_in_local_time() -> None:
    activity = {
        "sport_type": "Ride",
        "start_date": "2026-05-11T06:30:00Z",  # 14:30 AWST
        "utc_offset": 28800,
    }
    assert _processor()._build_title(activity) == "Afternoon Ride"


def test_title_falls_back_to_utc_when_offset_missing() -> None:
    """Without utc_offset we just use UTC — better than crashing."""
    activity = {
        "sport_type": "Ride",
        "start_date": "2026-05-11T08:00:00Z",
    }
    # 08:00 UTC is morning.
    assert _processor()._build_title(activity) == "Morning Ride"


def test_title_uses_sport_type() -> None:
    activity = {
        "sport_type": "MountainBikeRide",
        "start_date": "2026-05-11T22:00:00Z",
        "utc_offset": 28800,
    }
    # 22:00 UTC + 8 = 06:00 AWST.
    assert _processor()._build_title(activity) == "Morning MountainBikeRide"
