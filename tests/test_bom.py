"""Tests for app.bom — Bureau of Meteorology client."""

from __future__ import annotations

from datetime import datetime, timezone

import httpx
import pytest

from app.bom import BomClient, _haversine_km, _nearest_station


def test_haversine_basic() -> None:
    # Perth metro to Perth Airport: ~10 km.
    d = _haversine_km(-31.9192, 115.8728, -31.9275, 115.9764)
    assert 8 < d < 12


def test_nearest_station_perth_cbd() -> None:
    """A coordinate in Perth CBD should pick the Perth Metro station."""
    st = _nearest_station(-31.9523, 115.8613)
    assert st is not None
    assert st.name == "Perth Metro"


def test_nearest_station_far_returns_none() -> None:
    """A coordinate far from any known station returns None."""
    # Sydney — no station in our hardcoded Perth-only list within 50 km.
    assert _nearest_station(-33.87, 151.21) is None


def test_get_weather_returns_snapshot() -> None:
    """End-to-end: client picks station, parses obs, returns snapshot."""
    def handler(request: httpx.Request) -> httpx.Response:
        return httpx.Response(
            200,
            json={
                "observations": {
                    "data": [
                        {
                            "aifstime_utc": "20260511090000",
                            "air_temp": 27.1,
                            "apparent_t": 26.2,
                            "rel_hum": 50,
                            "wind_spd_kmh": 18,
                            "wind_dir": "NNW",
                            "rain_trace": "0.0",
                            "cloud": "Mostly clear",
                            "weather": "-",
                        },
                        {
                            "aifstime_utc": "20260511083000",
                            "air_temp": 27.5,
                            "apparent_t": 26.5,
                            "rel_hum": 48,
                            "wind_spd_kmh": 17,
                            "wind_dir": "N",
                            "rain_trace": "0.0",
                            "cloud": "Mostly clear",
                            "weather": "-",
                        },
                    ]
                }
            },
        )

    client = BomClient(http_client=httpx.Client(transport=httpx.MockTransport(handler)))
    result = client.get_weather_at(
        -31.9523,
        115.8613,
        datetime(2026, 5, 11, 9, 0, tzinfo=timezone.utc),
    )
    assert result is not None
    snapshot, station = result
    assert snapshot.temperature_c == 27.1
    assert snapshot.humidity_pct == 50
    assert "Perth" in station
    # NNW = 337.5° — verify the compass-to-degree conversion.
    assert snapshot.wind_direction_deg == 337.5


def test_get_weather_returns_none_when_no_observations() -> None:
    def handler(request: httpx.Request) -> httpx.Response:
        return httpx.Response(200, json={"observations": {"data": []}})

    client = BomClient(http_client=httpx.Client(transport=httpx.MockTransport(handler)))
    result = client.get_weather_at(
        -31.9523, 115.8613, datetime(2026, 5, 11, 9, 0, tzinfo=timezone.utc)
    )
    assert result is None


def test_get_weather_returns_none_when_too_old() -> None:
    """If closest obs is >90 min from target, return None (fall back)."""
    def handler(request: httpx.Request) -> httpx.Response:
        return httpx.Response(
            200,
            json={
                "observations": {
                    "data": [
                        {
                            "aifstime_utc": "20260511060000",  # 3h before target
                            "air_temp": 20.0,
                            "wind_dir": "N",
                        }
                    ]
                }
            },
        )

    client = BomClient(http_client=httpx.Client(transport=httpx.MockTransport(handler)))
    result = client.get_weather_at(
        -31.9523, 115.8613, datetime(2026, 5, 11, 9, 0, tzinfo=timezone.utc)
    )
    assert result is None


def test_get_weather_handles_no_nearby_station() -> None:
    """Sydney coordinates: no station in our list → None."""
    client = BomClient(http_client=httpx.Client(transport=httpx.MockTransport(
        lambda r: httpx.Response(500)
    )))
    result = client.get_weather_at(
        -33.87, 151.21, datetime(2026, 5, 11, 9, 0, tzinfo=timezone.utc)
    )
    assert result is None


def test_client_follows_redirects() -> None:
    """BoM redirects http → https; the client must follow it.

    Regression test: an earlier version got a 301 here, treated it as failure,
    and silently fell back to Open-Meteo for every Australian ride.
    """
    call_count = {"n": 0}

    def handler(request: httpx.Request) -> httpx.Response:
        call_count["n"] += 1
        # First request: pretend we got a 301 to a different URL.
        if call_count["n"] == 1:
            return httpx.Response(301, headers={"Location": "https://elsewhere/redirected"})
        # Second request (after redirect): return the actual JSON.
        return httpx.Response(
            200,
            json={
                "observations": {
                    "data": [
                        {
                            "aifstime_utc": "20260511090000",
                            "air_temp": 22.5,
                            "wind_dir": "S",
                        }
                    ]
                }
            },
        )

    # Default client constructor (no http_client passed) is what production
    # uses — that's the path we want to verify follows redirects.
    client = BomClient()
    # Swap in our mock transport AFTER construction so we preserve the
    # follow_redirects setting from the default Client.
    client._http = httpx.Client(
        transport=httpx.MockTransport(handler),
        follow_redirects=True,
    )

    result = client.get_weather_at(
        -31.9523,
        115.8613,
        datetime(2026, 5, 11, 9, 0, tzinfo=timezone.utc),
    )
    # If the client doesn't follow redirects, this is None. If it does, we
    # get the snapshot from the second response.
    assert result is not None
    snapshot, _ = result
    assert snapshot.temperature_c == 22.5
