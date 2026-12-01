import json
from pathlib import Path

import pytest

from homebody import litter, litter_link
from homebody.litter import CommandInvalid
from litter_fakes import NOW, act, pet, robot, week

# Every pylitterbot LitterBoxStatus member name and the state it maps to.
STATE_TABLE = {
    "READY": "ready",
    "CLEAN_CYCLE_COMPLETE": "ready",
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
    "OFF": "unknown",
    "POWER_DOWN": "unknown",
    "POWER_UP": "unknown",
    "UNKNOWN": "unknown",
}


@pytest.mark.parametrize(("name", "state"), sorted(STATE_TABLE.items()))
def test_state_for_each_status(name, state):
    assert litter.state_for(name, "Whisker words", True) == (state, "Whisker words")


def test_state_for_offline_flag_wins_and_unmapped_is_unknown():
    assert litter.state_for("READY", "Ready", False)[0] == "offline"
    assert litter.state_for("SOMETHING_NEW", None, True) == ("unknown", "Unknown")
    assert litter.state_for(None, None, None) == ("unknown", "Unknown")


def test_state_always_in_the_fixed_set():
    assert set(STATE_TABLE.values()) <= litter.STATES


DAY = 86400
# NOW is 2026-11-25 21:14 UTC = 13:14 in Los Angeles; local midnight is 08:00 UTC.
MIDNIGHT = NOW - (13 * 3600 + 14 * 60)


def snap(**kw):
    args = dict(
        now=NOW,
        signed_in=True,
        link_ok=True,
        last_ok=NOW - 5,
        error=None,
        robot=robot(),
        pets=[pet(last=11.3)],
        activities=[],
    )
    args.update(kw)
    return litter.build_snapshot(**args)


def test_snapshot_shape_matches_the_design():
    doc = snap(
        pets=[pet(readings=[(NOW - 100, 11.2), (NOW - 50, 11.3)], last=11.3)],
        activities=[
            act("PET_VISIT", NOW - 50, ["p1"], 11.3),
            act("CYCLE_COMPLETED", NOW - 600),
        ],
    )
    assert set(doc) == {"signed_in", "link", "robot", "cats", "recent"}
    assert doc["link"] == {
        "ok": True,
        "last_seen": "2026-11-25T21:13:55Z",
        "error": None,
    }
    r = doc["robot"]
    assert set(r) == {
        "model",
        "online",
        "state",
        "state_text",
        "drawer_percent",
        "drawer_full",
        "litter_percent",
        "cat_detected",
        "last_seen",
        "last_clean",
        "cycles_today",
        "wait_minutes",
        "night_light",
        "panel_lock",
        "sleep",
        "volume",
    }
    assert r["state"] == "ready" and r["state_text"] == "Ready"
    assert r["night_light"] == {"mode": "auto", "brightness": 60}
    assert r["sleep"] == {
        "on": True,
        "start": "23:00",
        "end": "07:00",
        "varies": False,
        "toggle_ok": True,
    }
    assert r["last_clean"] == "2026-11-25T21:04:00Z"
    assert r["last_seen"] == "2026-11-25T21:13:00Z"
    assert doc["cats"][0]["weight_lb"] == 11.3
    assert doc["cats"][0]["last_visit"] == "2026-11-25T21:13:10Z"
    assert doc["cats"][0]["weights"][-1] == {"at": "2026-11-25T21:13:10Z", "lb": 11.3}


def test_robot_last_seen_is_null_when_unknown():
    assert snap(robot=robot(last_seen=None))["robot"]["last_seen"] is None


def test_snapshot_never_holds_serial_robot_name_or_secrets():
    text = json.dumps(snap())
    for word in ("serial", "LR5-", "token", "password", "Test Robot", "@"):
        assert word not in text


def test_snapshot_signed_out_and_no_robot():
    doc = snap(signed_in=False, link_ok=False, last_ok=None, robot=None, pets=[])
    assert doc["signed_in"] is False and doc["robot"] is None and doc["cats"] == []
    assert doc["link"] == {"ok": False, "last_seen": None, "error": None}


def test_volume_missing_is_null_not_zero():
    assert snap(robot=robot(volume=None))["robot"]["volume"] is None


def test_cycles_today_counts_only_local_today():
    acts = [
        act("CYCLE_COMPLETED", MIDNIGHT + 60),
        act("CYCLE_COMPLETED", MIDNIGHT + 3600),
        act("CYCLE_COMPLETED", MIDNIGHT - 60),  # yesterday
        act("CYCLE_INTERRUPTED", MIDNIGHT + 90),
    ]
    assert snap(activities=acts)["robot"]["cycles_today"] == 2
    assert snap(activities=[])["robot"]["cycles_today"] == 0


def test_cycles_today_uses_robot_timezone_and_survives_a_bad_one():
    assert (
        snap(
            robot=robot(timezone="Not/AZone"),
            activities=[act("CYCLE_COMPLETED", NOW - 10)],
        )["robot"]["cycles_today"]
        == 1
    )


def test_sleep_varies_when_days_differ_and_off_when_none_enabled():
    mixed = week()[:3] + tuple(s.__class__(s.day, True, 1320, 420) for s in week()[3:])
    assert snap(robot=robot(sleep=mixed))["robot"]["sleep"] == {
        "on": True,
        "start": None,
        "end": None,
        "varies": True,
        "toggle_ok": True,
    }
    off = snap(robot=robot(sleep=week(on=False)))["robot"]["sleep"]
    assert off["on"] is False and off["toggle_ok"] is True
    assert snap(robot=robot(sleep=()))["robot"]["sleep"] == {
        "on": None,
        "start": None,
        "end": None,
        "varies": False,
        "toggle_ok": False,
    }


def test_sleep_toggle_is_read_only_when_days_differ_in_enabled_flag():
    """Weekdays only: turning it off and on again would enable the weekend, so
    the card must show the schedule read-only."""
    weekdays = tuple(s.__class__(s.day, 1 <= s.day <= 5, 1380, 420) for s in week())
    sleep = snap(robot=robot(sleep=weekdays))["robot"]["sleep"]
    assert sleep == {
        "on": True,
        "start": "23:00",
        "end": "07:00",
        "varies": False,
        "toggle_ok": False,
    }
    assert litter_link.sleep_toggle_ok(weekdays) is False
    assert litter_link.sleep_toggle_ok(week()) is True
    assert litter_link.sleep_toggle_ok(week(on=False)) is True
    assert litter_link.sleep_toggle_ok(()) is False


def test_weights_from_history_first():
    c = snap(
        pets=[pet(readings=[(1.0, 10.0), (2.0, 10.5)], last=99.0)],
        activities=[act("PET_VISIT", NOW - 5, ["p1"], 12.0)],
    )["cats"][0]
    assert [w["lb"] for w in c["weights"]] == [10.0, 10.5]
    assert c["weight_lb"] == 10.5


def test_weights_fall_back_to_visits_then_last_reading_then_none():
    visits = [
        act("PET_VISIT", NOW - 100, ["p1"], 11.0),
        act("PET_VISIT", NOW - 10, ["p1"], 11.4),
        act("PET_VISIT", NOW - 50, ["p2"], 15.0),
    ]
    c = snap(pets=[pet(last=11.3)], activities=visits)["cats"][0]
    assert [w["lb"] for w in c["weights"]] == [11.0, 11.4]  # oldest first
    assert c["weight_lb"] == 11.4
    only_last = snap(pets=[pet(last=11.3)], activities=[])["cats"][0]
    assert only_last["weights"] == [] and only_last["weight_lb"] == 11.3
    profile_only = snap(pets=[pet(last=None)], activities=[])["cats"][0]
    assert profile_only["weights"] == [] and profile_only["weight_lb"] is None
    assert profile_only["last_visit"] is None


def test_weights_capped_at_50_and_recent_at_10():
    many = [(float(i), 10.0 + i / 100) for i in range(80)]
    assert len(snap(pets=[pet(readings=many)])["cats"][0]["weights"]) == 50
    acts = [act("CYCLE_COMPLETED", NOW - i) for i in range(30)]
    recent = snap(activities=acts)["recent"]
    assert len(recent) == 10 and recent[0]["at"] > recent[-1]["at"]  # newest first


def test_recent_maps_event_kinds():
    acts = [
        act("PET_VISIT", NOW - 1, ["p1"]),
        act("CYCLE_COMPLETED", NOW - 2),
        act("CYCLE_INTERRUPTED", NOW - 3),
        act("OVERLOADED_GLOBE", NOW - 4),
    ]
    got = [(e["event"], e["cat"]) for e in snap(activities=acts)["recent"]]
    assert got == [
        ("visit", "p1"),
        ("clean", None),
        ("interrupted", None),
        ("other", None),
    ]
    assert all(e["label"] for e in snap(activities=acts)["recent"])


def test_sample_fixture_matches_builder_shape():
    sample = json.loads(Path("tests/fixtures/litter_status_sample.json").read_text())
    assert set(sample) == {"signed_in", "link", "robot", "cats", "recent"}
    assert set(sample["robot"]) == set(snap()["robot"])


VALID = [
    ("clean", None, None),
    ("reset_drawer", None, None),
    ("night_light_mode", "on", "on"),
    ("night_light_mode", "off", "off"),
    ("night_light_mode", "auto", "auto"),
    ("night_light_brightness", 0, 0),
    ("night_light_brightness", 100, 100),
    ("panel_lock", True, True),
    ("sleep_mode", False, False),
    ("wait_time", 3, 3),
    ("wait_time", 30, 30),
    ("volume", 0, 0),
    ("volume", 100, 100),
]


@pytest.mark.parametrize(("action", "value", "out"), VALID)
def test_command_validation_accepts_the_table(action, value, out):
    assert litter.validate_command(action, value) == out


INVALID = [
    ("clean", 1),
    ("reset_drawer", "x"),
    ("nope", None),
    (None, None),
    (5, None),
    ("x" * 5000, None),
    ("night_light_mode", "ON"),
    ("night_light_mode", True),
    ("night_light_mode", None),
    ("night_light_brightness", True),
    ("night_light_brightness", -1),
    ("night_light_brightness", 101),
    ("night_light_brightness", 50.5),
    ("night_light_brightness", "50"),
    ("panel_lock", 1),
    ("panel_lock", "true"),
    ("panel_lock", None),
    ("sleep_mode", 0),
    ("wait_time", 4),
    ("wait_time", True),
    ("wait_time", "7"),
    ("volume", True),
    ("volume", 101),
    ("volume", [40]),
    ("volume", {"v": 1}),
    ("volume", float("nan")),
]


@pytest.mark.parametrize(("action", "value"), INVALID)
def test_command_validation_table(action, value):
    with pytest.raises(CommandInvalid):
        litter.validate_command(action, value)


def test_sample_fixture_is_exactly_what_the_builder_produces():
    """snaphouse byte-copies the sample, so it must not drift from the builder."""
    doc = litter.build_snapshot(
        now=NOW,
        signed_in=True,
        link_ok=True,
        last_ok=NOW - 60,
        error=None,
        robot=robot(),
        pets=[
            pet(
                "pet-1",
                "Tabby",
                [(NOW - 86400 * 2, 11.2), (NOW - 86400, 11.3), (NOW - 3000, 11.4)],
                11.4,
            ),
            pet("pet-2", "Smokey", [], 13.2),
        ],
        activities=[
            act("CYCLE_COMPLETED", NOW - 3000),
            act("PET_VISIT", NOW - 3100, ["pet-1"], 11.4),
            act("CYCLE_INTERRUPTED", NOW - 9000),
            act("CYCLE_COMPLETED", NOW - 12000),
            act("PET_VISIT", NOW - 20000, ["pet-2"], 13.2),
        ],
    )
    path = Path("tests/fixtures/litter_status_sample.json")
    assert path.read_text() == json.dumps(doc, indent=2) + "\n"
    text = path.read_text()
    for word in ("LR5-", "Test Robot", "@", "token", "serial"):
        assert word not in text
