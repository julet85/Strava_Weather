"""Tests for the FastAPI app in app.main."""

from __future__ import annotations

import tempfile
from pathlib import Path

import pytest
from fastapi.testclient import TestClient

from app.config import Settings
from app.main import create_app


@pytest.fixture()
def settings(tmp_path: Path) -> Settings:
    return Settings(
        strava_client_id="cid",
        strava_client_secret="secret",
        strava_refresh_token="rt",
        strava_athlete_id=12345,
        strava_verify_token="my-verify",
        strava_subscription_id=999,
        rewrite_title=False,
        host="127.0.0.1",
        port=8000,
        state_file=str(tmp_path / "processed.json"),
        log_level="WARNING",
        # Disable polling in webhook tests to keep them deterministic.
        poll_interval_hours=0,
        poll_lookback_days=7,
    )


@pytest.fixture()
def client(settings: Settings) -> TestClient:
    app = create_app(settings)
    return TestClient(app)


def test_healthz(client: TestClient) -> None:
    r = client.get("/healthz")
    assert r.status_code == 200
    assert r.json() == {"status": "ok"}


def test_verify_subscription_returns_challenge(client: TestClient) -> None:
    r = client.get(
        "/webhook",
        params={
            "hub.mode": "subscribe",
            "hub.verify_token": "my-verify",
            "hub.challenge": "abc123",
        },
    )
    assert r.status_code == 200
    assert r.json() == {"hub.challenge": "abc123"}


def test_verify_subscription_rejects_bad_token(client: TestClient) -> None:
    r = client.get(
        "/webhook",
        params={
            "hub.mode": "subscribe",
            "hub.verify_token": "wrong",
            "hub.challenge": "abc",
        },
    )
    assert r.status_code == 403


def test_verify_subscription_rejects_bad_mode(client: TestClient) -> None:
    r = client.get(
        "/webhook",
        params={
            "hub.mode": "unsubscribe",
            "hub.verify_token": "my-verify",
            "hub.challenge": "abc",
        },
    )
    assert r.status_code == 400


def test_event_accepted_and_schedules_task(client: TestClient) -> None:
    seen: list[int] = []
    client.app.state.processor.process = lambda aid: seen.append(aid)  # type: ignore[method-assign]

    payload = {
        "aspect_type": "create",
        "event_time": 1700000000,
        "object_id": 555,
        "object_type": "activity",
        "owner_id": 12345,
        "subscription_id": 999,
    }
    r = client.post("/webhook", json=payload)
    assert r.status_code == 200
    assert r.json() == {"status": "accepted"}
    # Background task should have run by the time the response is returned in
    # TestClient (it awaits all tasks).
    assert seen == [555]


def test_event_rejected_for_wrong_owner(client: TestClient) -> None:
    seen: list[int] = []
    client.app.state.processor.process = lambda aid: seen.append(aid)  # type: ignore[method-assign]

    payload = {
        "aspect_type": "create",
        "object_id": 555,
        "object_type": "activity",
        "owner_id": 99999,  # not us
        "subscription_id": 999,
    }
    r = client.post("/webhook", json=payload)
    assert r.status_code == 200
    assert r.json() == {"status": "ignored"}
    assert seen == []


def test_event_rejected_for_wrong_subscription(client: TestClient) -> None:
    seen: list[int] = []
    client.app.state.processor.process = lambda aid: seen.append(aid)  # type: ignore[method-assign]

    payload = {
        "aspect_type": "create",
        "object_id": 555,
        "object_type": "activity",
        "owner_id": 12345,
        "subscription_id": 111,  # wrong
    }
    r = client.post("/webhook", json=payload)
    assert r.status_code == 200
    assert r.json() == {"status": "ignored"}
    assert seen == []


def test_event_ignored_for_updates(client: TestClient) -> None:
    seen: list[int] = []
    client.app.state.processor.process = lambda aid: seen.append(aid)  # type: ignore[method-assign]

    payload = {
        "aspect_type": "update",  # not create
        "object_id": 555,
        "object_type": "activity",
        "owner_id": 12345,
        "subscription_id": 999,
    }
    r = client.post("/webhook", json=payload)
    assert r.status_code == 200
    assert r.json() == {"status": "ignored"}
    assert seen == []


def test_event_ignored_for_non_activity(client: TestClient) -> None:
    seen: list[int] = []
    client.app.state.processor.process = lambda aid: seen.append(aid)  # type: ignore[method-assign]

    payload = {
        "aspect_type": "create",
        "object_id": 555,
        "object_type": "athlete",  # not activity
        "owner_id": 12345,
        "subscription_id": 999,
    }
    r = client.post("/webhook", json=payload)
    assert r.status_code == 200
    assert seen == []


def test_event_with_invalid_json(client: TestClient) -> None:
    r = client.post(
        "/webhook",
        content="this is not json",
        headers={"Content-Type": "application/json"},
    )
    assert r.status_code == 400
