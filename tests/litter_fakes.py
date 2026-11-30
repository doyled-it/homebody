"""Builders and a fake link for the litter tests. Invented values only."""

from __future__ import annotations

import asyncio
from collections.abc import Callable
from datetime import UTC, datetime

from homebody.litter_link import (
    ActivityRead,
    LitterError,
    PetRead,
    RobotRead,
    SignInRejected,
    SleepDay,
    Tokens,
    WeightReading,
)

# 2026-11-25 21:14:00 UTC
NOW = datetime(2026, 11, 25, 21, 14, tzinfo=UTC).timestamp()
TOKENS = {"access_token": "a-1", "id_token": "i-1", "refresh_token": "r-1"}


def week(on: bool = True, start: int = 1380, end: int = 420) -> tuple[SleepDay, ...]:
    return tuple(SleepDay(d, on, start, end) for d in range(7))


def robot(**changes) -> RobotRead:
    base = dict(
        status="READY",
        status_text="Ready",
        online=True,
        drawer_percent=72,
        drawer_full=False,
        litter_percent=91,
        cat_detected=False,
        last_seen=NOW - 60,
        wait_minutes=7,
        night_light_mode="auto",
        night_light_brightness=60,
        panel_lock=False,
        sleep=week(),
        volume=40,
        timezone="America/Los_Angeles",
    )
    base.update(changes)
    return RobotRead(**base)


def pet(pid="p1", name="Tabby", readings=(), last=None) -> PetRead:
    return PetRead(pid, name, tuple(WeightReading(a, b) for a, b in readings), last)


def act(kind, at, pets=(), lb=None) -> ActivityRead:
    return ActivityRead(at, kind, tuple(pets), lb)


class FakeLitterLink:
    """An in-memory LitterLink the test drives."""

    def __init__(self) -> None:
        self.on_tokens: Callable[[Tokens], None] = lambda _t: None
        self.has_robot = True
        self.robot: RobotRead | None = robot()
        self.pets: list[PetRead] = [pet(last=11.3)]
        self.activities: list[ActivityRead] = []
        self.commands: list[tuple[str, object]] = []
        self.started_with: Tokens | None = None
        self.closed = False
        self.sign_in_error: Exception | None = None
        self.tokens_before_error = False
        self.release: asyncio.Event | None = None
        self.tokens_on_refresh = False
        self.strict_session = False  # model the adapter: sign_in closes the session
        self.open = False
        self.release_activity: asyncio.Event | None = None
        self.start_error: Exception | None = None
        self.robot_error: Exception | None = None
        self.command_error: Exception | None = None
        self.hang_on: set[str] = set()
        self.calls: list[str] = []

    async def _gate(self, name: str) -> None:
        import asyncio

        self.calls.append(name)
        if name in self.hang_on:
            await asyncio.Event().wait()

    async def start(self, tokens: Tokens) -> bool:
        await self._gate("start")
        self.started_with = tokens
        if self.start_error is not None:
            raise self.start_error
        self.open = True
        return self.has_robot

    async def sign_in(self, email: str, password: str) -> Tokens:
        await self._gate("sign_in")
        if self.strict_session:
            self.open = False  # the adapter closes the live session first
        if self.tokens_before_error:
            self.on_tokens(dict(TOKENS))  # the library fires on login, before robots
        if self.sign_in_error is not None:
            raise self.sign_in_error
        if password != "correct-horse":
            raise SignInRejected()
        self.open = True
        self.on_tokens(dict(TOKENS))
        return dict(TOKENS)

    async def refresh_robot(self) -> RobotRead | None:
        await self._gate("refresh_robot")
        if self.release is not None:
            await self.release.wait()  # a slow call the test holds open
        if self.tokens_on_refresh:
            self.on_tokens(dict(TOKENS))  # a token refresh finishing inside the call
        if self.robot_error is not None:
            raise self.robot_error
        if self.strict_session and not self.open:
            return None  # no account, as in the adapter
        return self.robot

    async def refresh_pets(self) -> list[PetRead]:
        await self._gate("refresh_pets")
        return list(self.pets)

    async def activity(self) -> list[ActivityRead]:
        await self._gate("activity")
        if self.release_activity is not None:
            await self.release_activity.wait()
        return list(self.activities)

    async def command(self, name: str, value: object) -> None:
        await self._gate("command")
        if self.command_error is not None:
            raise self.command_error
        self.commands.append((name, value))

    async def close(self) -> None:
        self.closed = True


__all__ = [
    "FakeLitterLink",
    "LitterError",
    "NOW",
    "TOKENS",
    "act",
    "pet",
    "robot",
    "week",
]
