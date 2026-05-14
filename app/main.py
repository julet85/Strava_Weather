"""
FastAPI application exposing the Strava webhook endpoints.

Two routes:

* GET /webhook
    Strava's subscription validation handshake. Strava sends
    `hub.mode=subscribe`, `hub.verify_token=<our secret>`, and `hub.challenge`.
    We echo the challenge back as JSON if the verify token matches.

* POST /webhook
    The event endpoint. Strava expects a 200 response within ~2 seconds, so
    we validate the event, schedule the processing as a background task,
    and return immediately.

* GET /healthz
    Simple liveness probe for Docker / reverse proxies.

Strava webhook payloads are unsigned. We defend against spoofed events by
checking the `subscription_id` and `owner_id` match the configured values.
"""

from __future__ import annotations

import logging
from contextlib import asynccontextmanager
from typing import Any, AsyncIterator

from fastapi import BackgroundTasks, FastAPI, HTTPException, Query, Request
from fastapi.responses import JSONResponse

from .backfill import BackfillRunner
from .bom import BomClient
from .config import Settings
from .geocoder import GeocoderClient
from .history import ActivityHistory
from .processor import ActivityProcessor
from .state import ProcessedStore
from .strava_client import StravaClient
from .weather import WeatherClient

logger = logging.getLogger(__name__)


def create_app(settings: Settings | None = None) -> FastAPI:
    """Application factory.

    Allowing optional injection of settings makes the app easy to test
    without mutating the real process environment.
    """
    settings = settings or Settings.from_env()

    logging.basicConfig(
        level=settings.log_level,
        format="%(asctime)s %(levelname)s %(name)s %(message)s",
    )

    @asynccontextmanager
    async def lifespan(app: FastAPI) -> AsyncIterator[None]:
        """Start the backfill runner on app startup, stop it on shutdown.

        Tests that don't want the background loop can pass a Settings with
        `poll_interval_hours=0`, which short-circuits this entirely.
        """
        runner: BackfillRunner | None = None
        if settings.poll_interval_hours > 0:
            runner = BackfillRunner(
                strava=app.state.strava,
                processor=app.state.processor,
                interval_hours=settings.poll_interval_hours,
                lookback_days=settings.poll_lookback_days,
            )
            app.state.backfill = runner
            await runner.start()
        else:
            app.state.backfill = None
            logger.info("Backfill disabled (POLL_INTERVAL_HOURS=0)")
        try:
            yield
        finally:
            if runner is not None:
                await runner.stop()

    app = FastAPI(
        title="Strava Cycling Webhook",
        version="1.0.0",
        lifespan=lifespan,
    )

    # Long-lived clients are attached to app.state so a test can substitute
    # mocks via dependency_overrides or by replacing the attributes directly.
    app.state.settings = settings
    app.state.strava = StravaClient(
        client_id=settings.strava_client_id,
        client_secret=settings.strava_client_secret,
        refresh_token=settings.strava_refresh_token,
    )
    app.state.weather = WeatherClient()
    app.state.bom = BomClient()
    app.state.geocoder = GeocoderClient()
    app.state.history = ActivityHistory(app.state.strava)
    app.state.store = ProcessedStore(settings.state_file)
    app.state.processor = ActivityProcessor(
        strava=app.state.strava,
        weather=app.state.weather,
        store=app.state.store,
        rewrite_title=settings.rewrite_title,
        bom=app.state.bom,
        geocoder=app.state.geocoder,
        history=app.state.history,
    )

    _register_routes(app)
    return app


def _register_routes(app: FastAPI) -> None:
    settings: Settings = app.state.settings

    @app.get("/healthz")
    def healthz() -> dict[str, str]:
        """Liveness probe. Does not touch external services."""
        return {"status": "ok"}

    @app.get("/webhook")
    def verify_subscription(
        # Strava sends these as query parameters with dotted names.
        hub_mode: str = Query(..., alias="hub.mode"),
        hub_verify_token: str = Query(..., alias="hub.verify_token"),
        hub_challenge: str = Query(..., alias="hub.challenge"),
    ) -> JSONResponse:
        """Respond to Strava's subscription validation request.

        Strava expects a JSON body containing the challenge, with key
        `hub.challenge`. If validation fails we return 403.
        """
        if hub_mode != "subscribe":
            raise HTTPException(status_code=400, detail="Unsupported hub.mode")
        if hub_verify_token != settings.strava_verify_token:
            logger.warning("Webhook verify token mismatch")
            raise HTTPException(status_code=403, detail="Invalid verify token")
        logger.info("Webhook subscription validated")
        return JSONResponse({"hub.challenge": hub_challenge})

    @app.post("/webhook")
    async def receive_event(
        request: Request,
        background: BackgroundTasks,
    ) -> dict[str, str]:
        """Handle an incoming webhook event.

        Strava docs require we return 2xx quickly. All real work happens in
        a background task.
        """
        try:
            event: dict[str, Any] = await request.json()
        except ValueError:
            # Malformed JSON. Strava will retry; better to refuse than to
            # silently accept garbage.
            raise HTTPException(status_code=400, detail="Invalid JSON")

        # Diagnostic: log every event so we can see exactly what Strava
        # is sending. Strava events are tiny JSON objects — safe to log fully.
        logger.info("Webhook event received: %s", event)

        if not _is_event_authentic(event, settings):
            # We log at INFO, not WARNING, because random internet scanners
            # poking at /webhook are routine on a public endpoint.
            logger.info(
                "Rejecting event: owner_id=%s (expected %s), subscription_id=%s (expected %s)",
                event.get("owner_id"),
                settings.strava_athlete_id,
                event.get("subscription_id"),
                settings.strava_subscription_id,
            )
            # Still 200 OK — we don't want to encourage probing by giving
            # informative errors.
            return {"status": "ignored"}

        if not _is_relevant(event):
            logger.info(
                "Ignoring event: object_type=%s aspect_type=%s "
                "(only object_type=activity + aspect_type=create are processed)",
                event.get("object_type"),
                event.get("aspect_type"),
            )
            return {"status": "ignored"}

        activity_id = int(event["object_id"])
        logger.info("Webhook accepted activity %s for processing", activity_id)
        background.add_task(_safe_process, app.state.processor, activity_id)
        return {"status": "accepted"}


def _is_event_authentic(event: dict[str, Any], settings: Settings) -> bool:
    """Verify the event is for our configured athlete and subscription."""
    owner_id = event.get("owner_id")
    if owner_id != settings.strava_athlete_id:
        return False
    if settings.strava_subscription_id is not None:
        if event.get("subscription_id") != settings.strava_subscription_id:
            return False
    return True


def _is_relevant(event: dict[str, Any]) -> bool:
    """Filter to events we care about: activity creations.

    We deliberately ignore:
      - object_type != "activity" (athlete deauthorizations etc.)
      - aspect_type != "create" (updates and deletes)
    The enrichment only makes sense on the initial upload, and re-enriching
    on every later edit would clobber the user's own edits.
    """
    return (
        event.get("object_type") == "activity"
        and event.get("aspect_type") == "create"
    )


def _safe_process(processor: ActivityProcessor, activity_id: int) -> None:
    """Run processor.process and swallow any errors.

    Background tasks have no caller to surface exceptions to; an unhandled
    error would just vanish into the event loop. We log it instead.
    """
    try:
        processor.process(activity_id)
    except Exception:  # noqa: BLE001 — top-level handler is intentional
        logger.exception("Unhandled error processing activity %s", activity_id)
