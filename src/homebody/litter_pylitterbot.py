"""The Whisker adapter: the only module that imports pylitterbot.

It implements ``LitterLink`` over pylitterbot's ``Account``. Every call runs
under a timeout. Errors leave this module as ``LitterError`` with a fixed
sentence: the library's own message is never passed on, since it can echo what
was sent. The password is a local argument to ``sign_in`` and is not kept.
"""

from __future__ import annotations

import asyncio
import logging
from collections.abc import Awaitable, Callable
from datetime import UTC, datetime, time
from typing import Any

from homebody.litter_link import (
    REFUSED,
    ActivityRead,
    LitterError,
    LitterTimeout,
    PetRead,
    RobotRead,
    SignInRejected,
    SleepDay,
    Tokens,
    WeightReading,
    sleep_refusal,
)

log = logging.getLogger(__name__)

# These libraries log raw exception text, request URLs (with the robot serial)
# and payload data at ERROR. None of it belongs in the hub log, so they are
# silenced here; this module logs what matters by exception type only.
_QUIET_LOGGERS = ("pylitterbot", "pycognito", "botocore", "boto3", "urllib3")
for _name in _QUIET_LOGGERS:
    logging.getLogger(_name).setLevel(logging.CRITICAL)

CALL_TIMEOUT = 20.0
ACTIVITY_LIMIT = 100
WEIGHT_LIMIT = 50
# Cognito answers that mean "these credentials are wrong".
_REFRESH_CODES = {"NotAuthorizedException"}
_SIGNIN_CODES = {
    "NotAuthorizedException",
    "UserNotFoundException",
    "PasswordResetRequiredException",
}
_UNREACHABLE = "Whisker could not be reached."

AccountFactory = Callable[[Tokens | None, Callable[[Any], None]], Any]


def _robot_types() -> list[type]:
    """Only the Litter-Robot 5 is fetched; other robot types are never asked for."""
    from pylitterbot.robot.litterrobot5 import LitterRobot5

    return [LitterRobot5]


def _default_factory(token: Tokens | None, callback: Callable[[Any], None]) -> Any:
    from pylitterbot import Account

    return Account(
        token=token, token_update_callback=callback, robot_types=_robot_types()
    )


class _AuthStatus(LitterError):
    """The robot API answered 401 or 403. Internal: ``_guarded`` turns it into one
    forced token refresh, and only a second failure counts as a rejection."""

    def __init__(self) -> None:
        super().__init__(_UNREACHABLE, 502)


def _chain(error: BaseException) -> list[BaseException]:
    """The error and what led to it, through ``__cause__`` or ``__context__``.

    pylitterbot's ``Account.connect`` does ``raise LitterRobotLoginException(
    f"...{err.response['message']}") from err``, but a Cognito ``ClientError`` has
    no top-level ``message`` key, so the f-string raises ``KeyError`` inside the
    handler and the Cognito error survives only as ``__context__``. Bounded.
    """
    out: list[BaseException] = []
    while error is not None and len(out) < 5:
        out.append(error)
        error = error.__cause__ or error.__context__  # type: ignore[assignment]
    return out


def _cognito_code(error: BaseException) -> str | None:
    for item in _chain(error):
        response = getattr(item, "response", None)
        if isinstance(response, dict):
            code = response.get("Error", {}).get("Code")
            if isinstance(code, str):
                return code
    return None


def _auth_status(error: BaseException) -> bool:
    return any(getattr(e, "status", None) in (401, 403) for e in _chain(error))


def translate(error: BaseException, *, signing_in: bool = False) -> LitterError:
    """Map anything the library raises onto a ``LitterError`` with a fixed text.

    Only Cognito saying the credentials are wrong is a ``SignInRejected`` (a
    refresh token refused, or a bad password when ``signing_in``). A throttle, a
    5xx or a network error is a 502, so a transient failure never costs the
    owner their sign-in. A 401 or 403 from the robot API is ``_AuthStatus``.
    """
    if isinstance(error, LitterError):
        return error
    if isinstance(error, TimeoutError):
        return LitterTimeout()
    code = _cognito_code(error)
    if code in (_SIGNIN_CODES if signing_in else _REFRESH_CODES):
        return SignInRejected()
    if not signing_in and _auth_status(error):
        return _AuthStatus()
    return LitterError(_UNREACHABLE, 502)


def _minutes(value: time | int | None) -> int:
    if isinstance(value, time):
        return value.hour * 60 + value.minute
    return int(value or 0)


def _stamp_text(value: Any) -> float | None:
    """Whisker's ISO text (a trailing Z, any fraction) as epoch seconds."""
    if not isinstance(value, str) or not value:
        return None
    try:
        parsed = datetime.fromisoformat(value.replace("Z", "+00:00"))
    except ValueError:
        return None
    if parsed.tzinfo is None:
        parsed = parsed.replace(tzinfo=UTC)
    return parsed.timestamp()


def _stamp(value: Any) -> float | None:
    if isinstance(value, datetime):
        return value.timestamp()
    if isinstance(value, str) and value:
        try:
            return datetime.fromisoformat(value).timestamp()
        except ValueError:
            return None
    return None


class PylitterbotLink:
    def __init__(
        self,
        *,
        account_factory: AccountFactory | None = None,
        timeout: float = CALL_TIMEOUT,
    ) -> None:
        self._factory = account_factory or _default_factory
        self._timeout = timeout
        self._account: Any = None
        self._robot: Any = None
        # Bumped on every close, so a late token callback from a closed session
        # (a refresh still running when the owner signed out) is dropped.
        self._generation = 0
        # True while sign_in runs: the library fires its token event on login,
        # before the robots load, and a sign-in that then fails must save nothing.
        self._signing_in = False
        # The last good pets and activity, kept when their (separate) services
        # answer 401 or 403, and which of them is currently failing that way.
        self._pets_cache: list[PetRead] = []
        self._activity_cache: list[ActivityRead] = []
        self._soft_down: set[str] = set()
        self.on_tokens: Callable[[Tokens], None] = lambda _t: None

    # session

    def _callback_for(self, generation: int) -> Callable[[Any], None]:
        return lambda tokens: self._tokens_changed(tokens, generation)

    def _tokens_changed(self, tokens: Any, generation: int) -> None:
        if generation != self._generation or self._signing_in:
            return
        if isinstance(tokens, dict) and tokens:
            try:
                self.on_tokens({k: v for k, v in tokens.items() if isinstance(v, str)})
            except Exception as error:  # noqa: BLE001 - saving must not break a poll
                log.warning("litter token hook failed: %s", type(error).__name__)

    async def _bounded(
        self, awaitable: Awaitable[Any], *, signing_in: bool = False
    ) -> Any:
        try:
            async with asyncio.timeout(self._timeout):
                return await awaitable
        except asyncio.CancelledError:
            raise
        except Exception as error:
            raise translate(error, signing_in=signing_in) from None

    async def _guarded(self, make: Callable[[], Awaitable[Any]]) -> Any:
        """Run a robot API call. On a 401 or 403 force one token refresh and try
        once more; only a second auth failure (or Cognito refusing the refresh
        token) is a rejection that clears the sign-in."""
        try:
            return await self._bounded(make())
        except _AuthStatus:
            pass
        await self._bounded(self._account.session.refresh_tokens(ignore_unexpired=True))
        try:
            return await self._bounded(make())
        except _AuthStatus:
            raise SignInRejected() from None

    @property
    def has_robot(self) -> bool:
        return self._robot is not None

    def _pick_robot(self, *, quiet: bool = False) -> bool:
        robots = [r for r in self._account.robots if type(r).__name__ == "LitterRobot5"]
        if len(robots) > 1:
            log.info("more than one Litter-Robot 5 on the account; using the first")
        self._robot = robots[0] if robots else None
        if self._robot is None and not quiet:
            log.info("no Litter-Robot 5 on the account")
        return self._robot is not None

    async def start(self, tokens: Tokens) -> bool:
        await self.close()
        account = self._factory(tokens, self._callback_for(self._generation))
        self._account = account
        try:
            await self._guarded(
                lambda: account.connect(
                    load_robots=True, load_pets=False, robot_types=_robot_types()
                )
            )
        except LitterError:
            await self.close()
            raise
        return self._pick_robot()

    async def sign_in(self, email: str, password: str) -> Tokens:
        await self.close()
        account = self._factory(None, self._callback_for(self._generation))
        self._account = account
        self._signing_in = True
        try:
            await self._bounded(
                account.connect(
                    username=email,
                    password=password,
                    load_robots=True,
                    load_pets=False,
                    robot_types=_robot_types(),
                ),
                signing_in=True,
            )
        except LitterError:
            await self.close()
            raise
        finally:
            self._signing_in = False
        tokens = account.session.tokens
        if not tokens:
            await self.close()
            raise SignInRejected()
        self._pick_robot()
        return {k: v for k, v in tokens.items() if isinstance(v, str)}

    async def close(self) -> None:
        account, self._account, self._robot = self._account, None, None
        self._generation += 1
        self._pets_cache, self._activity_cache = [], []
        self._soft_down.clear()
        if account is None:
            return
        try:
            async with asyncio.timeout(self._timeout):
                await account.disconnect()
        except asyncio.CancelledError:
            raise
        except Exception as error:  # noqa: BLE001
            log.warning("litter close failed: %s", type(error).__name__)

    # reads

    async def refresh_robot(self) -> RobotRead | None:
        if self._robot is None and self._account is not None:
            # A failed fetch at start leaves no robot; ask again on each poll (the
            # service backs these polls off) instead of waiting for a restart.
            await self._guarded(
                lambda: self._account.load_robots(robot_types=_robot_types())
            )
            self._pick_robot(quiet=True)
        robot = self._robot
        if robot is None:
            return None
        await self._guarded(robot.refresh)
        return self._read(robot)

    @staticmethod
    def _read(robot: Any) -> RobotRead:
        status = robot.status
        mode = robot.night_light_mode
        schedule = robot.sleep_schedule
        days = tuple(
            SleepDay(
                int(getattr(d.day, "value", d.day)),
                bool(d.is_enabled),
                _minutes(d.sleep_time),
                _minutes(d.wake_time),
            )
            for d in (schedule.days if schedule is not None else ())
        )
        data = getattr(robot, "_data", None)
        if not isinstance(data, dict):
            data = {}

        def has(block: str) -> bool:
            # pylitterbot answers a default (7, 0) when a block is missing; an
            # offline payload can lack them, so the value is null instead.
            return isinstance(data.get(block), dict)

        cat = robot.cat_detect
        seen = _stamp(robot.last_seen)
        if seen is None:
            # Whisker's robot record: state.lastSeen (what the library reads),
            # else state.isOnlineUpdatedAt.
            state = getattr(robot, "_state", None)
            raw = state.get("isOnlineUpdatedAt") if isinstance(state, dict) else None
            seen = _stamp_text(raw)
        return RobotRead(
            model=robot.model,
            status=status.name,
            status_text=robot.status_text,
            online=bool(robot.is_online),
            drawer_percent=round(robot.waste_drawer_level),
            drawer_full=bool(robot.is_waste_drawer_full),
            litter_percent=round(robot.litter_level),
            cat_detected=bool(cat) and str(cat).lower() != "clear",
            last_seen=seen,
            wait_minutes=(
                robot.clean_cycle_wait_time_minutes
                if has("litterRobotSettings")
                else None
            ),
            night_light_mode=(
                str(mode.value).lower()
                if mode is not None and has("nightLightSettings")
                else None
            ),
            night_light_brightness=(
                robot.night_light_brightness if has("nightLightSettings") else None
            ),
            panel_lock=bool(robot.panel_lock_enabled),
            sleep=days,
            volume=int(robot.sound_volume) if has("soundSettings") else None,
            timezone=robot.timezone,
        )

    async def refresh_pets(self) -> list[PetRead]:
        if self._account is None:
            return []
        # Pets come from another host. A 401 or 403 there is not a lapsed sign-in:
        # keep the old pets and say so once, never reject or force a refresh.
        try:
            await self._bounded(self._account.load_pets())
        except _AuthStatus as error:
            return self._soft("pets", error, self._pets_cache)
        self._soft_down.discard("pets")
        out: list[PetRead] = []
        for pet in self._account.pets:
            readings: tuple[WeightReading, ...] = ()
            try:
                history = await self._bounded(pet.fetch_weight_history(WEIGHT_LIMIT))
                readings = tuple(
                    WeightReading(m.timestamp.timestamp(), float(m.weight))
                    for m in history
                )
            except LitterError as error:
                # An empty history is an error in the library; it is not fatal.
                log.debug("pet weight history unavailable: %s", type(error).__name__)
            except Exception as error:  # noqa: BLE001
                log.debug("pet weight history unreadable: %s", type(error).__name__)
            last = pet.last_weight_reading
            out.append(
                PetRead(
                    str(pet.id),
                    str(pet.name),
                    readings,
                    None if last is None else float(last),
                )
            )
        self._pets_cache = out
        return list(out)

    def _soft(self, name: str, error: BaseException, cached: list[Any]) -> list[Any]:
        if name not in self._soft_down:
            self._soft_down.add(name)
            log.warning("litter %s unavailable: %s", name, type(error).__name__)
        return list(cached)

    async def activity(self) -> list[ActivityRead]:
        if self._robot is None:
            return []
        robot = self._robot
        try:
            raw = await self._bounded(robot.get_activities(limit=ACTIVITY_LIMIT))
        except _AuthStatus as error:
            return self._soft("activity", error, self._activity_cache)
        self._soft_down.discard("activity")
        out: list[ActivityRead] = []
        for item in raw if isinstance(raw, list) else []:
            if not isinstance(item, dict):
                continue
            at = _stamp(item.get("timestamp"))
            kind = item.get("type")
            if at is None or not isinstance(kind, str):
                continue
            ids = item.get("petIds")
            weight = item.get("petWeight")
            out.append(
                ActivityRead(
                    at,
                    kind,
                    tuple(str(i) for i in ids) if isinstance(ids, list) else (),
                    weight / 100
                    if kind == "PET_VISIT" and isinstance(weight, int | float)
                    else None,
                )
            )
        self._activity_cache = out
        return list(out)

    # controls

    async def command(self, name: str, value: object) -> None:
        robot = self._robot
        if robot is None:
            raise LitterError("No Litter-Robot 5 is connected.", 502)
        if name == "sleep_mode":
            # Checked against the schedule as it is now, not as last published.
            if why := sleep_refusal(self._read(robot).sleep):
                raise LitterError(why, 409)
        call = self._call_for(robot, name, value)
        result = await self._bounded(call)
        if result is not True:
            raise LitterError(REFUSED, 502)

    @staticmethod
    def _call_for(robot: Any, name: str, value: object) -> Awaitable[Any]:
        if name == "clean":
            return robot.start_cleaning()
        if name == "reset_drawer":
            return robot.reset_waste_drawer()
        if name == "night_light_mode":
            from pylitterbot.enums import NightLightMode

            return robot.set_night_light_mode(NightLightMode[str(value).upper()])
        if name == "night_light_brightness":
            return robot.set_night_light_brightness(value)
        if name == "panel_lock":
            return robot.set_panel_lockout(value)
        if name == "sleep_mode":
            return robot.set_sleep_mode(value)
        if name == "wait_time":
            return robot.set_wait_time(value)
        if name == "volume":
            return robot.set_volume(value)
        raise LitterError("Unknown litter action.", 400)
