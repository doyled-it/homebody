"""The Whisker link: error types, plain read records and the ``LitterLink`` Protocol.

Nothing here imports the Whisker library. ``litter_pylitterbot`` is the one
module that does; tests use a fake that satisfies this Protocol. The password
appears only as an argument to ``sign_in`` and is never kept.
"""

from __future__ import annotations

from collections.abc import Callable, Sequence
from dataclasses import dataclass, field
from typing import Protocol

# The saved token set: access_token, id_token and refresh_token.
Tokens = dict[str, str]

REFUSED = "Whisker refused that."
TIMED_OUT = "Whisker did not answer in time."


class LitterError(Exception):
    """A Whisker call that failed. ``reason`` is a short sentence for people and
    never holds credentials; ``status`` is the HTTP code the API answers with."""

    def __init__(self, reason: str = REFUSED, status: int = 502) -> None:
        super().__init__(reason)
        self.reason = reason
        self.status = status


class LitterTimeout(LitterError):
    def __init__(self, reason: str = TIMED_OUT) -> None:
        super().__init__(reason, 504)


class SignInRejected(LitterError):
    """Whisker did not accept the email and password (or the saved tokens)."""

    def __init__(self, reason: str = "Whisker did not accept that sign-in") -> None:
        super().__init__(reason, 401)


@dataclass(frozen=True)
class SleepDay:
    day: int  # 0 to 6
    on: bool
    start_minute: int  # minutes from midnight
    end_minute: int


SLEEP_REFUSED = (
    "Sleep mode differs by day, so it cannot be switched here. "
    "Change it in the Whisker app."
)


SLEEP_NO_SCHEDULE = (
    "The robot has no sleep schedule to switch. Set one in the Whisker app."
)


def sleep_refusal(days: Sequence[SleepDay]) -> str | None:
    """Why the sleep toggle is refused for this schedule, or None when allowed."""
    if not days:
        return SLEEP_NO_SCHEDULE
    return None if sleep_toggle_ok(days) else SLEEP_REFUSED


def sleep_toggle_ok(days: Sequence[SleepDay]) -> bool:
    """True when all seven days share one enabled flag.

    The library's toggle sets every day to the one value, so on a schedule where
    days differ (weekdays only, say) off then on would enable the weekend. Then the
    schedule is shown read-only and the toggle is refused.
    """
    return len(days) == 7 and len({d.on for d in days}) == 1


@dataclass(frozen=True)
class RobotRead:
    """One poll of the Litter-Robot 5. Unknown values are None."""

    model: str = "Litter-Robot 5"
    status: str | None = None  # the LitterBoxStatus member name, e.g. "READY"
    status_text: str | None = None  # Whisker's wording for it
    online: bool | None = None
    drawer_percent: int | None = None
    drawer_full: bool | None = None
    litter_percent: int | None = None
    cat_detected: bool | None = None
    last_seen: float | None = None
    wait_minutes: int | None = None
    night_light_mode: str | None = None  # on, off or auto
    night_light_brightness: int | None = None
    panel_lock: bool | None = None
    sleep: tuple[SleepDay, ...] = ()
    volume: int | None = None  # None when the robot sent no sound settings
    timezone: str | None = None


@dataclass(frozen=True)
class WeightReading:
    at: float
    lb: float


@dataclass(frozen=True)
class PetRead:
    id: str
    name: str
    readings: tuple[WeightReading, ...] = ()  # the weight history, may be empty
    last_reading_lb: float | None = None  # a real reading, not the profile weight


@dataclass(frozen=True)
class ActivityRead:
    at: float
    kind: str  # the Whisker activity type, e.g. CYCLE_COMPLETED
    pet_ids: tuple[str, ...] = field(default_factory=tuple)
    weight_lb: float | None = None  # PET_VISIT only


class LitterLink(Protocol):
    """Everything the service needs from Whisker. Each call is bounded by a
    timeout and raises ``LitterError`` (``LitterTimeout`` for a timeout)."""

    # Called with the new token set after a sign-in or a refresh.
    on_tokens: Callable[[Tokens], None]

    # True once a Litter-Robot 5 has been found on the account.
    @property
    def has_robot(self) -> bool: ...

    async def start(self, tokens: Tokens) -> bool:
        """Open a session from saved tokens and load the robots. False when no
        Litter-Robot 5 is on the account."""
        ...

    async def sign_in(self, email: str, password: str) -> Tokens:
        """Sign in once; return the tokens. Raises ``SignInRejected``."""
        ...

    async def refresh_robot(self) -> RobotRead | None: ...

    async def refresh_pets(self) -> list[PetRead]: ...

    async def activity(self) -> list[ActivityRead]: ...

    async def command(self, name: str, value: object) -> None: ...

    async def close(self) -> None: ...
