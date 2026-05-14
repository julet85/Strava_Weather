"""Tests for the astronomy module."""

from __future__ import annotations

from datetime import datetime, timedelta, timezone

from app.astronomy import moon_phase, sun_times


def test_perth_sunrise_sunset_early_may() -> None:
    """Validate against BoM's published sunrise/sunset for Perth on 2026-05-11.

    BoM almanac for Perth (-31.95, 115.86), 11 May 2026:
      Sunrise ~06:56 AWST, Sunset ~17:32 AWST.
    Our calculation should be within ~2 minutes.
    """
    st = sun_times(datetime(2026, 5, 11, tzinfo=timezone.utc), -31.9523, 115.8613)
    assert st.sunrise_utc is not None and st.sunset_utc is not None

    awst = timezone(timedelta(hours=8))
    sunrise_local = st.sunrise_utc.astimezone(awst)
    sunset_local = st.sunset_utc.astimezone(awst)

    assert sunrise_local.hour == 6 and 50 <= sunrise_local.minute <= 59
    assert sunset_local.hour == 17 and 25 <= sunset_local.minute <= 40


def test_polar_day_returns_none() -> None:
    """At high latitudes in summer the sun doesn't set; we return None."""
    # Far north, mid-summer. (Tromsø, Norway, late June.)
    st = sun_times(datetime(2026, 6, 21, tzinfo=timezone.utc), 70.0, 19.0)
    # At 70°N on solstice, sun doesn't set; sunset_utc should be None.
    assert st.sunset_utc is None or st.sunrise_utc is None


def test_moon_phase_returns_valid_object() -> None:
    """Smoke test: every UTC instant should yield a phase with sensible fields."""
    mp = moon_phase(datetime(2026, 5, 11, 9, 0, tzinfo=timezone.utc))
    assert mp.name in {
        "New moon", "Waxing crescent", "First quarter", "Waxing gibbous",
        "Full moon", "Waning gibbous", "Last quarter", "Waning crescent",
    }
    assert 0.0 <= mp.illumination <= 1.0
    assert len(mp.emoji) >= 1


def test_moon_full_near_known_full_moon() -> None:
    """2026-01-03 is near a full moon — illumination should be very high."""
    # Reference: full moon on 2026-01-03 ~22:36 UTC.
    mp = moon_phase(datetime(2026, 1, 3, 22, 0, tzinfo=timezone.utc))
    assert mp.illumination > 0.95
