"""Tests for app.strava_client using httpx MockTransport."""

from __future__ import annotations

import time

import httpx
import pytest

from app.strava_client import (
    API_BASE,
    StravaAPIError,
    StravaClient,
    TOKEN_URL,
)


def _make_client(handler) -> StravaClient:
    transport = httpx.MockTransport(handler)
    http = httpx.Client(transport=transport)
    return StravaClient(
        client_id="cid",
        client_secret="secret",
        refresh_token="rt-original",
        http_client=http,
    )


def test_get_activity_refreshes_token_then_fetches() -> None:
    calls: list[str] = []

    def handler(request: httpx.Request) -> httpx.Response:
        calls.append(f"{request.method} {request.url.path}")
        if str(request.url) == TOKEN_URL:
            return httpx.Response(
                200,
                json={
                    "access_token": "at-new",
                    "refresh_token": "rt-original",
                    "expires_at": time.time() + 3600,
                },
            )
            return httpx.Response(404)
        if request.url.path == "/api/v3/activities/123":
            assert request.headers["Authorization"] == "Bearer at-new"
            return httpx.Response(200, json={"id": 123, "name": "Test"})
        return httpx.Response(500)

    client = _make_client(handler)
    activity = client.get_activity(123)
    assert activity["id"] == 123
    # Token call then activity call.
    assert calls[0].endswith("/api/v3/oauth/token")
    assert calls[1].endswith("/api/v3/activities/123")


def test_access_token_reused_until_expiry() -> None:
    token_calls = 0

    def handler(request: httpx.Request) -> httpx.Response:
        nonlocal token_calls
        if str(request.url) == TOKEN_URL:
            token_calls += 1
            return httpx.Response(
                200,
                json={
                    "access_token": "at-1",
                    "refresh_token": "rt-original",
                    "expires_at": time.time() + 3600,
                },
            )
        return httpx.Response(200, json={"id": 1})

    client = _make_client(handler)
    client.get_activity(1)
    client.get_activity(1)
    client.get_activity(1)
    assert token_calls == 1


def test_token_refreshes_when_expired() -> None:
    token_calls = 0

    def handler(request: httpx.Request) -> httpx.Response:
        nonlocal token_calls
        if str(request.url) == TOKEN_URL:
            token_calls += 1
            # First refresh returns an already-expired token to force re-refresh.
            expires = time.time() - 100 if token_calls == 1 else time.time() + 3600
            return httpx.Response(
                200,
                json={
                    "access_token": f"at-{token_calls}",
                    "refresh_token": "rt-original",
                    "expires_at": expires,
                },
            )
        return httpx.Response(200, json={"id": 1})

    client = _make_client(handler)
    client.get_activity(1)
    client.get_activity(1)
    assert token_calls == 2


def test_refresh_token_rotation_is_detected(caplog) -> None:
    def handler(request: httpx.Request) -> httpx.Response:
        if str(request.url) == TOKEN_URL:
            return httpx.Response(
                200,
                json={
                    "access_token": "at-1",
                    "refresh_token": "rt-rotated",  # changed!
                    "expires_at": time.time() + 3600,
                },
            )
        return httpx.Response(200, json={"id": 1})

    client = _make_client(handler)
    with caplog.at_level("WARNING"):
        client.get_activity(1)
    assert any("rotated" in rec.message.lower() for rec in caplog.records)
    # The new token should be used on the next refresh.
    assert client._refresh_token == "rt-rotated"


def test_update_activity_sends_only_provided_fields() -> None:
    captured = {}

    def handler(request: httpx.Request) -> httpx.Response:
        if str(request.url) == TOKEN_URL:
            return httpx.Response(
                200,
                json={
                    "access_token": "at",
                    "refresh_token": "rt-original",
                    "expires_at": time.time() + 3600,
                },
            )
        if request.method == "PUT":
            captured["body"] = request.read().decode()
            return httpx.Response(200, json={"id": 99})
        return httpx.Response(500)

    client = _make_client(handler)
    client.update_activity(99, description="hello")
    assert "description=hello" in captured["body"]
    assert "name=" not in captured["body"]


def test_update_activity_skips_http_when_no_fields() -> None:
    """Calling update with neither name nor description should not hit the API."""
    def handler(request: httpx.Request) -> httpx.Response:
        if str(request.url) == TOKEN_URL:
            return httpx.Response(
                200,
                json={
                    "access_token": "at",
                    "refresh_token": "rt-original",
                    "expires_at": time.time() + 3600,
                },
            )
        # Any PUT means we made an unwanted request.
        if request.method == "PUT":
            raise AssertionError("Should not have called PUT")
        return httpx.Response(500)

    client = _make_client(handler)
    result = client.update_activity(99)
    assert result == {}


def test_strava_api_error_on_non_2xx() -> None:
    def handler(request: httpx.Request) -> httpx.Response:
        if str(request.url) == TOKEN_URL:
            return httpx.Response(
                200,
                json={
                    "access_token": "at",
                    "refresh_token": "rt-original",
                    "expires_at": time.time() + 3600,
                },
            )
        return httpx.Response(404, text="not found")

    client = _make_client(handler)
    with pytest.raises(StravaAPIError) as exc:
        client.get_activity(1)
    assert exc.value.status_code == 404
