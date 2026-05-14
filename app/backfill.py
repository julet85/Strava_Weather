"""
Periodic backfill runner.

Complements the webhook: every `interval_hours`, lists the athlete's
activities from the last `lookback_days` and runs each through the same
`ActivityProcessor` used by the webhook handler.

The processor already short-circuits on:
  - non-cycling activities
  - activities already in the processed-state file
  - activities whose description already contains an enrichment block

So the backfill is purely additive — it can't double-enrich or clobber.

Design notes:
- We do an immediate sweep on startup, then sleep for the interval. This
  catches any rides uploaded while the container was down.
- A single failure (network blip, Strava 5xx) is logged and the loop
  continues; we never let backfill kill the service.
- Shutdown is clean: cancelling the task wakes the sleep immediately.
"""

from __future__ import annotations

import asyncio
import logging
import time

from .enrichment import is_cycling_activity
from .processor import ActivityProcessor
from .strava_client import StravaAPIError, StravaClient

logger = logging.getLogger(__name__)


# Hard cap on activities processed per sweep. With a 7-day window and
# normal riding cadence this is wildly more than enough; the cap exists to
# protect against pathological account states (e.g. bulk re-imports).
_MAX_ACTIVITIES_PER_SWEEP = 200


class BackfillRunner:
    """Async loop that periodically sweeps recent activities."""

    def __init__(
        self,
        strava: StravaClient,
        processor: ActivityProcessor,
        interval_hours: float,
        lookback_days: int,
    ) -> None:
        self._strava = strava
        self._processor = processor
        self._interval_seconds = interval_hours * 3600
        self._lookback_seconds = lookback_days * 86400
        self._task: asyncio.Task[None] | None = None

    async def start(self) -> None:
        """Schedule the background loop. Returns immediately."""
        if self._task is not None:
            return
        self._task = asyncio.create_task(
            self._run_loop(), name="backfill-runner"
        )
        logger.info(
            "Backfill runner started (every %.1fh, looking back %d days)",
            self._interval_seconds / 3600,
            int(self._lookback_seconds / 86400),
        )

    async def stop(self) -> None:
        """Cancel the background loop and wait for it to exit."""
        if self._task is None:
            return
        self._task.cancel()
        try:
            await self._task
        except asyncio.CancelledError:
            pass
        self._task = None
        logger.info("Backfill runner stopped")

    async def _run_loop(self) -> None:
        """Sweep immediately, then sleep-and-repeat forever."""
        while True:
            try:
                await asyncio.to_thread(self._sweep_once)
            except Exception:  # noqa: BLE001 — keep loop alive on any error
                logger.exception("Backfill sweep failed; will retry next cycle")
            try:
                await asyncio.sleep(self._interval_seconds)
            except asyncio.CancelledError:
                raise

    def _sweep_once(self) -> None:
        """One pass: list recent activities and process them."""
        after_epoch = int(time.time() - self._lookback_seconds)
        logger.info(
            "Backfill sweep: listing activities since epoch %d", after_epoch
        )

        try:
            activities = self._strava.list_recent_activities(after_epoch)
        except StravaAPIError as exc:
            logger.error("Backfill list failed: %s", exc)
            return

        if len(activities) > _MAX_ACTIVITIES_PER_SWEEP:
            logger.warning(
                "Backfill saw %d activities (cap %d) — truncating",
                len(activities),
                _MAX_ACTIVITIES_PER_SWEEP,
            )
            activities = activities[:_MAX_ACTIVITIES_PER_SWEEP]

        candidates = [a for a in activities if is_cycling_activity(a)]
        logger.info(
            "Backfill: %d activities, %d are rides",
            len(activities),
            len(candidates),
        )

        for activity in candidates:
            activity_id = activity.get("id")
            if not isinstance(activity_id, int):
                continue
            # process() is fully self-contained: skips already-processed
            # IDs, refetches the full activity, handles errors internally.
            self._processor.process(activity_id)
