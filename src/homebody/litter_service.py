"""The supervised litter service.

One asyncio task owns the Whisker link, the token file and the ``litter``
document. It never runs inside ``Daemon.tick``, takes no lock shared with climate
or garage, and imports no climate or garage module. It reaches the daemon only
through the ``request_publish`` hook it is handed. The supervisor (``run``)
catches every exception, logs the exception type only, and restarts the loop with
backoff, so a broken Whisker link cannot take presence or the thermostat down.
"""

from __future__ import annotations

import asyncio
import logging
import time
from collections.abc import Awaitable, Callable
from typing import Any

from homebody import litter
from homebody.litter_link import (
    ActivityRead,
    LitterError,
    LitterLink,
    LitterTimeout,
    PetRead,
    RobotRead,
    SignInRejected,
    Tokens,
)
from homebody.litter_tokens import TokenStore

log = logging.getLogger(__name__)

# Supervisor backoff after a crash: 5 s, doubling to 5 min.
BACKOFF_START = 5.0
BACKOFF_MAX = 300.0
HEALTHY_SECONDS = 300.0
# The robot is polled every 30 s and the pet profiles every 15 minutes.
POLL_SECONDS = 30.0
PET_SECONDS = 900.0
# After a failed poll or start the wait grows through these steps (seconds).
ROBOT_BACKOFF = (30.0, 60.0, 120.0, 300.0)
# The loop looks at the clock at least this often.
TICK_SECONDS = 1.0
# The service's own cap on one link call; the adapter's own is 20 s.
CALL_TIMEOUT = 30.0

NO_ROBOT = "No Litter-Robot 5 is on the account."
UNREACHABLE = "Whisker could not be reached."

Pause = Callable[[asyncio.Event, float], Awaitable[None]]


async def _pause(stop: asyncio.Event, seconds: float) -> None:
    try:
        await asyncio.wait_for(stop.wait(), seconds)
    except TimeoutError:
        pass


class LitterService:
    def __init__(
        self,
        *,
        link: LitterLink,
        store: TokenStore,
        audit: Any,
        request_publish: Callable[[], None],
        clock: Callable[[], float],
        tick_seconds: float = TICK_SECONDS,
        pause: Pause | None = None,
        call_timeout: float = CALL_TIMEOUT,
    ) -> None:
        self._link = link
        self._store = store
        self._audit = audit
        self._request_publish = request_publish
        self._clock = clock
        self._tick = tick_seconds
        self._pause = pause or _pause
        self._call_timeout = call_timeout
        self.timeout_seconds = 25.0

        self._lock = asyncio.Lock()  # serialises link calls; shared with nothing else
        self._wake = asyncio.Event()
        self._signed_in = store.load() is not None
        self._session = False  # the link has been started
        self._failures = 0
        self._link_ok: bool | None = None
        self._last_ok: float | None = None
        self._error: str | None = None
        self._robot: RobotRead | None = None
        self._pets: list[PetRead] = []
        self._activities: list[ActivityRead] = []
        self._open_at = 0.0
        self._robot_due = 0.0
        self._pets_due = 0.0
        self._published: dict[str, Any] | None = None
        link.on_tokens = self._save_tokens

    # the surface the daemon and the API use

    def snapshot(self) -> dict[str, Any]:
        return litter.build_snapshot(
            now=self._clock(),
            signed_in=self._signed_in,
            link_ok=bool(self._link_ok),
            last_ok=self._last_ok,
            error=self._error,
            robot=self._robot,
            pets=self._pets,
            activities=self._activities,
        )

    # supervisor

    async def run(self, stop: asyncio.Event) -> None:
        """Run the loop until ``stop``; restart it on any failure. Never raises
        (apart from cancellation)."""
        delay = BACKOFF_START
        watcher = asyncio.create_task(self._watch(stop))
        try:
            while not stop.is_set():
                began = time.monotonic()
                try:
                    await self._loop(stop)
                except Exception as error:  # noqa: BLE001 - the supervisor's job
                    log.warning("litter loop failed: %s", type(error).__name__)
                if stop.is_set():
                    break
                if time.monotonic() - began >= HEALTHY_SECONDS:
                    delay = BACKOFF_START
                try:
                    await self._pause(stop, delay)
                except Exception as error:  # noqa: BLE001
                    log.warning("litter backoff failed: %s", type(error).__name__)
                delay = min(delay * 2, BACKOFF_MAX)
        finally:
            watcher.cancel()
            await asyncio.gather(watcher, return_exceptions=True)
            await self._close_link()

    async def _watch(self, stop: asyncio.Event) -> None:
        await stop.wait()
        self._wake.set()

    # the loop

    async def _loop(self, stop: asyncio.Event) -> None:
        self._session = False
        while not stop.is_set():
            self._wake.clear()
            now = self._clock()
            if self._signed_in:
                if not self._session:
                    if now >= self._open_at:
                        await self._open(now)
                elif now >= self._robot_due:
                    await self._poll(now)
            self._publish_if_changed()
            wait = self._tick
            try:
                await asyncio.wait_for(self._wake.wait(), wait)
            except TimeoutError:
                pass

    # link calls

    async def _call(self, call: Callable[..., Awaitable[Any]], *args: Any) -> Any:
        async with self._lock:
            try:
                async with asyncio.timeout(self._call_timeout):
                    return await call(*args)
            except TimeoutError:
                raise LitterTimeout() from None

    async def _close_link(self) -> None:
        self._session = False
        try:
            async with asyncio.timeout(self._call_timeout):
                await self._link.close()
        except Exception as error:  # noqa: BLE001
            log.warning("litter close failed: %s", type(error).__name__)

    def _save_tokens(self, tokens: Tokens) -> None:
        try:
            self._store.save(tokens)
        except Exception as error:  # noqa: BLE001 - a failed save must not break a poll
            log.warning("litter tokens could not be saved: %s", type(error).__name__)

    async def _open(self, now: float) -> None:
        tokens = self._store.load()
        if tokens is None:
            await self._auth_lost(clear=False)
            return
        try:
            has_robot = await self._call(self._link.start, tokens)
        except SignInRejected:
            await self._auth_lost()
            return
        except Exception as error:  # noqa: BLE001
            self._fail(error, now, opening=True)
            return
        self._session = True
        self._robot_due = now
        self._pets_due = now
        if not has_robot:
            self._robot = None
            self._pets = []
            self._activities = []
            self._failures = len(ROBOT_BACKOFF)
            self._set_link(False, NO_ROBOT, now, schedule=ROBOT_BACKOFF[-1])

    async def _poll(self, now: float) -> None:
        """Poll the robot (and the pets when due). Never raises."""
        try:
            robot = await self._call(self._link.refresh_robot)
            if robot is None:
                self._robot = None
                self._set_link(False, NO_ROBOT, now, schedule=ROBOT_BACKOFF[-1])
                return
            self._robot = robot
            self._activities = await self._call(self._link.activity)
            if now >= self._pets_due:
                self._pets = await self._call(self._link.refresh_pets)
                self._pets_due = now + PET_SECONDS
        except SignInRejected:
            await self._auth_lost()
            return
        except Exception as error:  # noqa: BLE001
            self._fail(error, now)
            return
        self._failures = 0
        self._last_ok = now
        self._set_link(True, None, now, schedule=POLL_SECONDS)

    def _fail(self, error: BaseException, now: float, *, opening: bool = False) -> None:
        reason = error.reason if isinstance(error, LitterError) else UNREACHABLE
        if not isinstance(error, LitterError):
            log.warning("litter call failed: %s", type(error).__name__)
        step = ROBOT_BACKOFF[min(self._failures, len(ROBOT_BACKOFF) - 1)]
        self._failures += 1
        if opening:
            self._open_at = now + step
        self._set_link(False, reason, now, schedule=step)

    def _set_link(
        self, ok: bool, error: str | None, now: float, *, schedule: float
    ) -> None:
        if ok and self._link_ok is False:
            log.info("litter link restored")
        elif not ok and self._link_ok is not False:
            log.warning("litter link down: %s", error)
        self._link_ok = ok
        self._error = error
        self._robot_due = now + schedule

    async def _auth_lost(self, *, clear: bool = True) -> None:
        """Whisker rejected the tokens: forget them and wait for a sign-in."""
        if self._signed_in:
            log.warning("litter sign-in lapsed; sign in again")
        if clear:
            self._store.clear()
        self._signed_in = False
        self._link_ok = False
        self._error = None
        self._robot = None
        self._pets = []
        self._activities = []
        self._failures = 0
        await self._close_link()
        self._publish_if_changed()

    def _publish_if_changed(self) -> None:
        try:
            document = self.snapshot()
            if document == self._published:
                return
            self._published = document
            self._request_publish()
        except Exception as error:  # noqa: BLE001
            log.warning("litter publish request failed: %s", type(error).__name__)
