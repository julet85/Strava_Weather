"""
Astronomical helpers — sunrise, sunset, moon phase.

All computed locally from closed-form formulas. No API needed.

Accuracy: sunrise/sunset to within ~1 minute for latitudes up to ~65°.
Good enough for "started 14 min before sunrise" labels.
"""

from __future__ import annotations

import math
from dataclasses import dataclass
from datetime import datetime, timedelta, timezone


@dataclass(frozen=True)
class SunTimes:
    """Sunrise and sunset for a given date and location, in UTC."""

    sunrise_utc: datetime | None  # None if sun doesn't rise (polar night/day)
    sunset_utc: datetime | None


def _to_julian(d: datetime) -> float:
    """Convert a UTC datetime to a Julian date."""
    # Standard NOAA formula. Treat the date as the 0h UTC of that day.
    y, m, day = d.year, d.month, d.day
    if m <= 2:
        y -= 1
        m += 12
    a = y // 100
    b = 2 - a + a // 4
    jd = (
        math.floor(365.25 * (y + 4716))
        + math.floor(30.6001 * (m + 1))
        + day + b - 1524.5
    )
    # Add the time fraction.
    jd += (d.hour + d.minute / 60 + d.second / 3600) / 24
    return jd


def sun_times(date_utc: datetime, latitude: float, longitude: float) -> SunTimes:
    """Compute sunrise and sunset for the given UTC date and location.

    Implementation follows NOAA's solar calculator algorithm. Returns UTC
    datetimes. If the sun does not rise or set on that day (high-latitude
    polar regions), the corresponding field is None.
    """
    # We work from midnight UTC of the given date.
    day_start = datetime(
        date_utc.year, date_utc.month, date_utc.day, tzinfo=timezone.utc
    )
    jd = _to_julian(day_start) + 0.5  # noon-based Julian day
    n = jd - 2451545.0 + 0.0008
    # Mean solar noon at the given longitude (in days from J2000).
    j_star = n - longitude / 360.0
    # Solar mean anomaly (degrees).
    m_deg = (357.5291 + 0.98560028 * j_star) % 360
    m_rad = math.radians(m_deg)
    # Equation of the center.
    c = (
        1.9148 * math.sin(m_rad)
        + 0.0200 * math.sin(2 * m_rad)
        + 0.0003 * math.sin(3 * m_rad)
    )
    # Ecliptic longitude.
    lam_deg = (m_deg + c + 180.0 + 102.9372) % 360
    lam_rad = math.radians(lam_deg)
    # Solar transit (true solar noon).
    j_transit = (
        2451545.0
        + j_star
        + 0.0053 * math.sin(m_rad)
        - 0.0069 * math.sin(2 * lam_rad)
    )
    # Declination.
    sin_decl = math.sin(lam_rad) * math.sin(math.radians(23.4397))
    decl = math.asin(sin_decl)
    # Hour angle for sunrise/sunset (sun's center at -0.83° to account for
    # refraction + apparent solar radius).
    cos_h = (
        math.sin(math.radians(-0.83))
        - math.sin(math.radians(latitude)) * sin_decl
    ) / (math.cos(math.radians(latitude)) * math.cos(decl))

    if cos_h > 1:
        # Sun never rises (polar night).
        return SunTimes(None, None)
    if cos_h < -1:
        # Sun never sets (polar day).
        return SunTimes(None, None)

    h = math.degrees(math.acos(cos_h))
    j_rise = j_transit - h / 360.0
    j_set = j_transit + h / 360.0

    def _from_julian(j: float) -> datetime:
        # Convert Julian date back to UTC datetime.
        unix = (j - 2440587.5) * 86400.0
        return datetime.fromtimestamp(unix, tz=timezone.utc)

    return SunTimes(_from_julian(j_rise), _from_julian(j_set))


_MOON_PHASE_NAMES = [
    "New moon",
    "Waxing crescent",
    "First quarter",
    "Waxing gibbous",
    "Full moon",
    "Waning gibbous",
    "Last quarter",
    "Waning crescent",
]


@dataclass(frozen=True)
class MoonPhase:
    name: str           # e.g. "Waxing gibbous"
    illumination: float  # 0.0–1.0 (fraction of disk illuminated)
    emoji: str          # 🌑 🌒 🌓 🌔 🌕 🌖 🌗 🌘


def moon_phase(when_utc: datetime) -> MoonPhase:
    """Return moon phase, illumination fraction, and emoji for a UTC time.

    Uses a simple synodic-month approximation referenced to a known new moon
    (2000-01-06 18:14 UTC). Accurate to within a few hours, which is plenty
    for a phase label.
    """
    reference_new_moon = datetime(2000, 1, 6, 18, 14, tzinfo=timezone.utc)
    synodic_days = 29.53058867
    if when_utc.tzinfo is None:
        when_utc = when_utc.replace(tzinfo=timezone.utc)
    days = (when_utc - reference_new_moon).total_seconds() / 86400.0
    age = days % synodic_days  # days since last new moon
    fraction = age / synodic_days  # 0..1 around the cycle

    # Pick the closest of 8 named phases.
    idx = int((fraction * 8 + 0.5)) % 8
    name = _MOON_PHASE_NAMES[idx]
    emoji = ["🌑", "🌒", "🌓", "🌔", "🌕", "🌖", "🌗", "🌘"][idx]

    # Illumination fraction: 0 at new, 1 at full, back to 0 at next new.
    # Smooth cosine model — good enough for description text.
    illumination = (1 - math.cos(2 * math.pi * fraction)) / 2

    return MoonPhase(name=name, illumination=illumination, emoji=emoji)
