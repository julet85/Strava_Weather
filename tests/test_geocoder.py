"""Tests for app.geocoder — Nominatim reverse geocoding."""

from __future__ import annotations

import httpx

from app.geocoder import GeocoderClient, Place


def test_place_short_label_prefers_suburb() -> None:
    assert Place(suburb="South Perth", city="Perth", state="WA").short_label() == "South Perth"


def test_place_falls_back_to_city() -> None:
    assert Place(suburb=None, city="Perth", state="WA").short_label() == "Perth"


def test_reverse_returns_place() -> None:
    def handler(request: httpx.Request) -> httpx.Response:
        return httpx.Response(
            200,
            json={
                "address": {
                    "suburb": "South Perth",
                    "city": "Perth",
                    "state": "Western Australia",
                }
            },
        )

    client = GeocoderClient(
        http_client=httpx.Client(transport=httpx.MockTransport(handler))
    )
    place = client.reverse(-31.95, 115.85)
    assert place is not None
    assert place.suburb == "South Perth"
    assert place.short_label() == "South Perth"


def test_reverse_returns_none_on_error() -> None:
    def handler(request: httpx.Request) -> httpx.Response:
        return httpx.Response(500, text="oops")

    client = GeocoderClient(
        http_client=httpx.Client(transport=httpx.MockTransport(handler))
    )
    assert client.reverse(-31.95, 115.85) is None


def test_reverse_handles_minimal_address() -> None:
    """Some places have only state/country — short_label should still work."""
    def handler(request: httpx.Request) -> httpx.Response:
        return httpx.Response(200, json={"address": {"state": "Tasmania"}})

    client = GeocoderClient(
        http_client=httpx.Client(transport=httpx.MockTransport(handler))
    )
    place = client.reverse(-42.88, 147.33)
    assert place is not None
    assert place.short_label() == "Tasmania"
