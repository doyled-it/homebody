"""The litter model: pure functions with no I/O and no clock of their own.

``state_for`` maps Whisker's status onto the fixed state set, ``build_snapshot``
builds the ``litter`` block of ``homebody.json`` (every key always present, null
when unknown, no serial or robot name), and ``validate_command`` checks a
control request against the design table.
"""

from __future__ import annotations

from collections.abc import Sequence
from datetime import UTC, datetime
from typing import Any
from zoneinfo import ZoneInfo

from homebody.litter_link import (
    ActivityRead,
    PetRead,
    RobotRead,
    SleepDay,
    sleep_toggle_ok,
)


def iso(timestamp: float) -> str:
    """UTC ISO 8601 with a Z, whole seconds, as in the rest of the document."""
    return datetime.fromtimestamp(int(timestamp), UTC).strftime("%Y-%m-%dT%H:%M:%SZ")


STATES = frozenset(
    {
        "ready",
        "cleaning",
        "cat_detected",
        "drawer_full",
        "paused",
        "fault",
        "offline",
        "unknown",
    }
)

# pylitterbot LitterBoxStatus member name -> state. A name not listed is unknown.
_STATE_OF = {
    "READY": "ready",
    "CLEAN_CYCLE_COMPLETE": "ready",
    # "almost full" still cleans; state_text carries Whisker's wording.
    "DRAWER_FULL_1": "ready",
    "DRAWER_FULL_2": "ready",
    "CLEAN_CYCLE": "cleaning",
    "EMPTY_CYCLE": "cleaning",
    "CAT_DETECTED": "cat_detected",
    "CAT_SENSOR_TIMING": "cat_detected",
    "CAT_SENSOR_INTERRUPTED": "cat_detected",
    "DRAWER_FULL": "drawer_full",
    "STARTUP_DRAWER_FULL": "drawer_full",
    "PAUSED": "paused",
    "BONNET_REMOVED": "fault",
    "CAT_SENSOR_FAULT": "fault",
    "DUMP_HOME_POSITION_FAULT": "fault",
    "DUMP_POSITION_FAULT": "fault",
    "HOME_POSITION_FAULT": "fault",
    "OVER_TORQUE_FAULT": "fault",
    "PINCH_DETECT": "fault",
    "STARTUP_CAT_SENSOR_FAULT": "fault",
    "STARTUP_PINCH_DETECT": "fault",
    "OFFLINE": "offline",
}

MAX_WEIGHTS = 50
MAX_RECENT = 10

_EVENT = {
    "PET_VISIT": "visit",
    "CYCLE_COMPLETED": "clean",
    "CYCLE_INTERRUPTED": "interrupted",
}
_LABEL = {
    "visit": "Visit",
    "clean": "Clean",
    "interrupted": "Interrupted",
    "other": "Other",
}


def state_for(
    status: str | None, text: str | None, online: bool | None
) -> tuple[str, str]:
    """``(state, state_text)``. An offline robot is offline whatever its status says."""
    if online is False:
        return "offline", text or "Offline"
    return _STATE_OF.get(status or "", "unknown"), text or "Unknown"


def _hhmm(minutes: int) -> str:
    minutes %= 1440
    return f"{minutes // 60:02d}:{minutes % 60:02d}"


def _sleep(days: Sequence[SleepDay]) -> dict[str, Any]:
    if not days:
        return {
            "on": None,
            "start": None,
            "end": None,
            "varies": False,
            "toggle_ok": False,
        }
    toggle = sleep_toggle_ok(days)
    enabled = [d for d in days if d.on]
    if not enabled:
        return {
            "on": False,
            "start": None,
            "end": None,
            "varies": False,
            "toggle_ok": toggle,
        }
    windows = {(d.start_minute, d.end_minute) for d in enabled}
    if len(windows) == 1:
        start, end = next(iter(windows))
        return {
            "on": True,
            "start": _hhmm(start),
            "end": _hhmm(end),
            "varies": False,
            "toggle_ok": toggle,
        }
    return {
        "on": True,
        "start": None,
        "end": None,
        "varies": True,
        "toggle_ok": toggle,
    }


def _local_midnight(now: float, zone: str | None) -> float:
    try:
        tz = ZoneInfo(zone) if zone else UTC
    except Exception:  # noqa: BLE001 - a bad name falls back to UTC
        tz = UTC
    local = datetime.fromtimestamp(now, tz)
    return local.replace(hour=0, minute=0, second=0, microsecond=0).timestamp()


def _robot(
    robot: RobotRead, activities: Sequence[ActivityRead], now: float
) -> dict[str, Any]:
    state, text = state_for(robot.status, robot.status_text, robot.online)
    cleans = [a.at for a in activities if a.kind == "CYCLE_COMPLETED"]
    midnight = _local_midnight(now, robot.timezone)
    return {
        "model": robot.model,
        "online": robot.online,
        "state": state,
        "state_text": text,
        "drawer_percent": robot.drawer_percent,
        "drawer_full": robot.drawer_full,
        "litter_percent": robot.litter_percent,
        "cat_detected": robot.cat_detected,
        "last_seen": None if robot.last_seen is None else iso(robot.last_seen),
        "last_clean": iso(max(cleans)) if cleans else None,
        "cycles_today": sum(1 for at in cleans if at >= midnight),
        "wait_minutes": robot.wait_minutes,
        "night_light": {
            "mode": robot.night_light_mode,
            "brightness": robot.night_light_brightness,
        },
        "panel_lock": robot.panel_lock,
        "sleep": _sleep(robot.sleep),
        "volume": robot.volume,
    }


def _cat(pet: PetRead, activities: Sequence[ActivityRead]) -> dict[str, Any]:
    visits = sorted(
        (a for a in activities if a.kind == "PET_VISIT" and pet.id in a.pet_ids),
        key=lambda a: a.at,
    )
    # Source order: the weight history, then visit weights, then one last reading.
    readings = [(r.at, r.lb) for r in sorted(pet.readings, key=lambda r: r.at)]
    if not readings:
        readings = [(a.at, a.weight_lb) for a in visits if a.weight_lb is not None]
    readings = readings[-MAX_WEIGHTS:]
    weight = readings[-1][1] if readings else pet.last_reading_lb
    return {
        "id": pet.id,
        "name": pet.name,
        "weight_lb": weight,
        "weights": [{"at": iso(at), "lb": lb} for at, lb in readings],
        "last_visit": iso(visits[-1].at) if visits else None,
    }


def build_snapshot(
    *,
    now: float,
    signed_in: bool,
    link_ok: bool,
    last_ok: float | None,
    error: str | None,
    robot: RobotRead | None,
    pets: Sequence[PetRead],
    activities: Sequence[ActivityRead],
) -> dict[str, Any]:
    ordered = sorted(activities, key=lambda a: a.at, reverse=True)
    recent = []
    for a in ordered[:MAX_RECENT]:
        event = _EVENT.get(a.kind, "other")
        recent.append(
            {
                "at": iso(a.at),
                "event": event,
                "label": _LABEL[event],
                "cat": a.pet_ids[0] if event == "visit" and a.pet_ids else None,
            }
        )
    return {
        "signed_in": signed_in,
        "link": {
            "ok": link_ok,
            "last_seen": None if last_ok is None else iso(last_ok),
            "error": error,
        },
        "robot": None if robot is None else _robot(robot, activities, now),
        "cats": [_cat(p, activities) for p in pets],
        "recent": recent,
    }


class CommandInvalid(ValueError):
    """A control request that does not match the table; the text is shown to people."""


MODES = ("on", "off", "auto")
WAIT_TIMES = (3, 7, 15, 25, 30)
MAX_ACTION = 32


def _whole(value: object, low: int, high: int, label: str) -> int:
    if (
        isinstance(value, bool)
        or not isinstance(value, int)
        or not low <= value <= high
    ):
        raise CommandInvalid(f"{label} must be a whole number from {low} to {high}.")
    return value


def _flag(value: object, label: str) -> bool:
    if not isinstance(value, bool):
        raise CommandInvalid(f"{label} must be true or false.")
    return value


def validate_command(action: object, value: object) -> object:
    """Check ``action`` and ``value`` exactly against the design table and return
    the value to send. Raises ``CommandInvalid``."""
    if not isinstance(action, str) or not 0 < len(action) <= MAX_ACTION:
        raise CommandInvalid("Unknown litter action.")
    if action in ("clean", "reset_drawer"):
        if value is not None:
            raise CommandInvalid("This action takes no value.")
        return None
    if action == "night_light_mode":
        if not isinstance(value, str) or value not in MODES:
            raise CommandInvalid("Night light mode must be on, off or auto.")
        return value
    if action == "night_light_brightness":
        return _whole(value, 0, 100, "Brightness")
    if action == "panel_lock":
        return _flag(value, "Panel lock")
    if action == "sleep_mode":
        return _flag(value, "Sleep mode")
    if action == "wait_time":
        if (
            isinstance(value, bool)
            or not isinstance(value, int)
            or value not in WAIT_TIMES
        ):
            raise CommandInvalid("Wait time must be 3, 7, 15, 25 or 30 minutes.")
        return value
    if action == "volume":
        return _whole(value, 0, 100, "Volume")
    raise CommandInvalid("Unknown litter action.")


__all__ = [
    "CommandInvalid",
    "STATES",
    "build_snapshot",
    "state_for",
    "validate_command",
]
