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
from collections import deque
from collections.abc import Awaitable, Callable
from typing import TYPE_CHECKING, Any, Literal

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
    sleep_refusal,
)
from homebody.litter_tokens import FILE_NAME, TokenStore

if TYPE_CHECKING:
    from homebody.config import Config
    from homebody.daemon import Daemon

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
# The service's own cap on one link call, lock wait included; the adapter's own
# per-call timeout is 20 s.
CALL_TIMEOUT = 30.0
# The API cap on one litter request. A command's own deadline (lock wait plus the
# Whisker call) is below it, so the service records a timeout before the API
# would cut the request off.
API_CAP = 25.0
COMMAND_DEADLINE = 22.0

# At most 10 litter commands a minute (all origins) and 5 sign-ins in 10 minutes.
COMMAND_CAP = 10
COMMAND_WINDOW = 60.0
SIGNIN_CAP = 5
SIGNIN_WINDOW = 600.0
MAX_CREDENTIAL = 256
SIGNIN_REFUSED = "Whisker did not accept that sign-in"

NO_ROBOT = "No Litter-Robot 5 is on the account."
UNREACHABLE = "Whisker could not be reached."

Pause = Callable[[asyncio.Event, float], Awaitable[None]]


async def _pause(stop: asyncio.Event, seconds: float) -> None:
    try:
        await asyncio.wait_for(stop.wait(), seconds)
    except TimeoutError:
        pass


class _Limit:
    """A sliding window: at most ``cap`` hits in the last ``window`` seconds."""

    def __init__(self, cap: int, window: float, clock: Callable[[], float]) -> None:
        self._cap, self._window, self._clock = cap, window, clock
        self._hits: deque[float] = deque()

    def allow(self) -> bool:
        now = self._clock()
        while self._hits and not 0 <= now - self._hits[0] < self._window:
            self._hits.popleft()
        if len(self._hits) >= self._cap:
            return False
        self._hits.append(now)
        return True


Origin = Literal["home", "tunnel"]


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
        command_deadline: float = COMMAND_DEADLINE,
    ) -> None:
        self._link = link
        self._store = store
        self._audit = audit
        self._request_publish = request_publish
        self._clock = clock
        self._tick = tick_seconds
        self._pause = pause or _pause
        self._call_timeout = call_timeout
        self._command_deadline = command_deadline
        self.timeout_seconds = API_CAP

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
        self._signing_in = False
        # Set when a command or sign-in asks for a poll now; a poll that was already
        # running must not reschedule over it.
        self._poll_requested = False
        # Bumped whenever the session changes (sign-out, a lapse, a new sign-in), so
        # a poll that started under an older session cannot write its results.
        self._gen = 0
        self._commands = _Limit(COMMAND_CAP, COMMAND_WINDOW, clock)
        self._signins = _Limit(SIGNIN_CAP, SIGNIN_WINDOW, clock)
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

    def actor_tag(self, email: str) -> str:
        return self._audit.tag(email)

    def _record(
        self, event: str, origin: Origin, actor: str | None, result: str
    ) -> None:
        if self._audit is None:
            return
        try:
            self._audit.record(
                event, origin=origin, actor=actor, result=result, kind="litter"
            )
        except Exception as error:  # noqa: BLE001
            log.warning("litter audit failed: %s", type(error).__name__)

    async def sign_in(
        self, email: object, password: object, origin: Origin
    ) -> dict[str, Any]:
        """Sign in once from the home network. The password lives only in this
        call's arguments; nothing here stores, logs or echoes it."""
        if origin != "home":
            self._record("sign_in", origin, None, "refused_origin")
            raise LitterError("Sign in to Whisker from the home Wi-Fi.", 403)
        if not all(
            isinstance(v, str) and 0 < len(v) <= MAX_CREDENTIAL
            for v in (email, password)
        ):
            raise LitterError("Enter the Whisker email and password.", 400)
        if not self._signins.allow():
            self._record("sign_in", origin, None, "limited")
            raise LitterError(
                "Too many sign-in attempts. Try again in a few minutes.", 429
            )
        self._signing_in = True
        was_open = self._signed_in and self._session
        accepted = False
        try:
            tokens = await self._call(self._link.sign_in, email, password)
            accepted = True
        except SignInRejected:
            self._record("sign_in", origin, None, "rejected")
            raise LitterError(SIGNIN_REFUSED, 401) from None
        except LitterError as error:
            self._record("sign_in", origin, None, "failed")
            raise LitterError(error.reason, error.status) from None
        except Exception as error:  # noqa: BLE001 - never pass the library's text on
            log.warning("litter sign-in failed: %s", type(error).__name__)
            self._record("sign_in", origin, None, "failed")
            raise LitterError(UNREACHABLE, 502) from None
        finally:
            self._signing_in = False
            if was_open and not accepted:
                # The link closes a live session before it signs in, so after a
                # failed sign-in there is none: restart it from the saved tokens.
                self._session = False
                self._open_at = self._clock()
                self._wake.set()
        try:
            self._store.save(tokens)
        except Exception as error:  # noqa: BLE001
            log.warning("litter tokens could not be saved: %s", type(error).__name__)
            await self._close_link()
            self._record("sign_in", origin, None, "failed")
            raise LitterError("The hub could not keep the sign-in.", 500) from None
        now = self._clock()
        self._gen += 1
        self._signed_in = True
        self._session = True
        self._failures = 0
        self._pets_due = now
        self._poll_soon(now)  # the poll that fills the card runs off this request
        self._publish_if_changed()
        self._record("sign_in", origin, None, "ok")
        return {"robot": self._link.has_robot}

    async def sign_out(self, origin: Origin) -> None:
        if origin != "home":
            self._record("sign_out", origin, None, "refused_origin")
            raise LitterError("Sign out of Whisker from the home Wi-Fi.", 403)
        # Forget everything first, in one step with no await, so an in-flight poll
        # cannot undo it; the close then waits its turn for the link.
        self._gen += 1
        self._store.clear()
        self._forget()
        self._publish_if_changed()
        await self._close_link()
        self._record("sign_out", origin, None, "ok")

    async def command(
        self, action: object, value: object, origin: Origin, actor: str | None
    ) -> None:
        """Validate and run one control. Raises ``LitterError`` carrying the HTTP
        status; success means Whisker accepted it."""
        try:
            value = litter.validate_command(action, value)
        except litter.CommandInvalid as error:
            raise LitterError(str(error), 400) from None
        name = str(action)
        robot = self._robot
        if not self._signed_in:
            raise LitterError("Sign in to Whisker first.", 409)
        if not self._link_ok or robot is None or robot.online is False:
            raise LitterError("The litter box is offline.", 409)
        if name == "sleep_mode" and (why := sleep_refusal(robot.sleep)):
            raise LitterError(why, 409)
        if not self._commands.allow():
            self._record(name, origin, actor, "limited")
            raise LitterError("Too many litter commands. Wait a minute.", 429)
        try:
            await self._call(
                self._link.command, name, value, limit=self._command_deadline
            )
        except asyncio.CancelledError:
            # The API's own cap cut the request off. Whisker may still run it, so
            # the audit log says so.
            self._record(name, origin, actor, "cancelled")
            raise
        except SignInRejected:
            self._record(name, origin, actor, "signed_out")
            await self._auth_lost()
            raise LitterError("Whisker sign-in lapsed. Sign in again.", 401) from None
        except LitterTimeout:
            self._record(name, origin, actor, "timeout")
            self._poll_soon(self._clock())  # let the next poll settle it
            raise
        except LitterError as error:
            self._record(name, origin, actor, "refused")
            raise LitterError(error.reason, error.status) from None
        except Exception as error:  # noqa: BLE001
            log.warning("litter command failed: %s", type(error).__name__)
            self._record(name, origin, actor, "failed")
            raise LitterError(UNREACHABLE, 502) from None
        self._record(name, origin, actor, "ok")
        self._poll_soon(self._clock())
        self._publish_if_changed()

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

    async def _call(
        self,
        call: Callable[..., Awaitable[Any]],
        *args: Any,
        limit: float | None = None,
    ) -> Any:
        """Run one link call, serialised. ``limit`` bounds the lock wait and the
        call together (the service's own timeout, below the API's)."""
        try:
            async with asyncio.timeout(limit or self._call_timeout):
                async with self._lock:
                    return await call(*args)
        except TimeoutError:
            raise LitterTimeout() from None

    def _poll_soon(self, now: float) -> None:
        """Make the next robot poll due now and wake the loop to run it."""
        self._robot_due = now
        self._poll_requested = True
        self._wake.set()

    async def _close_link(self) -> None:
        self._session = False
        try:
            async with asyncio.timeout(self._call_timeout):
                async with self._lock:
                    await self._link.close()
        except Exception as error:  # noqa: BLE001
            log.warning("litter close failed: %s", type(error).__name__)

    def _save_tokens(self, tokens: Tokens) -> None:
        # Nothing is saved while signed out or while a sign-in is in flight: the
        # library fires its token event on login, before the robots load, and a
        # sign-in that then fails must not leave a token file behind.
        if not self._signed_in or self._signing_in:
            return
        try:
            self._store.save(tokens)
        except Exception as error:  # noqa: BLE001 - a failed save must not break a poll
            log.warning("litter tokens could not be saved: %s", type(error).__name__)

    async def _open(self, now: float) -> None:
        tokens = self._store.load()
        if tokens is None:
            await self._auth_lost(clear=False)
            return
        gen = self._gen
        try:
            has_robot = await self._call(self._link.start, tokens)
        except SignInRejected:
            if gen == self._gen:
                await self._auth_lost()
            return
        except Exception as error:  # noqa: BLE001
            if gen == self._gen:
                self._fail(error, now, opening=True)
            return
        if gen != self._gen:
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
        """Poll the robot (and the pets when due). Never raises. Results from a
        session that ended meanwhile (sign-out, a lapse) are discarded."""
        gen = self._gen
        self._poll_requested = False
        try:
            robot = await self._call(self._link.refresh_robot)
            if gen != self._gen:
                return
            if robot is None:
                self._robot = None
                self._set_link(False, NO_ROBOT, now, schedule=ROBOT_BACKOFF[-1])
                return
            self._robot = robot
            activities = await self._call(self._link.activity)
            if gen != self._gen:
                return
            self._activities = activities
            if now >= self._pets_due:
                pets = await self._call(self._link.refresh_pets)
                if gen != self._gen:
                    return
                self._pets = pets
                self._pets_due = now + PET_SECONDS
        except SignInRejected:
            if gen == self._gen:
                await self._auth_lost()
            return
        except Exception as error:  # noqa: BLE001
            if gen == self._gen:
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
        self._robot_due = now if self._poll_requested else now + schedule

    async def _auth_lost(self, *, clear: bool = True) -> None:
        """Whisker rejected the tokens: forget them and wait for a sign-in."""
        if self._signed_in:
            log.warning("litter sign-in lapsed; sign in again")
        self._gen += 1
        if clear:
            self._store.clear()
        self._forget()
        await self._close_link()
        self._publish_if_changed()

    def _forget(self) -> None:
        """Drop the session's data and mark the service signed out."""
        self._signed_in = False
        self._link_ok = False
        self._error = None
        self._robot = None
        self._pets = []
        self._activities = []
        self._failures = 0

    def _publish_if_changed(self) -> None:
        try:
            document = self.snapshot()
            if document == self._published:
                return
            self._published = document
            self._request_publish()
        except Exception as error:  # noqa: BLE001
            log.warning("litter publish request failed: %s", type(error).__name__)


def build(
    config: Config,
    daemon: Daemon,
    *,
    link_factory: Callable[[Any], LitterLink] | None = None,
) -> LitterService | None:
    """The real service, or None when the module is off or cannot start."""
    litter_config = config.litter
    if litter_config is None or not litter_config.enabled:
        if config.litter_error:
            log.warning("litter is off: %s", config.litter_error)
        return None
    try:
        link = (link_factory or _default_link)(litter_config)
        from homebody.audit import AuditLog  # the shared audit file; imported lazily

        return LitterService(
            link=link,
            store=TokenStore(config.state_dir / FILE_NAME),
            audit=AuditLog(config.state_dir, time.time),
            request_publish=daemon.request_publish,
            clock=time.time,
        )
    except Exception as error:  # noqa: BLE001 - a module that cannot start stays off
        log.warning("litter could not be built: %s", type(error).__name__)
        return None


def _default_link(_config: Any) -> LitterLink:
    """The pylitterbot adapter, imported only here so tests never load it."""
    from homebody.litter_pylitterbot import PylitterbotLink

    return PylitterbotLink()
