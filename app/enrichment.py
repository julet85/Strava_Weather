"""
Activity enrichment — pure functions that produce the description text.

Takes pre-fetched data (activity, weather, streams, place names, comparisons)
and emits a nicely-grouped description with icons.

Design goals:
  - Each section renders only if it has data
  - Tasteful emoji usage — one or two per section, not on every line
  - Clear visual separation with section headers and blank lines
  - Wrapped in stable markers so re-runs replace rather than stack

All HTTP lives in the client modules; this module is pure.
"""

from __future__ import annotations

from dataclasses import dataclass, field
from datetime import datetime, timedelta, timezone
from typing import Any

from .astronomy import MoonPhase, SunTimes
from .geocoder import Place
from .weather import WeatherSnapshot, describe_weather_code

# Stable markers. The opening marker doubles as the section header users see;
# the closing rule is unicode box-drawing for a clean look.
ENRICHMENT_START = "🚴 Ride summary"
ENRICHMENT_RULE = "━━━━━━━━━━━━━━━━━━━━"
ENRICHMENT_END = ENRICHMENT_RULE  # alias for clarity in tests

# Legacy markers used by v1 and v2 of the enrichment block. We still need to
# recognize these so re-enrichment correctly removes them and replaces with
# the current format.
_LEGACY_START_MARKERS = ("— Ride summary —", "-- Ride summary --")
_LEGACY_END_MARKERS = ("— end summary —", "-- end summary --")


# ---------------------------------------------------------------------------
# Input bundle — all the optional pieces processor.py collects for us
# ---------------------------------------------------------------------------


@dataclass(frozen=True)
class EnrichmentBundle:
    """All the optional, pre-fetched extras the processor passes to us."""

    activity: dict[str, Any]
    existing_description: str | None
    weather: WeatherSnapshot | None = None
    weather_source: str | None = None  # e.g. "Perth Metro" or "Open-Meteo (modelled)"
    start_place: Place | None = None
    end_place: Place | None = None
    sun_times: SunTimes | None = None
    moon: MoonPhase | None = None
    altitude_stream: list[float] = field(default_factory=list)
    hr_stream: list[float] = field(default_factory=list)
    cadence_stream: list[float] = field(default_factory=list)

    # Build-2 history fields. All optional — None means "data unavailable",
    # which is rendered by simply omitting the relevant lines.
    suburbs_crossed: list[str] = field(default_factory=list)
    ytd_distance_m: float | None = None
    ytd_elevation_m: float | None = None
    ytd_ride_count: int | None = None
    streak_days: int | None = None
    rides_this_week: int | None = None
    month_median_distance_m: float | None = None
    same_route_previous_seconds: int | None = None
    same_route_previous_when: datetime | None = None


# ---------------------------------------------------------------------------
# Formatting primitives
# ---------------------------------------------------------------------------


def _format_duration(seconds: float | int) -> str:
    total = int(seconds)
    hours, remainder = divmod(total, 3600)
    minutes, secs = divmod(remainder, 60)
    if hours:
        return f"{hours}h {minutes:02d}m"
    return f"{minutes}m {secs:02d}s"


def _format_km(meters: float | int) -> str:
    return f"{meters / 1000:.1f} km"


def _format_speed_kmh(meters_per_second: float | int) -> str:
    return f"{meters_per_second * 3.6:.1f} km/h"


def _format_elevation_m(meters: float | int) -> str:
    return f"{int(round(meters))} m"


def _compass_direction(deg: float) -> str:
    labels = [
        "N", "NNE", "NE", "ENE",
        "E", "ESE", "SE", "SSE",
        "S", "SSW", "SW", "WSW",
        "W", "WNW", "NW", "NNW",
    ]
    return labels[int((deg % 360) / 22.5 + 0.5) % 16]


# ---------------------------------------------------------------------------
# Public predicates / helpers (unchanged behavior from previous version)
# ---------------------------------------------------------------------------


def is_cycling_activity(activity: dict[str, Any]) -> bool:
    sport = activity.get("sport_type") or activity.get("type") or ""
    return "Ride" in sport or sport in {"Velomobile", "Handcycle"}


def already_enriched(description: str | None) -> bool:
    """True if the description is up-to-date and shouldn't be re-processed.

    A description with the current v3 marker but ALSO a leftover legacy block
    is NOT considered "already enriched" — we want re-processing to remove
    the legacy remnant. The strip-and-rebuild path is idempotent for v3 blocks,
    so it's safe to re-process freshly-v3 activities too if needed.
    """
    if not description:
        return False
    has_current = ENRICHMENT_START in description
    has_legacy = any(m in description for m in _LEGACY_START_MARKERS)
    # Legacy block present → re-process so we can strip it.
    if has_legacy:
        return False
    return has_current


def parse_start_datetime(activity: dict[str, Any]) -> datetime | None:
    raw = activity.get("start_date")
    if not raw:
        return None
    try:
        return datetime.fromisoformat(raw.replace("Z", "+00:00"))
    except ValueError:
        return None


def extract_start_latlng(activity: dict[str, Any]) -> tuple[float, float] | None:
    return _extract_latlng(activity.get("start_latlng"))


def extract_end_latlng(activity: dict[str, Any]) -> tuple[float, float] | None:
    return _extract_latlng(activity.get("end_latlng"))


def _extract_latlng(coords: Any) -> tuple[float, float] | None:
    if not coords or len(coords) != 2:
        return None
    try:
        lat, lng = float(coords[0]), float(coords[1])
    except (TypeError, ValueError):
        return None
    if lat == 0.0 and lng == 0.0:
        return None
    return lat, lng


# ---------------------------------------------------------------------------
# Section helpers
# ---------------------------------------------------------------------------


def _route_shape(
    start: tuple[float, float] | None,
    end: tuple[float, float] | None,
) -> str | None:
    """Classify the ride as Loop / Out-and-back / Point-to-point."""
    if start is None or end is None:
        return None
    from math import asin, cos, radians, sin, sqrt
    r = 6371000.0
    p1, p2 = radians(start[0]), radians(end[0])
    dp = radians(end[0] - start[0])
    dl = radians(end[1] - start[1])
    a = sin(dp / 2) ** 2 + cos(p1) * cos(p2) * sin(dl / 2) ** 2
    distance = 2 * r * asin(sqrt(a))
    if distance < 300:
        return "Loop"
    if distance < 2000:
        return "Out-and-back"
    return "Point-to-point"


def _terrain_label(activity: dict[str, Any]) -> str | None:
    """Characterize the ride by climb-per-km ratio."""
    distance_km = (activity.get("distance") or 0) / 1000
    elev = activity.get("total_elevation_gain") or 0
    if distance_km < 1:
        return None
    ratio = elev / distance_km
    if ratio < 5:
        return "Flat"
    if ratio < 15:
        return "Rolling"
    if ratio < 30:
        return "Lumpy"
    return "Mountainous"


def _eiffel_comparison(elev_m: float) -> str | None:
    """Cute landmark comparison for big-climb rides (#20)."""
    if elev_m < 100:
        return None
    landmarks = [
        ("the Eiffel Tower", 330),
        ("Sydney Tower", 309),
        ("the Empire State Building", 443),
        ("Mt Kosciuszko (from sea level)", 2228),
        ("half of Mt Everest", 4424),
        ("Mt Everest", 8848),
    ]
    for name, height in landmarks:
        if elev_m < height:
            ratio = elev_m / height
            if ratio < 0.5:
                continue
            if ratio < 1.0:
                return f"{int(ratio * 100)}% of {name}"
            return f"more than {name}"
    return None


def _uv_label(uv: float) -> str:
    if uv < 3:
        return "Low"
    if uv < 6:
        return "Moderate"
    if uv < 8:
        return "High"
    if uv < 11:
        return "Very high"
    return "Extreme"


def _hr_zone_distribution(
    hr_stream: list[float], max_hr: float | int | None
) -> list[int] | None:
    """Compute % time in 5 HR zones using simple %max-HR bands.

    Z1 <60% · Z2 60–70% · Z3 70–80% · Z4 80–90% · Z5 90%+ of max HR.
    """
    if not hr_stream or not max_hr or max_hr <= 0:
        return None
    counts = [0, 0, 0, 0, 0]
    for hr in hr_stream:
        if hr <= 0:
            continue
        ratio = hr / max_hr
        if ratio < 0.6:
            counts[0] += 1
        elif ratio < 0.7:
            counts[1] += 1
        elif ratio < 0.8:
            counts[2] += 1
        elif ratio < 0.9:
            counts[3] += 1
        else:
            counts[4] += 1
    total = sum(counts)
    if total == 0:
        return None
    return [round(c / total * 100) for c in counts]


def _cadence_summary(cadence_stream: list[float]) -> str | None:
    """Average cadence + variability label."""
    moving = [c for c in cadence_stream if c > 0]
    if len(moving) < 30:
        return None
    avg = sum(moving) / len(moving)
    variance = sum((c - avg) ** 2 for c in moving) / len(moving)
    std = variance ** 0.5
    if std < 8:
        var_label = "very steady"
    elif std < 15:
        var_label = "steady"
    elif std < 25:
        var_label = "varied"
    else:
        var_label = "highly varied"
    return f"{avg:.0f} rpm avg · {var_label} spin"


def _is_night_ride(bundle: EnrichmentBundle) -> bool:
    """True if the ride straddled dusk or dawn — moon then worth showing."""
    if bundle.sun_times is None:
        return False
    start = parse_start_datetime(bundle.activity)
    if start is None:
        return False
    moving = bundle.activity.get("moving_time") or 0
    end = start + timedelta(seconds=int(moving))
    sunset = bundle.sun_times.sunset_utc
    sunrise = bundle.sun_times.sunrise_utc
    if sunset and end >= sunset:
        return True
    if sunrise and start <= sunrise:
        return True
    return False


def _sun_context(bundle: EnrichmentBundle) -> str | None:
    """One-line sunrise/sunset context, only when within ~1 hour."""
    if bundle.sun_times is None:
        return None
    start = parse_start_datetime(bundle.activity)
    if start is None:
        return None
    moving = bundle.activity.get("moving_time") or 0
    end = start + timedelta(seconds=int(moving))

    sunset = bundle.sun_times.sunset_utc
    sunrise = bundle.sun_times.sunrise_utc

    if sunset:
        for moment, label in [(start, "Started"), (end, "Finished")]:
            delta = (sunset - moment).total_seconds()
            if 0 < delta <= 3600:
                return f"🌇 {label} {int(delta // 60)} min before sunset"
            if -3600 <= delta < 0:
                return f"🌃 {label} {int(-delta // 60)} min after sunset"

    if sunrise:
        for moment, label in [(start, "Started"), (end, "Finished")]:
            delta = (sunrise - moment).total_seconds()
            if 0 < delta <= 3600:
                return f"🌅 {label} {int(delta // 60)} min before sunrise"
            if -3600 <= delta < 0:
                return f"🌄 {label} {int(-delta // 60)} min after sunrise"

    return None


# ---------------------------------------------------------------------------
# Section builders
# ---------------------------------------------------------------------------


def build_location_section(bundle: EnrichmentBundle) -> list[str]:
    """📍 Place names, distance/time/shape, terrain, climbs."""
    activity = bundle.activity
    lines: list[str] = []

    start_label = bundle.start_place.short_label() if bundle.start_place else None
    end_label = bundle.end_place.short_label() if bundle.end_place else None
    if start_label and end_label and start_label != end_label:
        lines.append(f"📍 {start_label} → {end_label}")
    elif start_label:
        lines.append(f"📍 {start_label}")

    # Distance + duration + route shape, all on one indented line.
    parts: list[str] = []
    shape = _route_shape(
        extract_start_latlng(activity), extract_end_latlng(activity)
    )
    if shape:
        parts.append(shape)
    distance = activity.get("distance")
    if isinstance(distance, (int, float)) and distance > 0:
        parts.append(_format_km(distance))
    moving = activity.get("moving_time")
    if isinstance(moving, (int, float)) and moving > 0:
        parts.append(_format_duration(moving))
    if parts:
        lines.append("   " + " · ".join(parts))

    # Terrain + climbing.
    terrain_parts: list[str] = []
    terrain = _terrain_label(activity)
    if terrain:
        terrain_parts.append(terrain)
    elev = activity.get("total_elevation_gain")
    if isinstance(elev, (int, float)) and elev > 0:
        terrain_parts.append(f"{_format_elevation_m(elev)} climbed")
    if terrain_parts:
        lines.append("   🏞️ " + " · ".join(terrain_parts))

    # Highest/lowest from altitude stream.
    if bundle.altitude_stream:
        hi = max(bundle.altitude_stream)
        lo = min(bundle.altitude_stream)
        if hi - lo >= 20:
            lines.append(
                f"   ⛰️ Highest {_format_elevation_m(hi)} · "
                f"Lowest {_format_elevation_m(lo)}"
            )

    # Cute landmark comparison for serious climbing days.
    if isinstance(elev, (int, float)):
        comparison = _eiffel_comparison(float(elev))
        if comparison:
            lines.append(f"   📐 That's {comparison}")

    # Suburbs crossed (Build 2 #19). Only show when we have ≥2 distinct
    # suburbs — a single name duplicates the start label.
    if bundle.suburbs_crossed and len(bundle.suburbs_crossed) >= 2:
        lines.append(
            f"   🗺️ Through {len(bundle.suburbs_crossed)} suburbs: "
            + ", ".join(bundle.suburbs_crossed)
        )

    return lines


def build_effort_section(bundle: EnrichmentBundle) -> list[str]:
    """⚡ Speed, HR, power, effort score, kJ, PRs, zones, cadence."""
    activity = bundle.activity
    lines: list[str] = []

    # Speed.
    speed_parts: list[str] = []
    avg_speed = activity.get("average_speed")
    if isinstance(avg_speed, (int, float)) and avg_speed > 0:
        speed_parts.append(f"Avg {_format_speed_kmh(avg_speed)}")
    max_speed = activity.get("max_speed")
    if isinstance(max_speed, (int, float)) and max_speed > 0:
        speed_parts.append(f"Max {_format_speed_kmh(max_speed)}")
    if speed_parts:
        lines.append("   " + " · ".join(speed_parts))

    # HR.
    if activity.get("has_heartrate"):
        avg_hr = activity.get("average_heartrate")
        max_hr = activity.get("max_heartrate")
        if avg_hr and max_hr:
            lines.append(f"   ❤️ {int(avg_hr)} avg / {int(max_hr)} max bpm")

    # Power (only real meter data).
    if activity.get("device_watts") and activity.get("average_watts"):
        avg_w = activity["average_watts"]
        weighted = activity.get("weighted_average_watts")
        if weighted:
            lines.append(
                f"   🔌 {int(round(avg_w))} W avg · "
                f"{int(round(weighted))} W normalized"
            )
        else:
            lines.append(f"   🔌 {int(round(avg_w))} W avg")

    # kJ + relative effort + achievements.
    extras: list[str] = []
    kj = activity.get("kilojoules")
    if isinstance(kj, (int, float)) and kj > 0:
        extras.append(f"🔥 {int(round(kj))} kJ")
    suffer = activity.get("suffer_score")
    if isinstance(suffer, (int, float)) and suffer > 0:
        extras.append(f"Effort {int(suffer)}")
    pr_count = activity.get("pr_count") or 0
    achievement_count = activity.get("achievement_count") or 0
    if pr_count:
        extras.append(f"🏆 {pr_count} PR{'s' if pr_count != 1 else ''}")
    elif achievement_count:
        extras.append(f"🏅 {achievement_count} achievements")
    if extras:
        lines.append("   " + " · ".join(extras))

    # HR zones.
    if bundle.hr_stream:
        zones = _hr_zone_distribution(bundle.hr_stream, activity.get("max_heartrate"))
        if zones:
            zone_str = " · ".join(f"Z{i+1} {z}%" for i, z in enumerate(zones))
            lines.append(f"   📊 {zone_str}")

    # Cadence.
    if bundle.cadence_stream:
        cad = _cadence_summary(bundle.cadence_stream)
        if cad:
            lines.append(f"   🌀 {cad}")

    return lines


def build_climbs_section(activity: dict[str, Any]) -> list[str]:
    """🏔️ Categorized climbs and best efforts."""
    lines: list[str] = []
    segments = activity.get("segment_efforts") or []
    climbs = [s for s in segments if (s.get("climb_category") or 0) > 0]
    if climbs:
        counts: dict[int, int] = {}
        for s in climbs:
            cat = s["climb_category"]
            counts[cat] = counts.get(cat, 0) + 1
        cat_names = {1: "Cat 4", 2: "Cat 3", 3: "Cat 2", 4: "Cat 1", 5: "HC"}
        parts = [
            f"{n}× {cat_names.get(cat, f'Cat {cat}')}"
            for cat, n in sorted(counts.items(), reverse=True)
        ]
        n = len(climbs)
        lines.append(
            f"🏔️ {n} categorized climb{'s' if n != 1 else ''}: {' · '.join(parts)}"
        )

    # Best efforts at common cycling distances.
    best = activity.get("best_efforts") or []
    interesting = [
        b for b in best
        if b.get("name") in {"5K", "10K", "20K"}
    ]
    for b in interesting[:2]:
        name = b.get("name")
        elapsed = b.get("elapsed_time")
        if name and elapsed:
            lines.append(f"⏱️ Fastest {name}: {_format_duration(elapsed)}")

    return lines


def build_weather_section(bundle: EnrichmentBundle) -> list[str]:
    """🌤️ Weather, wind, UV, moon, sunrise/sunset context."""
    lines: list[str] = []
    weather = bundle.weather
    if weather:
        header = "🌤️ Weather"
        if bundle.weather_source:
            header += f" · {bundle.weather_source}"
        lines.append(header)

        lines.append(
            f"   {describe_weather_code(weather.weather_code)} · "
            f"{weather.temperature_c:.1f}°C feels "
            f"{weather.apparent_temperature_c:.1f}°C"
        )
        wind_line = (
            f"   💨 {weather.wind_speed_kmh:.1f} km/h "
            f"{_compass_direction(weather.wind_direction_deg)} · "
            f"{weather.humidity_pct:.0f}% RH"
        )
        if weather.precipitation_mm > 0:
            wind_line += f" · 🌧️ {weather.precipitation_mm:.1f} mm"
        lines.append(wind_line)

        # UV and moon together if both worth showing.
        extras: list[str] = []
        if weather.uv_index > 0.5:
            extras.append(
                f"☀️ UV {weather.uv_index:.0f} ({_uv_label(weather.uv_index)})"
            )
        if bundle.moon and _is_night_ride(bundle):
            extras.append(
                f"{bundle.moon.emoji} {bundle.moon.name} "
                f"({int(bundle.moon.illumination * 100)}%)"
            )
        if extras:
            lines.append("   " + " · ".join(extras))

    # Sunrise/sunset context, regardless of whether weather is present.
    context = _sun_context(bundle)
    if context:
        lines.append(f"   {context}" if weather else context)

    return lines


def build_personal_section(activity: dict[str, Any]) -> list[str]:
    """🚲 Bike + odometer + coffee equivalent."""
    lines: list[str] = []

    gear = activity.get("gear") or {}
    gear_name = gear.get("name")
    if gear_name:
        total_m = gear.get("distance")
        if isinstance(total_m, (int, float)) and total_m > 0:
            lines.append(
                f"🚲 {gear_name} · {_format_km(total_m)} total"
            )
        else:
            lines.append(f"🚲 {gear_name}")

    # ~120 kcal per flat white ≈ 502 kJ.
    kj = activity.get("kilojoules")
    if isinstance(kj, (int, float)) and kj > 0:
        coffees = kj / 502
        if coffees >= 1:
            lines.append(f"☕ {coffees:.1f} flat whites burned")

    return lines


def build_context_section(bundle: EnrichmentBundle) -> list[str]:
    """📈 Comparison to norm, streak, week count, same-route, YTD totals.

    Each line renders independently. The whole section disappears if there's
    nothing to say.
    """
    lines: list[str] = []
    activity = bundle.activity

    # Comparison to monthly median (Build 2 #21).
    comparison = _norm_comparison(bundle)
    if comparison:
        lines.append(f"   {comparison}")

    # Same-route comparison (Build 2 #24).
    same_route = _same_route_line(bundle)
    if same_route:
        lines.append(f"   {same_route}")

    # Streak + this-week (Build 2 #22). Combine when both make sense.
    streak_bits: list[str] = []
    if bundle.rides_this_week and bundle.rides_this_week >= 1:
        n = bundle.rides_this_week
        streak_bits.append(f"{n} ride{'s' if n != 1 else ''} this week")
    if bundle.streak_days and bundle.streak_days >= 2:
        # 1-day "streaks" aren't really streaks.
        streak_bits.append(f"{bundle.streak_days}-day streak 🔥")
    if streak_bits:
        lines.append("   📅 " + " · ".join(streak_bits))

    # YTD totals (Build 2 #23). Show only when we have meaningful data.
    if (
        bundle.ytd_distance_m
        and bundle.ytd_distance_m > 0
        and bundle.ytd_ride_count
    ):
        parts = [f"{bundle.ytd_ride_count} rides"]
        parts.append(_format_km(bundle.ytd_distance_m))
        if bundle.ytd_elevation_m and bundle.ytd_elevation_m > 0:
            # Use ‘000 m for big YTD elevation numbers; m for smaller.
            if bundle.ytd_elevation_m >= 10000:
                parts.append(f"{bundle.ytd_elevation_m / 1000:.1f}k m climbed")
            else:
                parts.append(_format_elevation_m(bundle.ytd_elevation_m) + " climbed")
        lines.append("   📊 YTD: " + " · ".join(parts))

    return lines


def _norm_comparison(bundle: EnrichmentBundle) -> str | None:
    """Render the 'X% longer/shorter than your monthly median' line."""
    if bundle.month_median_distance_m is None:
        return None
    cur = bundle.activity.get("distance")
    if not isinstance(cur, (int, float)) or cur <= 0:
        return None
    median = bundle.month_median_distance_m
    if median <= 0:
        return None
    diff_pct = (cur - median) / median * 100
    if abs(diff_pct) < 10:
        # Within 10% is "about average" — not noteworthy enough to mention.
        return None
    if diff_pct > 0:
        return f"📏 {abs(diff_pct):.0f}% longer than your typical ride this month"
    return f"📏 {abs(diff_pct):.0f}% shorter than your typical ride this month"


def _same_route_line(bundle: EnrichmentBundle) -> str | None:
    """Render the 'X faster/slower than last time on this route' line."""
    prev_secs = bundle.same_route_previous_seconds
    if not prev_secs or prev_secs <= 0:
        return None
    cur_moving = bundle.activity.get("moving_time")
    if not isinstance(cur_moving, (int, float)) or cur_moving <= 0:
        return None
    delta = int(cur_moving - prev_secs)
    abs_delta = abs(delta)
    if abs_delta < 30:
        # Less than 30 seconds difference — not worth mentioning.
        return None
    when = bundle.same_route_previous_when
    when_label = ""
    if when:
        days_ago = (datetime.now(timezone.utc) - when).days
        if days_ago == 0:
            when_label = " (earlier today)"
        elif days_ago == 1:
            when_label = " (yesterday)"
        elif days_ago < 14:
            when_label = f" ({days_ago} days ago)"
        elif days_ago < 60:
            when_label = f" ({days_ago // 7} weeks ago)"
        else:
            when_label = f" ({days_ago // 30} months ago)"
    direction = "faster" if delta < 0 else "slower"
    return f"🔁 {_format_duration(abs_delta)} {direction} than last time on this route{when_label}"


# ---------------------------------------------------------------------------
# Assembly
# ---------------------------------------------------------------------------


def _strip_enrichment(text: str) -> str:
    """Remove any existing enrichment block from a description.

    Handles both the current marker (`🚴 Ride summary` … `━━━━━`) and legacy
    em-dash markers (`— Ride summary —` … `— end summary —`) from earlier
    versions of this service.
    """
    # First, strip any legacy block. The legacy format used a paired start
    # AND end marker, so we look for both.
    for start_marker in _LEGACY_START_MARKERS:
        start = text.find(start_marker)
        if start == -1:
            continue
        for end_marker in _LEGACY_END_MARKERS:
            end = text.find(end_marker, start)
            if end != -1:
                text = (
                    text[:start] + text[end + len(end_marker):]
                ).strip()
                break

    # Then strip a current-format block, if present.
    start = text.find(ENRICHMENT_START)
    if start == -1:
        return text
    end = text.rfind(ENRICHMENT_RULE)
    if end == -1 or end <= start:
        return text
    return (text[:start] + text[end + len(ENRICHMENT_RULE):]).strip()


def build_enriched_description(bundle: EnrichmentBundle) -> str:
    """Assemble the full description with header, sections, footer.

    Sections are built independently; any that yielded no content is dropped
    so we never show empty headers.
    """
    base = _strip_enrichment(bundle.existing_description or "").rstrip()

    sections: list[tuple[str | None, list[str]]] = []

    loc = build_location_section(bundle)
    if loc:
        sections.append((None, loc))  # location is its own header (📍)

    effort = build_effort_section(bundle)
    if effort:
        sections.append(("⚡ Effort", effort))

    climbs = build_climbs_section(bundle.activity)
    if climbs:
        sections.append((None, climbs))

    context = build_context_section(bundle)
    if context:
        sections.append(("📈 Context", context))

    weather = build_weather_section(bundle)
    if weather:
        sections.append((None, weather))

    personal = build_personal_section(bundle.activity)
    if personal:
        sections.append((None, personal))

    if not sections:
        return base

    block_lines: list[str] = [ENRICHMENT_START, ENRICHMENT_RULE, ""]
    for i, (header, section_lines) in enumerate(sections):
        if i > 0:
            block_lines.append("")
        if header:
            block_lines.append(header)
        block_lines.extend(section_lines)
    block_lines.append("")
    block_lines.append(ENRICHMENT_RULE)

    block = "\n".join(block_lines)

    if base:
        return f"{base}\n\n{block}"
    return block
