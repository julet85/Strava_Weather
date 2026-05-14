"""Tests for the rewritten app.enrichment module."""

from __future__ import annotations

from datetime import datetime, timedelta, timezone

from app.astronomy import MoonPhase, SunTimes
from app.enrichment import (
    ENRICHMENT_RULE,
    ENRICHMENT_START,
    EnrichmentBundle,
    _compass_direction,
    _format_duration,
    _route_shape,
    _strip_enrichment,
    _terrain_label,
    already_enriched,
    build_climbs_section,
    build_effort_section,
    build_enriched_description,
    build_location_section,
    build_personal_section,
    build_weather_section,
    extract_end_latlng,
    extract_start_latlng,
    is_cycling_activity,
    parse_start_datetime,
)
from app.geocoder import Place
from app.weather import WeatherSnapshot


# ---------------------------------------------------------------------------
# Tiny primitives
# ---------------------------------------------------------------------------


def test_format_duration_under_one_hour() -> None:
    assert _format_duration(125) == "2m 05s"


def test_format_duration_over_one_hour() -> None:
    assert _format_duration(3725) == "1h 02m"


def test_compass_direction_basic() -> None:
    assert _compass_direction(0) == "N"
    assert _compass_direction(90) == "E"
    assert _compass_direction(180) == "S"
    assert _compass_direction(270) == "W"


def test_is_cycling_activity_detects_rides() -> None:
    for sport in ["Ride", "MountainBikeRide", "GravelRide", "EBikeRide"]:
        assert is_cycling_activity({"sport_type": sport})
    assert not is_cycling_activity({"sport_type": "Run"})


def test_parse_start_datetime_z_suffix() -> None:
    dt = parse_start_datetime({"start_date": "2026-05-11T09:00:00Z"})
    assert dt is not None
    assert dt.hour == 9 and dt.tzinfo is not None


def test_extract_latlng_rejects_zero_zero() -> None:
    assert extract_start_latlng({"start_latlng": [0, 0]}) is None
    assert extract_end_latlng({"end_latlng": None}) is None


# ---------------------------------------------------------------------------
# Helper classifiers
# ---------------------------------------------------------------------------


def test_route_shape_loop() -> None:
    # Same point ≈ loop.
    assert _route_shape((-31.95, 115.85), (-31.9501, 115.8501)) == "Loop"


def test_route_shape_out_and_back() -> None:
    # Points <2 km apart but >300 m → out-and-back.
    assert _route_shape((-31.95, 115.85), (-31.96, 115.86)) == "Out-and-back"


def test_route_shape_point_to_point() -> None:
    # Far apart → point-to-point.
    assert _route_shape((-31.95, 115.85), (-32.10, 115.95)) == "Point-to-point"


def test_terrain_labels() -> None:
    assert _terrain_label({"distance": 30000, "total_elevation_gain": 50}) == "Flat"
    assert _terrain_label({"distance": 30000, "total_elevation_gain": 250}) == "Rolling"
    assert _terrain_label({"distance": 30000, "total_elevation_gain": 700}) == "Lumpy"
    assert _terrain_label({"distance": 30000, "total_elevation_gain": 1200}) == "Mountainous"


# ---------------------------------------------------------------------------
# Idempotency
# ---------------------------------------------------------------------------


def test_already_enriched_detects_header() -> None:
    desc = f"My notes\n\n{ENRICHMENT_START}\n{ENRICHMENT_RULE}\n stuff \n{ENRICHMENT_RULE}"
    assert already_enriched(desc)


def test_already_enriched_false_for_plain() -> None:
    assert not already_enriched("just a ride")
    assert not already_enriched(None)


def test_already_enriched_false_when_legacy_block_present() -> None:
    """Mixed legacy + v3 should be treated as 'needs re-processing'."""
    desc = (
        "Notes\n\n"
        "— Ride summary —\n"
        "Distance: 10 km\n"
        "— end summary —\n\n"
        f"{ENRICHMENT_START}\n{ENRICHMENT_RULE}\n"
        "stuff\n"
        f"{ENRICHMENT_RULE}"
    )
    # Even though the v3 marker is present, the legacy marker means we
    # should re-process so the strip step can remove the legacy block.
    assert not already_enriched(desc)


def test_already_enriched_false_for_legacy_only() -> None:
    """A v1/v2-enriched activity should be re-processed."""
    desc = "Notes\n\n— Ride summary —\nDistance: 10 km\n— end summary —"
    assert not already_enriched(desc)


def test_strip_enrichment_removes_block() -> None:
    desc = (
        "Original notes.\n\n"
        f"{ENRICHMENT_START}\n{ENRICHMENT_RULE}\n"
        "📍 Somewhere\n"
        f"{ENRICHMENT_RULE}"
    )
    out = _strip_enrichment(desc)
    assert "Original notes." in out
    assert ENRICHMENT_START not in out
    # ENRICHMENT_RULE shouldn't remain either.
    assert ENRICHMENT_RULE not in out


def test_strip_enrichment_removes_legacy_em_dash_block() -> None:
    """v1/v2 used em-dash markers; strip those too so re-enrichment is clean."""
    desc = (
        "Felt strong today.\n\n"
        "— Ride summary —\n"
        "Distance: 11.71 km\n"
        "Moving time: 25:13\n"
        "Bike: Polygon\n"
        "— end summary —"
    )
    out = _strip_enrichment(desc)
    assert "Felt strong today." in out
    assert "Ride summary" not in out
    assert "Distance: 11.71 km" not in out
    assert "end summary" not in out


def test_strip_enrichment_removes_both_old_and_new() -> None:
    """Worst case: someone has BOTH a legacy block and a v3 block. Strip both."""
    desc = (
        "User notes.\n\n"
        "— Ride summary —\n"
        "Distance: 10 km\n"
        "— end summary —\n\n"
        f"{ENRICHMENT_START}\n{ENRICHMENT_RULE}\n"
        "stuff\n"
        f"{ENRICHMENT_RULE}"
    )
    out = _strip_enrichment(desc)
    assert "User notes." in out
    assert "Ride summary" not in out
    assert "stuff" not in out
    assert ENRICHMENT_START not in out


# ---------------------------------------------------------------------------
# Section builders
# ---------------------------------------------------------------------------


def _bundle(activity: dict, **kwargs) -> EnrichmentBundle:
    """Convenience: build a bundle with just an activity + optional kwargs."""
    kwargs.setdefault("existing_description", None)
    return EnrichmentBundle(activity=activity, **kwargs)


def test_location_section_with_places() -> None:
    activity = {
        "distance": 11520.0,
        "moving_time": 1367,
        "total_elevation_gain": 29,
        "start_latlng": [-31.95, 115.85],
        "end_latlng": [-31.9501, 115.8501],  # essentially same → Loop
    }
    bundle = _bundle(
        activity,
        start_place=Place(suburb="South Perth", city="Perth", state="WA"),
        end_place=Place(suburb="South Perth", city="Perth", state="WA"),
    )
    lines = build_location_section(bundle)
    text = "\n".join(lines)
    assert "📍 South Perth" in text
    assert "Loop" in text
    assert "11.5 km" in text
    assert "Flat" in text or "Rolling" in text


def test_location_section_with_two_different_places() -> None:
    activity = {
        "distance": 30000,
        "moving_time": 3600,
        "start_latlng": [-31.95, 115.85],
        "end_latlng": [-32.05, 115.75],
    }
    bundle = _bundle(
        activity,
        start_place=Place(suburb="South Perth", city=None, state="WA"),
        end_place=Place(suburb="Fremantle", city=None, state="WA"),
    )
    lines = build_location_section(bundle)
    text = "\n".join(lines)
    assert "South Perth → Fremantle" in text


def test_location_section_with_altitude_stream() -> None:
    activity = {"distance": 20000, "moving_time": 3000, "total_elevation_gain": 200}
    bundle = _bundle(activity, altitude_stream=[10.0, 50.0, 80.0, 30.0, 12.0])
    lines = build_location_section(bundle)
    assert any("Highest" in l and "80 m" in l for l in lines)
    assert any("Lowest" in l and "10 m" in l for l in lines)


def test_location_section_landmark_comparison() -> None:
    activity = {"distance": 50000, "moving_time": 10800, "total_elevation_gain": 350}
    bundle = _bundle(activity)
    lines = build_location_section(bundle)
    # 350 m climbing is above Eiffel/Sydney Tower but below Empire State —
    # so the comparison should reference one of those landmarks.
    text = "\n".join(lines)
    assert any(
        name in text
        for name in ("Eiffel", "Sydney Tower", "Empire State")
    )


def test_effort_section_full() -> None:
    activity = {
        "average_speed": 8.43,
        "max_speed": 11.75,
        "has_heartrate": True,
        "average_heartrate": 168,
        "max_heartrate": 186,
        "device_watts": True,
        "average_watts": 187,
        "weighted_average_watts": 205,
        "kilojoules": 1247,
        "suffer_score": 87,
        "pr_count": 2,
    }
    lines = build_effort_section(_bundle(activity))
    text = "\n".join(lines)
    assert "Avg 30.3 km/h" in text
    assert "❤️ 168 avg / 186 max" in text
    assert "187 W avg" in text
    assert "1247 kJ" in text
    assert "Effort 87" in text
    assert "🏆 2 PRs" in text


def test_effort_section_skips_estimated_power() -> None:
    activity = {"average_watts": 150}  # no device_watts
    lines = build_effort_section(_bundle(activity))
    assert not any("W avg" in l for l in lines)


def test_effort_section_hr_zones() -> None:
    activity = {"max_heartrate": 200, "has_heartrate": True, "average_heartrate": 140, "average_speed": 7}
    # 5 samples, one in each zone.
    hr = [100, 130, 150, 170, 190]
    lines = build_effort_section(_bundle(activity, hr_stream=hr))
    assert any("Z1" in l and "Z2" in l and "Z5" in l for l in lines)


def test_effort_section_cadence() -> None:
    activity = {"average_speed": 7}
    # 60 samples, mostly steady around 85 rpm.
    cadence = [85.0] * 60
    lines = build_effort_section(_bundle(activity, cadence_stream=cadence))
    assert any("rpm" in l and "steady" in l for l in lines)


def test_climbs_section_categorized() -> None:
    activity = {
        "segment_efforts": [
            {"climb_category": 1},  # Cat 4
            {"climb_category": 1},
            {"climb_category": 3},  # Cat 2
            {"climb_category": 0},  # not a climb
        ]
    }
    lines = build_climbs_section(activity)
    text = "\n".join(lines)
    assert "🏔️" in text
    assert "3 categorized climb" in text
    assert "Cat 4" in text and "Cat 2" in text


def test_climbs_section_best_efforts() -> None:
    activity = {
        "best_efforts": [
            {"name": "5K", "elapsed_time": 1112},
            {"name": "10K", "elapsed_time": 2345},
            {"name": "20K", "elapsed_time": 4800},
        ]
    }
    lines = build_climbs_section(activity)
    text = "\n".join(lines)
    # We cap at 2 best efforts.
    assert "Fastest 5K" in text
    assert "Fastest 10K" in text
    assert "Fastest 20K" not in text


def test_weather_section_full() -> None:
    snap = WeatherSnapshot(
        temperature_c=22.5,
        apparent_temperature_c=21.6,
        wind_speed_kmh=4.8,
        wind_direction_deg=200,
        precipitation_mm=0.0,
        humidity_pct=43.0,
        weather_code=2,
        uv_index=4.0,
    )
    bundle = _bundle({"start_date": "2026-05-11T09:00:00Z"}, weather=snap, weather_source="BoM Perth Metro")
    lines = build_weather_section(bundle)
    text = "\n".join(lines)
    assert "BoM Perth Metro" in text
    assert "22.5°C feels 21.6°C" in text
    assert "4.8 km/h SSW" in text
    assert "UV 4 (Moderate)" in text


def test_weather_section_with_precip() -> None:
    snap = WeatherSnapshot(
        temperature_c=10.0,
        apparent_temperature_c=8.0,
        wind_speed_kmh=20.0,
        wind_direction_deg=90,
        precipitation_mm=2.4,
        humidity_pct=85.0,
        weather_code=63,
        uv_index=0.5,  # below threshold for display
    )
    lines = build_weather_section(_bundle({}, weather=snap))
    text = "\n".join(lines)
    assert "2.4 mm" in text
    # UV under 0.5 not shown.
    assert "UV" not in text


def test_weather_section_sunset_proximity() -> None:
    # Activity ends ~30 min before sunset; should produce a sunset context line.
    start = datetime(2026, 5, 11, 9, 0, tzinfo=timezone.utc)
    sunset = start + timedelta(hours=1)
    bundle = _bundle(
        {
            "start_date": start.isoformat().replace("+00:00", "Z"),
            "moving_time": 1800,  # 30 min — ends 30 min before sunset
        },
        sun_times=SunTimes(sunrise_utc=start - timedelta(hours=4), sunset_utc=sunset),
    )
    lines = build_weather_section(bundle)
    text = "\n".join(lines)
    assert "before sunset" in text


def test_personal_section_with_gear_and_kj() -> None:
    activity = {
        "gear": {"name": "Polygon", "distance": 847000},
        "kilojoules": 1004,
    }
    lines = build_personal_section(activity)
    text = "\n".join(lines)
    assert "🚲 Polygon" in text
    assert "847.0 km total" in text
    assert "flat whites burned" in text


# ---------------------------------------------------------------------------
# Full assembly
# ---------------------------------------------------------------------------


def test_full_assembly_has_header_and_footer() -> None:
    bundle = _bundle({
        "distance": 11520,
        "moving_time": 1367,
        "total_elevation_gain": 29,
        "average_speed": 8.43,
    })
    desc = build_enriched_description(bundle)
    assert desc.startswith(ENRICHMENT_START)
    assert desc.rstrip().endswith(ENRICHMENT_RULE)


def test_full_assembly_replaces_old_block() -> None:
    activity = {"distance": 20000, "moving_time": 3600, "average_speed": 5.55}
    existing = (
        "User notes.\n\n"
        f"{ENRICHMENT_START}\n{ENRICHMENT_RULE}\n"
        "old content\n"
        f"{ENRICHMENT_RULE}"
    )
    bundle = _bundle(activity, existing_description=existing)
    # Trick: override the immutable attribute by rebuilding.
    bundle = EnrichmentBundle(
        activity=activity, existing_description=existing
    )
    desc = build_enriched_description(bundle)
    assert "User notes." in desc
    # The string "old content" must not survive.
    assert "old content" not in desc
    # Exactly one start marker (no duplication).
    assert desc.count(ENRICHMENT_START) == 1


def test_full_assembly_returns_base_when_nothing_to_add() -> None:
    bundle = _bundle({})  # no useful data
    bundle = EnrichmentBundle(activity={}, existing_description="My notes")
    desc = build_enriched_description(bundle)
    assert desc == "My notes"


def test_full_assembly_no_existing_description() -> None:
    activity = {"distance": 5000, "moving_time": 600, "average_speed": 8.33}
    desc = build_enriched_description(_bundle(activity))
    assert desc.startswith(ENRICHMENT_START)
    assert "5.0 km" in desc


# ---------------------------------------------------------------------------
# Build-2 context section tests
# ---------------------------------------------------------------------------


def test_context_section_norm_comparison_longer() -> None:
    from app.enrichment import build_context_section
    bundle = _bundle(
        {"distance": 25000, "moving_time": 3600},
        month_median_distance_m=20000,
    )
    lines = build_context_section(bundle)
    text = "\n".join(lines)
    # 25k vs 20k = +25% longer.
    assert "25%" in text and "longer" in text


def test_context_section_norm_comparison_shorter() -> None:
    from app.enrichment import build_context_section
    bundle = _bundle(
        {"distance": 10000, "moving_time": 1800},
        month_median_distance_m=20000,
    )
    lines = build_context_section(bundle)
    text = "\n".join(lines)
    assert "50%" in text and "shorter" in text


def test_context_section_norm_comparison_hidden_when_near_average() -> None:
    """Within ±10% is not worth mentioning."""
    from app.enrichment import build_context_section
    bundle = _bundle(
        {"distance": 21000, "moving_time": 3600},  # 5% over median
        month_median_distance_m=20000,
    )
    lines = build_context_section(bundle)
    assert not any("longer" in l or "shorter" in l for l in lines)


def test_context_section_streak_combined_with_week_count() -> None:
    from app.enrichment import build_context_section
    bundle = _bundle(
        {"distance": 10000, "moving_time": 1800},
        rides_this_week=5,
        streak_days=12,
    )
    lines = build_context_section(bundle)
    text = "\n".join(lines)
    assert "5 rides this week" in text
    assert "12-day streak" in text


def test_context_section_one_day_streak_hidden() -> None:
    """A 1-day 'streak' is just a ride; don't call it a streak."""
    from app.enrichment import build_context_section
    bundle = _bundle(
        {"distance": 10000, "moving_time": 1800},
        streak_days=1,
        rides_this_week=1,
    )
    lines = build_context_section(bundle)
    text = "\n".join(lines)
    assert "streak" not in text
    assert "1 ride this week" in text


def test_context_section_ytd_totals() -> None:
    from app.enrichment import build_context_section
    bundle = _bundle(
        {"distance": 20000, "moving_time": 3600},
        ytd_distance_m=2_847_000,
        ytd_elevation_m=31_420,
        ytd_ride_count=84,
    )
    lines = build_context_section(bundle)
    text = "\n".join(lines)
    assert "YTD" in text
    assert "84 rides" in text
    assert "2847.0 km" in text
    assert "31.4k m climbed" in text  # uses 'k m' threshold for big numbers


def test_context_section_same_route_faster() -> None:
    from app.enrichment import build_context_section
    bundle = _bundle(
        {"distance": 20000, "moving_time": 2880},  # 48 min
        same_route_previous_seconds=3000,         # 50 min
        same_route_previous_when=datetime.now(timezone.utc) - timedelta(days=7),
    )
    lines = build_context_section(bundle)
    text = "\n".join(lines)
    assert "2m 00s faster" in text
    assert "1 weeks" in text or "7 days" in text


def test_context_section_same_route_tiny_diff_hidden() -> None:
    """A <30s difference isn't a meaningful 'faster than last time'."""
    from app.enrichment import build_context_section
    bundle = _bundle(
        {"distance": 20000, "moving_time": 2980},
        same_route_previous_seconds=3000,  # 20s diff
        same_route_previous_when=datetime.now(timezone.utc),
    )
    lines = build_context_section(bundle)
    assert not any("faster" in l or "slower" in l for l in lines)


def test_location_section_includes_suburbs() -> None:
    activity = {
        "distance": 30000,
        "moving_time": 3600,
        "total_elevation_gain": 50,
    }
    bundle = _bundle(activity, suburbs_crossed=["South Perth", "Como", "Manning", "Salter Point"])
    lines = build_location_section(bundle)
    text = "\n".join(lines)
    assert "4 suburbs" in text
    assert "South Perth" in text


def test_location_section_suburbs_hidden_for_single() -> None:
    """A single suburb is the same as the start label — don't duplicate."""
    activity = {"distance": 5000, "moving_time": 600}
    bundle = _bundle(activity, suburbs_crossed=["South Perth"])
    lines = build_location_section(bundle)
    text = "\n".join(lines)
    assert "suburbs" not in text
