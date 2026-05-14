"""Tests for backfill polling: list_recent_activities pagination + BackfillRunner."""

from __future__ import annotations

import time
from typing import Any
from unittest.mock import MagicMock

import httpx
import pytest

from app.backfill import BackfillRunner
from app.strava_client import StravaClient, TOKEN_URL


def _make_client(handler) -> StravaClient:
    transport = httpx.MockTransport(handler)
    http = httpx.Client(transport=transport)
    return StravaClient(
        client_id="cid",
        client_secret="secret",
        refresh_token="rt",
        http_client=http,
    )


def _token_response() -> httpx.Response:
    return httpx.Response(
        200,
        json={
            "access_token": "at",
            "refresh_token": "rt",
            "expires_at": time.time() + 3600,
        },
    )


# ---------------------------------------------------------------------------
# list_recent_activities
# ---------------------------------------------------------------------------


def test_list_recent_activities_single_page() -> None:
    captured: dict[str, Any] = {}

    def handler(request: httpx.Request) -> httpx.Response:
        if str(request.url) == TOKEN_URL:
            return _token_response()
        captured["params"] = dict(request.url.params)
        # Fewer than per_page → last page.
        return httpx.Response(200, json=[{"id": 1}, {"id": 2}])

    client = _make_client(handler)
    result = client.list_recent_activities(after_epoch=12345, per_page=30)
    assert [a["id"] for a in result] == [1, 2]
    assert captured["params"]["after"] == "12345"
    assert captured["params"]["page"] == "1"


def test_list_recent_activities_paginates_until_empty() -> None:
    calls = {"n": 0}

    def handler(request: httpx.Request) -> httpx.Response:
        if str(request.url) == TOKEN_URL:
            return _token_response()
        calls["n"] += 1
        page = int(request.url.params["page"])
        # Two full pages of 2, then empty.
        if page == 1:
            return httpx.Response(200, json=[{"id": 1}, {"id": 2}])
        if page == 2:
            return httpx.Response(200, json=[{"id": 3}, {"id": 4}])
        return httpx.Response(200, json=[])

    client = _make_client(handler)
    result = client.list_recent_activities(after_epoch=0, per_page=2)
    assert [a["id"] for a in result] == [1, 2, 3, 4]
    # 3 list calls: pages 1, 2, 3 (empty).
    assert calls["n"] == 3


def test_list_recent_activities_stops_on_partial_page() -> None:
    """A page returning fewer items than per_page is the last page."""
    calls = {"n": 0}

    def handler(request: httpx.Request) -> httpx.Response:
        if str(request.url) == TOKEN_URL:
            return _token_response()
        calls["n"] += 1
        return httpx.Response(200, json=[{"id": 1}])  # only 1 item, per_page=2

    client = _make_client(handler)
    result = client.list_recent_activities(after_epoch=0, per_page=2)
    assert [a["id"] for a in result] == [1]
    # Should not have asked for a second page.
    assert calls["n"] == 1


def test_list_recent_activities_respects_max_pages() -> None:
    """A pathological account that returns full pages forever stops at max_pages."""
    calls = {"n": 0}

    def handler(request: httpx.Request) -> httpx.Response:
        if str(request.url) == TOKEN_URL:
            return _token_response()
        calls["n"] += 1
        return httpx.Response(200, json=[{"id": 1}, {"id": 2}])

    client = _make_client(handler)
    client.list_recent_activities(after_epoch=0, per_page=2, max_pages=3)
    assert calls["n"] == 3


# ---------------------------------------------------------------------------
# BackfillRunner._sweep_once
# ---------------------------------------------------------------------------


def test_sweep_processes_only_rides() -> None:
    strava = MagicMock()
    strava.list_recent_activities.return_value = [
        {"id": 1, "sport_type": "Ride"},
        {"id": 2, "sport_type": "Run"},
        {"id": 3, "sport_type": "GravelRide"},
    ]
    processor = MagicMock()

    runner = BackfillRunner(
        strava=strava,
        processor=processor,
        interval_hours=6,
        lookback_days=7,
    )
    runner._sweep_once()

    # Only IDs 1 and 3 should have been handed to the processor.
    processed_ids = [c.args[0] for c in processor.process.call_args_list]
    assert processed_ids == [1, 3]


def test_sweep_handles_api_failure_quietly() -> None:
    """A failed list call should be logged but not raise."""
    from app.strava_client import StravaAPIError

    strava = MagicMock()
    strava.list_recent_activities.side_effect = StravaAPIError(500, "boom")
    processor = MagicMock()

    runner = BackfillRunner(strava, processor, 6, 7)
    # Should not raise.
    runner._sweep_once()
    processor.process.assert_not_called()


def test_sweep_uses_correct_after_epoch() -> None:
    strava = MagicMock()
    strava.list_recent_activities.return_value = []
    processor = MagicMock()

    runner = BackfillRunner(strava, processor, 6, 7)
    before = time.time()
    runner._sweep_once()
    after = time.time()

    call_kwargs = strava.list_recent_activities.call_args
    after_epoch = call_kwargs.args[0]
    expected_min = before - 7 * 86400
    expected_max = after - 7 * 86400
    assert expected_min - 1 <= after_epoch <= expected_max + 1


def test_sweep_truncates_at_cap() -> None:
    """If Strava returns more activities than the sweep cap, we truncate."""
    from app.backfill import _MAX_ACTIVITIES_PER_SWEEP

    strava = MagicMock()
    # All rides, well over the cap.
    too_many = [
        {"id": i, "sport_type": "Ride"}
        for i in range(_MAX_ACTIVITIES_PER_SWEEP + 50)
    ]
    strava.list_recent_activities.return_value = too_many
    processor = MagicMock()

    runner = BackfillRunner(strava, processor, 6, 7)
    runner._sweep_once()

    assert processor.process.call_count == _MAX_ACTIVITIES_PER_SWEEP


# ---------------------------------------------------------------------------
# BackfillRunner async lifecycle
# ---------------------------------------------------------------------------


def test_runner_start_and_stop() -> None:
    """The runner performs at least one sweep before being stopped."""
    import asyncio

    strava = MagicMock()
    strava.list_recent_activities.return_value = []
    processor = MagicMock()

    async def scenario() -> None:
        # Very long interval — we only want to see the immediate first sweep.
        runner = BackfillRunner(
            strava=strava,
            processor=processor,
            interval_hours=24,
            lookback_days=7,
        )
        await runner.start()
        # Yield enough times for the to_thread-wrapped sweep to complete.
        await asyncio.sleep(0.1)
        await runner.stop()

    asyncio.run(scenario())
    assert strava.list_recent_activities.called
