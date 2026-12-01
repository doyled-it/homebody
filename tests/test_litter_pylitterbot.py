"""The pylitterbot adapter against a stubbed Account. No network."""

from __future__ import annotations

import asyncio
import logging
from datetime import UTC, datetime, time
from types import SimpleNamespace

import pytest
from pylitterbot.enums import LitterBoxStatus, NightLightMode

from homebody import litter
from homebody.litter_link import LitterError, LitterTimeout, SignInRejected
from homebody.litter_pylitterbot import PylitterbotLink

PASSWORD = "pw-NEVER-LOG-ME"
EMAIL = "someone@example.invalid"
SAVED = {"access_token": "a", "id_token": "i", "refresh_token": "r"}


def run(coro):
    return asyncio.run(coro)


class LitterRobot5:  # the adapter picks robots by class name
    def __init__(self, **over):
        self.status = LitterBoxStatus.READY
        self.status_text = "Ready"
        self.is_online = True
        self.waste_drawer_level = 71.6
        self.is_waste_drawer_full = False
        self.litter_level = 91.0
        self.cat_detect = "Clear"
        self.last_seen = datetime(2026, 11, 25, 21, 13, tzinfo=UTC)
        self.clean_cycle_wait_time_minutes = 7
        self.night_light_mode = NightLightMode.AUTO
        self.night_light_brightness = 60
        self.panel_lock_enabled = False
        self.sleep_schedule = SimpleNamespace(
            days=[
                SimpleNamespace(
                    day=SimpleNamespace(value=d),
                    is_enabled=True,
                    sleep_time=time(23, 0),
                    wake_time=time(7, 0),
                )
                for d in range(7)
            ]
        )
        self.timezone = "America/Los_Angeles"
        self._data = {
            "soundSettings": {"volume": 40},
            "litterRobotSettings": {"cycleDelay": 7},
            "nightLightSettings": {"mode": "Auto", "brightness": 60},
        }
        self.sound_volume = 40
        self.serial = "LR5-INVENTED"
        self.name = "Invented"
        self.model = "Litter-Robot 5"
        self.calls: list[tuple] = []
        self.results: dict[str, object] = {}
        self.activities = [
            {
                "type": "PET_VISIT",
                "timestamp": "2026-11-25T19:58:00Z",
                "petIds": ["p1"],
                "petWeight": 1140.0,
            },
            {"type": "CYCLE_COMPLETED", "timestamp": "2026-11-25T20:32:00Z"},
            {"type": "CYCLE_COMPLETED", "timestamp": None},
        ]
        self.__dict__.update(over)

    async def refresh(self):
        self.calls.append(("refresh",))
        if err := self.results.get("refresh"):
            raise err

    async def get_activities(self, limit=None, **_):
        self.calls.append(("get_activities", limit))
        return self.activities

    def _cmd(self, name):
        async def call(*args):
            self.calls.append((name, *args))
            result = self.results.get(name, True)
            if isinstance(result, BaseException):
                raise result
            if callable(result):
                return await result()
            return result

        return call

    def __getattr__(self, name):
        if name in {
            "start_cleaning",
            "reset_waste_drawer",
            "set_night_light_mode",
            "set_night_light_brightness",
            "set_panel_lockout",
            "set_sleep_mode",
            "set_wait_time",
            "set_volume",
        }:
            return self._cmd(name)
        raise AttributeError(name)


class Feeder:
    pass


class Pet:
    def __init__(self, pid, name, history=(), last=None, error=None):
        self.id, self.name, self.last_weight_reading = pid, name, last
        self._history, self._error = history, error

    async def fetch_weight_history(self, limit=50):
        if self._error:
            raise self._error
        return [SimpleNamespace(timestamp=t, weight=w) for t, w in self._history]


class Session:
    def __init__(self):
        self.tokens = dict(SAVED)
        self.forced = 0
        self.refresh_error = None

    async def refresh_tokens(self, ignore_unexpired=False):
        assert ignore_unexpired is True
        self.forced += 1
        if self.refresh_error:
            raise self.refresh_error


def cognito(code):
    class ClientError(Exception):
        response = {"Error": {"Code": code, "Message": "text with SECRET"}}

    return ClientError("raw")


def wrapped(cause):
    """What Account.connect raises: a login exception caused by the real error."""
    from pylitterbot.exceptions import LitterRobotLoginException

    error = LitterRobotLoginException("Unable to login")
    error.__cause__ = cause
    return error


def http(status):
    class ClientResponseError(Exception):
        pass

    error = ClientResponseError("raw")
    error.status = status
    return error


class StubAccount:
    def __init__(self, token=None, token_update_callback=None, **_):
        self.token = token
        self.callback = token_update_callback
        self.robots = [LitterRobot5()]
        self.pets = [
            Pet("p1", "Tabby", [(datetime(2026, 11, 25, tzinfo=UTC), 11.3)], 11.3)
        ]
        self.connect_error = None
        self.connected_with = None
        self.disconnected = False
        self.hang = False
        self.session = Session()

    async def connect(
        self, username=None, password=None, load_robots=False, load_pets=False, **extra
    ):
        self.connect_kwargs = extra
        self.connected_with = (username, password, load_robots, load_pets)
        if self.hang:
            await asyncio.Event().wait()
        if self.connect_error:
            raise self.connect_error
        if self.callback:
            self.callback(dict(SAVED))

    async def load_robots(self, **extra):
        self.load_robots_calls = [*getattr(self, "load_robots_calls", []), extra]
        if getattr(self, "robots_after", None) is not None:
            self.robots = self.robots_after

    async def load_pets(self):
        pass

    async def disconnect(self):
        self.disconnected = True


def link(account=None, timeout=0.2):
    acct = account or StubAccount()
    made = []

    def factory(token, token_update_callback):
        acct.token, acct.callback = token, token_update_callback
        made.append(acct)
        return acct

    return PylitterbotLink(account_factory=factory, timeout=timeout), acct


def test_only_litter_robot_5_is_fetched():
    from pylitterbot.robot.litterrobot5 import LitterRobot5 as Real

    lk, acct = link()
    run(lk.start(SAVED))
    assert acct.connect_kwargs["robot_types"] == [Real]
    run(lk.sign_in(EMAIL, PASSWORD))
    assert acct.connect_kwargs["robot_types"] == [Real]


def test_library_loggers_never_reach_the_log(caplog):
    """pylitterbot logs raw URLs, serials and error text at ERROR. None of it may
    reach our log, on a refused command or a failed sign-in."""
    caplog.set_level(logging.DEBUG)
    noisy = "https://whisker.invalid/robots/SERIAL-1234/commands"

    async def refuse():
        logging.getLogger("pylitterbot.robot.litterrobot5").error(
            "Command %s failed: %s", "x", noisy
        )
        logging.getLogger("botocore.credentials").warning("cred %s", noisy)
        return False

    lk, acct = link()
    acct.robots[0].results["start_cleaning"] = refuse
    run(lk.start(SAVED))
    with pytest.raises(LitterError):
        run(lk.command("clean", None))

    class Loud(Exception):
        pass

    async def failing_connect(**_):
        logging.getLogger("pylitterbot.account").error("Unable to login: %s", noisy)
        logging.getLogger("pycognito").error("bad: %s", noisy)
        raise Loud(noisy)

    acct.connect = failing_connect
    with pytest.raises(LitterError):
        run(lk.sign_in(EMAIL, PASSWORD))
    assert "SERIAL-1234" not in caplog.text and "whisker.invalid" not in caplog.text


def test_start_loads_robot_and_reports_it():
    lk, acct = link()
    assert run(lk.start(SAVED)) is True
    assert acct.token == SAVED
    assert acct.connected_with[2:] == (True, False)  # pets load on their own call


def test_start_false_when_no_litter_robot_5(caplog):
    lk, acct = link()
    acct.robots = [Feeder(), Feeder()]
    assert run(lk.start(SAVED)) is False
    assert run(lk.refresh_robot()) is None


def test_missing_robot_is_looked_for_again_on_the_next_polls():
    """One failed fetch at start must not stick as "no robot" until a restart."""
    lk, acct = link()
    acct.robots = []
    assert run(lk.start(SAVED)) is False
    assert run(lk.refresh_robot()) is None  # still none: asked again, no crash
    assert len(acct.load_robots_calls) == 1
    assert acct.load_robots_calls[0]["robot_types"]
    acct.robots_after = [LitterRobot5()]
    read = run(lk.refresh_robot())
    assert read is not None and read.status == "READY"
    assert lk.has_robot is True
    n = len(acct.load_robots_calls)
    run(lk.refresh_robot())
    assert len(acct.load_robots_calls) == n  # found: no more reloading


def test_start_picks_first_lr5_and_logs_when_several(caplog):
    caplog.set_level(logging.INFO)
    lk, acct = link()
    second = LitterRobot5(volume=1)
    acct.robots = [Feeder(), LitterRobot5(), second]
    assert run(lk.start(SAVED)) is True
    assert "more than one" in caplog.text
    assert run(lk.refresh_robot()) is not None


def test_sign_in_returns_tokens_without_firing_the_hook_then_refreshes_do():
    lk, acct = link()
    got = []
    lk.on_tokens = got.append
    tokens = run(lk.sign_in(EMAIL, PASSWORD))
    assert tokens == SAVED and got == []  # the service saves what sign_in returns
    assert acct.connected_with == (EMAIL, PASSWORD, True, False)
    acct.callback(dict(SAVED))  # a later refresh
    assert got == [SAVED]


def test_a_sign_in_that_fails_after_the_login_step_fires_no_hook():
    lk, acct = link()
    got = []
    lk.on_tokens = got.append

    async def login_then_fail(**_):
        acct.callback(dict(SAVED))  # the library fires on login, before robots load
        raise RuntimeError("robots timed out")

    acct.connect = login_then_fail
    with pytest.raises(LitterError):
        run(lk.sign_in(EMAIL, PASSWORD))
    assert got == []


def test_a_closed_session_cannot_save_tokens_late():
    lk, acct = link()
    got = []
    lk.on_tokens = got.append
    run(lk.start(SAVED))
    got.clear()  # start itself refreshes tokens, which is fine
    stale = acct.callback
    run(lk.close())
    stale(dict(SAVED))  # an in-flight refresh finishing after sign-out
    assert got == []


def test_sign_in_rejected_has_no_credentials_in_it(caplog):
    caplog.set_level(logging.DEBUG)
    lk, acct = link()
    acct.connect_error = RuntimeError(f"bad login {PASSWORD} {EMAIL}")
    with pytest.raises(LitterError) as info:
        run(lk.sign_in(EMAIL, PASSWORD))
    assert PASSWORD not in repr(info.value) and EMAIL not in repr(info.value)
    assert PASSWORD not in caplog.text and EMAIL not in caplog.text
    assert info.value.__cause__ is None and info.value.__suppress_context__


def test_sign_in_auth_failure_is_401():
    lk, acct = link()
    acct.connect_error = cognito("NotAuthorizedException")
    with pytest.raises(SignInRejected) as info:
        run(lk.sign_in(EMAIL, PASSWORD))
    assert info.value.status == 401


def test_cognito_not_authorized_is_a_rejection():
    class ClientError(Exception):
        response = {"Error": {"Code": "NotAuthorizedException"}}

    lk, acct = link()
    acct.connect_error = ClientError("x")
    with pytest.raises(SignInRejected):
        run(lk.start(SAVED))


@pytest.mark.parametrize("status", [401, 403])
def test_robot_api_auth_error_forces_one_refresh_then_succeeds(status):
    lk, acct = link()
    run(lk.start(SAVED))
    robot_ = acct.robots[0]
    errors = [wrapped(http(status))]
    real = robot_.refresh

    async def flaky():
        if errors:
            raise errors.pop()
        await real()

    robot_.refresh = flaky
    assert run(lk.refresh_robot()) is not None
    assert acct.session.forced == 1


@pytest.mark.parametrize("status", [401, 403])
def test_robot_api_auth_error_that_persists_after_a_refresh_rejects(status):
    lk, acct = link()
    run(lk.start(SAVED))

    async def always():
        raise http(status)

    acct.robots[0].refresh = always
    with pytest.raises(SignInRejected):
        run(lk.refresh_robot())
    assert acct.session.forced == 1


def test_forced_refresh_rejected_by_cognito_rejects():
    lk, acct = link()
    run(lk.start(SAVED))
    acct.session.refresh_error = cognito("NotAuthorizedException")

    async def denied():
        raise http(401)

    acct.robots[0].refresh = denied
    with pytest.raises(SignInRejected):
        run(lk.refresh_robot())


def test_forced_refresh_failing_for_another_reason_keeps_the_tokens():
    lk, acct = link()
    run(lk.start(SAVED))
    acct.session.refresh_error = cognito("InternalErrorException")

    async def denied():
        raise http(401)

    acct.robots[0].refresh = denied
    with pytest.raises(LitterError) as info:
        run(lk.refresh_robot())
    assert not isinstance(info.value, SignInRejected)


def test_start_with_a_401_from_the_robot_api_gets_one_retry():
    lk, acct = link()
    real = acct.connect
    calls = []

    async def connect(**kw):
        calls.append(1)
        if len(calls) == 1:
            raise wrapped(http(401))
        await real(**kw)

    acct.connect = connect
    assert run(lk.start(SAVED)) is True
    assert acct.session.forced == 1 and len(calls) == 2


def test_other_errors_are_a_502_that_keeps_tokens():
    lk, acct = link()
    run(lk.start(SAVED))

    async def boom():
        raise RuntimeError("anything else")

    acct.robots[0].refresh = boom
    with pytest.raises(LitterError) as info:
        run(lk.refresh_robot())
    assert not isinstance(info.value, SignInRejected) and info.value.status == 502
    assert acct.session.forced == 0


@pytest.mark.parametrize("status", [401, 403])
def test_an_auth_status_from_the_pets_call_is_a_soft_failure(status, caplog):
    """The pet-profile host is another service. Keep the old pets, never reject,
    never force a token refresh, and log the type once."""
    caplog.set_level(logging.INFO)
    lk, acct = link()
    run(lk.start(SAVED))
    first = run(lk.refresh_pets())
    assert [p.id for p in first] == ["p1"]

    async def denied():
        raise wrapped(http(status))

    acct.load_pets = denied
    for _ in range(3):
        assert [p.id for p in run(lk.refresh_pets())] == ["p1"]
    assert acct.session.forced == 0
    assert sum("pets unavailable" in r.getMessage() for r in caplog.records) == 1


@pytest.mark.parametrize("status", [401, 403])
def test_an_auth_status_from_the_activity_call_is_a_soft_failure(status):
    lk, acct = link()
    run(lk.start(SAVED))
    first = run(lk.activity())
    assert first

    async def denied(limit=None, **_):
        raise http(status)

    acct.robots[0].get_activities = denied
    assert run(lk.activity()) == first
    assert acct.session.forced == 0


def test_refresh_robot_maps_every_field():
    lk, _ = link()
    run(lk.start(SAVED))
    r = run(lk.refresh_robot())
    assert (r.status, r.status_text, r.online) == ("READY", "Ready", True)
    assert (r.drawer_percent, r.litter_percent, r.drawer_full) == (72, 91, False)
    assert r.cat_detected is False and r.wait_minutes == 7
    assert (r.night_light_mode, r.night_light_brightness) == ("auto", 60)
    assert r.panel_lock is False and r.volume == 40
    assert r.last_seen == datetime(2026, 11, 25, 21, 13, tzinfo=UTC).timestamp()
    assert len(r.sleep) == 7 and (r.sleep[0].start_minute, r.sleep[0].end_minute) == (
        1380,
        420,
    )
    assert "serial" not in repr(r).lower() and "Invented" not in repr(r)


def test_last_seen_falls_back_to_is_online_updated_at():
    lk, acct = link()
    run(lk.start(SAVED))
    bot = acct.robots[0]
    bot.last_seen = None
    bot._state = {"isOnlineUpdatedAt": "2026-11-25T21:10:00Z"}
    r = run(lk.refresh_robot())
    assert r.last_seen == datetime(2026, 11, 25, 21, 10, tzinfo=UTC).timestamp()


def test_last_seen_is_none_when_neither_stamp_exists():
    lk, acct = link()
    run(lk.start(SAVED))
    bot = acct.robots[0]
    bot.last_seen = None
    bot._state = {}
    assert run(lk.refresh_robot()).last_seen is None


def test_volume_is_none_when_sound_settings_missing():
    lk, acct = link()
    acct.robots = [LitterRobot5(_data={}, sound_volume=0)]
    run(lk.start(SAVED))
    assert run(lk.refresh_robot()).volume is None


def test_missing_settings_blocks_read_as_null_not_defaults():
    lk, acct = link()
    # pylitterbot answers 7 and 0 when these blocks are missing; we send null.
    acct.robots = [
        LitterRobot5(
            _data={},
            clean_cycle_wait_time_minutes=7,
            night_light_brightness=0,
            night_light_mode=None,
            sound_volume=0,
        )
    ]
    run(lk.start(SAVED))
    r = run(lk.refresh_robot())
    assert r.wait_minutes is None and r.night_light_brightness is None
    assert r.night_light_mode is None and r.volume is None


def test_offline_robot_reads_offline():
    lk, acct = link()
    acct.robots = [
        LitterRobot5(
            is_online=False,
            status=LitterBoxStatus.OFFLINE,
            status_text="Offline",
            cat_detect="",
        )
    ]
    run(lk.start(SAVED))
    r = run(lk.refresh_robot())
    assert r.online is False and r.status == "OFFLINE"
    doc = litter.build_snapshot(
        now=1.0,
        signed_in=True,
        link_ok=True,
        last_ok=1.0,
        error=None,
        robot=r,
        pets=[],
        activities=[],
    )
    assert doc["robot"]["state"] == "offline"


def test_every_pylitterbot_status_is_mapped_or_deliberately_unknown():
    from homebody.litter import _STATE_OF

    names = {s.name for s in LitterBoxStatus}
    assert set(_STATE_OF) <= names
    assert names - set(_STATE_OF) == {"OFF", "POWER_DOWN", "POWER_UP", "UNKNOWN"}


def test_refresh_pets_prefers_history_and_survives_a_failing_pet():
    lk, acct = link()
    acct.pets = [
        Pet("p1", "Tabby", [(datetime(2026, 11, 25, tzinfo=UTC), 11.3)], 11.3),
        Pet("p2", "Smokey", error=RuntimeError("NoReadingsError"), last=13.2),
    ]
    run(lk.start(SAVED))
    pets = run(lk.refresh_pets())
    assert [p.id for p in pets] == ["p1", "p2"]
    assert pets[0].readings[0].lb == 11.3
    assert pets[1].readings == () and pets[1].last_reading_lb == 13.2


def test_activity_parses_visits_cleans_and_skips_undated():
    lk, _ = link()
    run(lk.start(SAVED))
    acts = run(lk.activity())
    assert [a.kind for a in acts] == ["PET_VISIT", "CYCLE_COMPLETED"]
    assert acts[0].weight_lb == 11.4 and acts[0].pet_ids == ("p1",)
    assert acts[1].weight_lb is None


COMMANDS = [
    ("clean", None, ("start_cleaning",)),
    ("reset_drawer", None, ("reset_waste_drawer",)),
    ("night_light_mode", "off", ("set_night_light_mode", NightLightMode.OFF)),
    ("night_light_mode", "auto", ("set_night_light_mode", NightLightMode.AUTO)),
    ("night_light_brightness", 30, ("set_night_light_brightness", 30)),
    ("panel_lock", True, ("set_panel_lockout", True)),
    ("sleep_mode", False, ("set_sleep_mode", False)),
    ("wait_time", 15, ("set_wait_time", 15)),
    ("volume", 55, ("set_volume", 55)),
]


@pytest.mark.parametrize(("name", "value", "call"), COMMANDS)
def test_command_calls_the_right_method(name, value, call):
    lk, acct = link()
    run(lk.start(SAVED))
    run(lk.command(name, value))
    assert acct.robots[0].calls[-1] == call


def _days(flags):
    return SimpleNamespace(
        days=[
            SimpleNamespace(
                day=SimpleNamespace(value=d),
                is_enabled=on,
                sleep_time=time(23, 0),
                wake_time=time(7, 0),
            )
            for d, on in enumerate(flags)
        ]
    )


@pytest.mark.parametrize(
    "flags", [[False, True, True, True, True, True, False], [True] * 6]
)
def test_sleep_mode_is_refused_unless_all_seven_days_share_a_flag(flags):
    """pylitterbot sets every day to the value; that would rewrite the schedule."""
    lk, acct = link()
    acct.robots[0].sleep_schedule = _days(flags)
    run(lk.start(SAVED))
    with pytest.raises(LitterError) as info:
        run(lk.command("sleep_mode", True))
    assert info.value.status == 409 and "differs by day" in info.value.reason
    assert ("set_sleep_mode", True) not in acct.robots[0].calls


def test_sleep_mode_with_no_schedule_says_there_is_none_to_switch():
    lk, acct = link()
    acct.robots[0].sleep_schedule = None
    run(lk.start(SAVED))
    with pytest.raises(LitterError) as info:
        run(lk.command("sleep_mode", True))
    assert info.value.status == 409
    assert "no sleep schedule" in info.value.reason
    assert "differs" not in info.value.reason
    assert ("set_sleep_mode", True) not in acct.robots[0].calls


@pytest.mark.parametrize("flags", [[True] * 7, [False] * 7])
def test_sleep_mode_is_sent_when_the_days_agree(flags):
    lk, acct = link()
    acct.robots[0].sleep_schedule = _days(flags)
    run(lk.start(SAVED))
    run(lk.command("sleep_mode", not flags[0]))
    assert acct.robots[0].calls[-1] == ("set_sleep_mode", not flags[0])


def test_command_false_is_a_refusal_502():
    lk, acct = link()
    acct.robots[0].results["set_volume"] = False
    run(lk.start(SAVED))
    with pytest.raises(LitterError) as info:
        run(lk.command("volume", 5))
    assert (info.value.status, info.value.reason) == (502, "Whisker refused that.")
    assert not isinstance(info.value, LitterTimeout)


def test_command_timeout_is_504():
    lk, acct = link(timeout=0.05)

    async def hang():
        await asyncio.Event().wait()

    acct.robots[0].results["start_cleaning"] = hang
    run(lk.start(SAVED))
    with pytest.raises(LitterTimeout) as info:
        run(lk.command("clean", None))
    assert info.value.status == 504


def test_start_timeout_is_a_litter_timeout():
    lk, acct = link(timeout=0.05)
    acct.hang = True
    with pytest.raises(LitterTimeout):
        run(lk.start(SAVED))


def test_unknown_command_and_exceptions_become_litter_errors_without_text():
    lk, acct = link()
    acct.robots[0].results["set_volume"] = ValueError(f"boom {PASSWORD}")
    run(lk.start(SAVED))
    with pytest.raises(LitterError) as info:
        run(lk.command("volume", 5))
    assert PASSWORD not in repr(info.value)
    with pytest.raises(LitterError):
        run(lk.command("nope", None))


def test_close_disconnects():
    lk, acct = link()
    run(lk.start(SAVED))
    run(lk.close())
    assert acct.disconnected
    run(lk.close())  # idempotent, never raises
