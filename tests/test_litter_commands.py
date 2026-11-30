"""Sign-in, sign-out and commands on the service: gates, limits, audit, secrets."""

from __future__ import annotations

import asyncio
import json
import logging
import stat

import pytest

from homebody.audit import AuditLog
from homebody.litter_link import LitterError, LitterTimeout, SignInRejected
from homebody.litter_service import (
    API_CAP,
    COMMAND_CAP,
    COMMAND_DEADLINE,
    SIGNIN_CAP,
    LitterService,
)
from litter_fakes import TOKENS, robot, week
from test_litter_service import Harness

PASSWORD = "correct-horse"
LEAKY = "pw-NEVER-LOG-ME-123"


class AuditHarness(Harness):
    def __init__(self, tmp_path, **kw):
        super().__init__(tmp_path, **kw)
        self.audit = AuditLog(tmp_path, self.clock)
        self.service._audit = self.audit

    def lines(self):
        if not self.audit.path.exists():
            return []
        return [json.loads(x) for x in self.audit.path.read_text().splitlines()]


def run(coro):
    return asyncio.run(coro)


async def ready(h):
    await h.until(lambda: h.service.snapshot()["link"]["ok"])


def test_command_runs_polls_early_and_audits(tmp_path):
    async def go():
        h = AuditHarness(tmp_path)
        async with h:
            await ready(h)
            before = h.link.calls.count("refresh_robot")
            await h.service.command("volume", 55, "home", None)
            assert h.link.commands == [("volume", 55)]
            await h.until(lambda: h.link.calls.count("refresh_robot") > before)
            [line] = h.lines()
            assert (line["kind"], line["event"], line["origin"], line["result"]) == (
                "litter",
                "volume",
                "home",
                "ok",
            )
            assert line["actor"] is None

    run(go())


def test_tunnel_command_records_only_the_actor_tag(tmp_path):
    async def go():
        h = AuditHarness(tmp_path)
        async with h:
            await ready(h)
            tag = h.service.actor_tag("someone@example.invalid")
            await h.service.command("clean", None, "tunnel", tag)
            text = h.audit.path.read_text()
            assert "someone" not in text and "example" not in text
            assert h.lines()[0]["actor"] == tag and len(tag) == 4

    run(go())


@pytest.mark.parametrize(
    ("action", "value"),
    [("volume", True), ("volume", 101), ("clean", 1), ("nope", None), ("wait_time", 4)],
)
def test_invalid_command_is_400_and_never_reaches_whisker(tmp_path, action, value):
    async def go():
        h = AuditHarness(tmp_path)
        async with h:
            await ready(h)
            with pytest.raises(LitterError) as info:
                await h.service.command(action, value, "home", None)
            assert info.value.status == 400 and h.link.commands == []

    run(go())


def test_command_refused_when_signed_out_or_offline(tmp_path):
    async def go():
        h = AuditHarness(tmp_path, tokens=None)
        async with h:
            with pytest.raises(LitterError) as info:
                await h.service.command("clean", None, "home", None)
            assert info.value.status == 409
        h2 = AuditHarness(tmp_path)
        h2.link.robot = robot(online=False, status="OFFLINE", status_text="Offline")
        h2.store.save(TOKENS)
        async with h2:
            await h2.until(lambda: h2.service.snapshot()["robot"] is not None)
            with pytest.raises(LitterError) as info:
                await h2.service.command("clean", None, "home", None)
            assert info.value.status == 409 and h2.link.commands == []

    run(go())


def test_command_cap_is_shared_by_all_origins_and_slides(tmp_path):
    async def go():
        h = AuditHarness(tmp_path)
        async with h:
            await ready(h)
            for i in range(COMMAND_CAP):
                origin = "home" if i % 2 else "tunnel"
                await h.service.command("volume", i, origin, None)
            with pytest.raises(LitterError) as info:
                await h.service.command("volume", 1, "home", None)
            assert info.value.status == 429
            assert len(h.link.commands) == COMMAND_CAP
            assert h.lines()[-1]["result"] == "limited"
            h.clock.t += 61
            await h.service.command("volume", 2, "home", None)

    run(go())


def test_whisker_refusal_is_502_and_audited(tmp_path):
    async def go():
        h = AuditHarness(tmp_path)
        async with h:
            await ready(h)
            h.link.command_error = LitterError("Whisker refused that.", 502)
            with pytest.raises(LitterError) as info:
                await h.service.command("clean", None, "home", None)
            assert info.value.status == 502
            assert h.lines()[-1]["result"] == "refused"

    run(go())


def test_command_timeout_is_504_and_the_next_poll_is_pulled_forward(tmp_path):
    async def go():
        h = AuditHarness(tmp_path)
        async with h:
            await ready(h)
            h.link.command_error = LitterTimeout()
            before = h.link.calls.count("refresh_robot")
            with pytest.raises(LitterTimeout) as info:
                await h.service.command("clean", None, "home", None)
            assert info.value.status == 504
            assert h.lines()[-1]["result"] == "timeout"
            await h.until(lambda: h.link.calls.count("refresh_robot") > before)

    run(go())


def test_hung_command_is_bounded_by_the_service(tmp_path):
    async def go():
        h = AuditHarness(tmp_path)
        async with h:
            await ready(h)
            h.link.hang_on = {"command"}
            with pytest.raises(LitterTimeout):
                await h.service.command("clean", None, "home", None)

    run(go())


def test_command_with_lapsed_signin_clears_tokens(tmp_path):
    async def go():
        h = AuditHarness(tmp_path)
        async with h:
            await ready(h)
            h.link.command_error = SignInRejected()
            with pytest.raises(LitterError) as info:
                await h.service.command("clean", None, "home", None)
            assert info.value.status == 401
            assert not h.store.path.exists()
            assert h.service.snapshot()["signed_in"] is False

    run(go())


def test_sign_in_from_home_saves_tokens_0600_and_finds_the_robot(tmp_path):
    async def go():
        h = AuditHarness(tmp_path, tokens=None)
        async with h:
            result = await h.service.sign_in("a@example.invalid", PASSWORD, "home")
            assert result == {"robot": True}
            assert h.store.load() == TOKENS
            assert stat.S_IMODE(h.store.path.stat().st_mode) == 0o600
            assert h.service.snapshot()["signed_in"] is True
            await h.until(lambda: h.service.snapshot()["robot"] is not None)
            assert h.lines()[-1]["event"] == "sign_in"
            assert "example" not in h.audit.path.read_text()
            await h.until(lambda: h.link.calls.count("start") == 0)

    run(go())


def test_a_sign_in_that_fails_after_login_leaves_no_token_file(tmp_path):
    async def go():
        h = AuditHarness(tmp_path, tokens=None)
        h.link.tokens_before_error = True
        h.link.sign_in_error = LitterTimeout()
        async with h:
            with pytest.raises(LitterError):
                await h.service.sign_in("a@b.c", PASSWORD, "home")
            assert not h.store.path.exists()
            assert h.service.snapshot()["signed_in"] is False

    run(go())


def test_a_failed_re_sign_in_keeps_the_old_tokens_not_the_new_ones(tmp_path):
    async def go():
        old = {"access_token": "o1", "id_token": "o2", "refresh_token": "o3"}
        h = AuditHarness(tmp_path, tokens=old)
        async with h:
            await ready(h)
            h.link.tokens_before_error = True
            h.link.sign_in_error = LitterTimeout()
            with pytest.raises(LitterError):
                await h.service.sign_in("a@b.c", PASSWORD, "home")
            assert h.store.load() == old

    run(go())


def test_sign_in_with_no_robot_reports_false(tmp_path):
    async def go():
        h = AuditHarness(tmp_path, tokens=None)
        h.link.has_robot = False
        h.link.robot = None
        async with h:
            assert await h.service.sign_in("a@b.c", PASSWORD, "home") == {
                "robot": False
            }

    run(go())


def test_sign_in_and_sign_out_are_refused_from_the_tunnel(tmp_path):
    async def go():
        h = AuditHarness(tmp_path, tokens=None)
        async with h:
            for call in (
                h.service.sign_in("a@b.c", PASSWORD, "tunnel"),
                h.service.sign_out("tunnel"),
            ):
                with pytest.raises(LitterError) as info:
                    await call
                assert info.value.status == 403
            assert "sign_in" not in h.link.calls and not h.store.path.exists()

    run(go())


def test_wrong_password_is_401_with_the_fixed_text(tmp_path):
    async def go():
        h = AuditHarness(tmp_path, tokens=None)
        async with h:
            with pytest.raises(LitterError) as info:
                await h.service.sign_in("a@b.c", "wrong", "home")
            assert info.value.status == 401
            assert info.value.reason == "Whisker did not accept that sign-in"
            assert not h.store.path.exists()
            assert h.service.snapshot()["signed_in"] is False

    run(go())


@pytest.mark.parametrize(
    ("email", "password"),
    [
        ("", "x"),
        ("a@b.c", ""),
        (None, "x"),
        ("a@b.c", 5),
        ("a" * 300, "x"),
        ("a@b.c", "x" * 300),
    ],
)
def test_sign_in_input_is_validated(tmp_path, email, password):
    async def go():
        h = AuditHarness(tmp_path, tokens=None)
        async with h:
            with pytest.raises(LitterError) as info:
                await h.service.sign_in(email, password, "home")
            assert info.value.status == 400 and "sign_in" not in h.link.calls

    run(go())


def test_sign_in_is_rate_limited(tmp_path):
    async def go():
        h = AuditHarness(tmp_path, tokens=None)
        async with h:
            for _ in range(SIGNIN_CAP):
                with pytest.raises(LitterError) as info:
                    await h.service.sign_in("a@b.c", "wrong", "home")
                assert info.value.status == 401
            with pytest.raises(LitterError) as info:
                await h.service.sign_in("a@b.c", PASSWORD, "home")
            assert info.value.status == 429
            assert h.link.calls.count("sign_in") == SIGNIN_CAP
            h.clock.t += 601
            assert await h.service.sign_in("a@b.c", PASSWORD, "home") == {"robot": True}

    run(go())


def test_sign_out_deletes_tokens_and_closes_the_session(tmp_path):
    async def go():
        h = AuditHarness(tmp_path)
        async with h:
            await ready(h)
            await h.service.sign_out("home")
            assert not h.store.path.exists() and h.link.closed
            snap = h.service.snapshot()
            assert snap["signed_in"] is False and snap["robot"] is None
            await h.service.sign_out("home")  # idempotent
            await asyncio.sleep(0.03)
            assert h.link.calls.count("start") == 1  # no reopen without a sign-in

    run(go())


def test_the_password_reaches_no_log_file_exception_or_token_file(tmp_path, caplog):
    caplog.set_level(logging.DEBUG)

    async def go():
        h = AuditHarness(tmp_path, tokens=None)
        h.link.sign_in_error = RuntimeError(f"cognito said no to {LEAKY}")
        async with h:
            with pytest.raises(LitterError) as info:
                await h.service.sign_in("a@b.c", LEAKY, "home")
            assert LEAKY not in repr(info.value) and LEAKY not in info.value.reason
            assert info.value.__cause__ is None and info.value.__suppress_context__
            h.link.sign_in_error = SignInRejected()
            with pytest.raises(LitterError) as info2:
                await h.service.sign_in("a@b.c", LEAKY, "home")
            assert LEAKY not in repr(info2.value)
            with pytest.raises(LitterError):
                await h.service.sign_in("a@b.c", "x" * 400, "home")
        assert LEAKY not in caplog.text
        for path in tmp_path.rglob("*"):
            if path.is_file():
                assert LEAKY not in path.read_text(errors="ignore"), path
        assert LEAKY not in json.dumps(h.service.snapshot())

    run(go())


def test_sign_out_during_an_inflight_poll_sticks(tmp_path):
    """A refresh that finishes after sign-out must not rewrite the token file or
    repopulate the document."""

    async def go():
        h = AuditHarness(tmp_path, call_timeout=5.0)
        async with h:
            await ready(h)
            h.link.release = asyncio.Event()
            h.link.tokens_on_refresh = True
            h.clock.t += 31
            await h.until(lambda: h.link.calls.count("refresh_robot") == 2)
            await h.service.sign_out("home")
            assert not h.store.path.exists()
            h.link.release.set()
            await asyncio.sleep(0.05)
            assert not h.store.path.exists()
            snap = h.service.snapshot()
            assert snap["signed_in"] is False and snap["robot"] is None
            assert snap["link"]["ok"] is False and snap["cats"] == []

    run(go())


def test_sign_out_does_not_wait_for_a_hung_call(tmp_path):
    async def go():
        h = AuditHarness(tmp_path, call_timeout=0.3)
        async with h:
            await ready(h)
            h.link.hang_on = {"refresh_robot"}
            h.clock.t += 31
            await h.until(lambda: h.link.calls.count("refresh_robot") == 2)
            started = asyncio.get_running_loop().time()
            await h.service.sign_out("home")
            assert asyncio.get_running_loop().time() - started < 1.5
            assert h.service.snapshot()["signed_in"] is False

    run(go())


def test_the_commands_own_deadline_is_below_the_api_cap():
    assert COMMAND_DEADLINE < API_CAP == 25.0
    assert LitterService.__init__.__kwdefaults__["command_deadline"] == COMMAND_DEADLINE


def test_a_command_cut_off_by_the_api_cap_is_still_audited(tmp_path):
    async def go():
        h = AuditHarness(tmp_path, call_timeout=5.0, command_deadline=5.0)
        async with h:
            await ready(h)
            h.link.hang_on = {"command"}
            with pytest.raises(TimeoutError):
                async with asyncio.timeout(0.1):  # what the API's cap does
                    await h.service.command("clean", None, "tunnel", "ab12")
            line = h.lines()[-1]
            assert (line["event"], line["origin"], line["actor"], line["result"]) == (
                "clean",
                "tunnel",
                "ab12",
                "cancelled",
            )

    run(go())


def test_a_command_waiting_on_a_busy_link_times_out_inside_its_own_deadline(tmp_path):
    async def go():
        h = AuditHarness(tmp_path, call_timeout=5.0, command_deadline=0.1)
        async with h:
            await ready(h)
            h.link.release = asyncio.Event()
            h.clock.t += 31
            await h.until(
                lambda: h.link.calls.count("refresh_robot") == 2
            )  # holds the lock
            with pytest.raises(LitterTimeout) as info:
                await h.service.command("clean", None, "home", None)
            assert info.value.status == 504
            assert h.link.commands == []  # it was never sent
            assert h.lines()[-1]["result"] == "timeout"
            h.link.release.set()

    run(go())


def test_command_answers_without_waiting_for_a_full_poll(tmp_path):
    """200 follows Whisker accepting the command; the poll that shows the result
    runs right after, off the request."""

    async def go():
        h = AuditHarness(tmp_path, call_timeout=5.0)
        async with h:
            await ready(h)
            h.link.release = asyncio.Event()  # the next poll will be slow
            before = h.link.calls.count("refresh_robot")
            started = asyncio.get_running_loop().time()
            await h.service.command("volume", 30, "home", None)
            assert asyncio.get_running_loop().time() - started < 0.1
            await h.until(lambda: h.link.calls.count("refresh_robot") > before)
            h.link.release.set()
            assert h.lines()[-1]["result"] == "ok"

    run(go())


def test_sign_in_answers_without_waiting_for_a_full_poll(tmp_path):
    async def go():
        h = AuditHarness(tmp_path, tokens=None, call_timeout=5.0)
        h.link.release = asyncio.Event()
        async with h:
            started = asyncio.get_running_loop().time()
            assert await h.service.sign_in("a@b.c", PASSWORD, "home") == {"robot": True}
            assert asyncio.get_running_loop().time() - started < 0.1
            assert h.service.snapshot()["signed_in"] is True
            h.link.release.set()
            await h.until(lambda: h.service.snapshot()["robot"] is not None)

    run(go())


def _weekdays_only():
    return tuple(d.__class__(d.day, 1 <= d.day <= 5, 1380, 420) for d in week())


def test_sleep_mode_is_refused_when_days_differ_and_nothing_is_sent(tmp_path):
    async def go():
        h = AuditHarness(tmp_path)
        h.link.robot = robot(sleep=_weekdays_only())
        async with h:
            await h.until(lambda: h.service.snapshot()["robot"] is not None)
            for value in (False, True):
                with pytest.raises(LitterError) as info:
                    await h.service.command("sleep_mode", value, "home", None)
                assert info.value.status == 409
                assert "differs by day" in info.value.reason
            assert h.link.commands == []
            assert h.service.snapshot()["robot"]["sleep"]["toggle_ok"] is False

    run(go())


def test_sleep_mode_works_when_every_day_shares_the_flag(tmp_path):
    async def go():
        h = AuditHarness(tmp_path)
        async with h:
            await ready(h)
            await h.service.command("sleep_mode", False, "home", None)
            assert h.link.commands == [("sleep_mode", False)]

    run(go())


def test_other_controls_still_work_with_a_weekday_only_schedule(tmp_path):
    async def go():
        h = AuditHarness(tmp_path)
        h.link.robot = robot(sleep=_weekdays_only())
        async with h:
            await h.until(lambda: h.service.snapshot()["robot"] is not None)
            await h.service.command("volume", 10, "home", None)
            assert h.link.commands == [("volume", 10)]

    run(go())


def test_a_poll_already_running_does_not_swallow_a_requested_early_poll(tmp_path):
    """A command that lands between a poll's robot and activity calls asks for a
    poll now; the running poll finishing must not push that out 30 s."""

    async def go():
        h = AuditHarness(tmp_path, call_timeout=5.0)
        async with h:
            await ready(h)
            h.link.release_activity = asyncio.Event()
            h.clock.t += 31
            await h.until(lambda: h.link.calls.count("activity") == 2)  # mid-poll
            before = h.link.calls.count("refresh_robot")
            h.service._poll_soon(h.clock())  # what a command does after Whisker accepts
            h.link.release_activity.set()
            await h.until(lambda: h.link.calls.count("refresh_robot") > before)
            # the clock never moved: this second poll was the requested one
            assert h.link.calls.count("refresh_robot") == before + 1

    run(go())


def test_sleep_mode_with_no_schedule_says_there_is_none_to_switch(tmp_path):
    async def go():
        h = AuditHarness(tmp_path)
        h.link.robot = robot(sleep=())
        async with h:
            await h.until(lambda: h.service.snapshot()["robot"] is not None)
            with pytest.raises(LitterError) as info:
                await h.service.command("sleep_mode", True, "home", None)
            assert info.value.status == 409
            assert "no sleep schedule" in info.value.reason
            assert "differs" not in info.value.reason
            assert h.link.commands == []

    run(go())


def test_a_failed_re_sign_in_restarts_the_session_from_the_saved_tokens(tmp_path):
    """The adapter closes the live session before it signs in. If the sign-in then
    fails, the service must reopen from the saved tokens, not sit on "No
    Litter-Robot 5" until a restart."""

    async def go():
        h = AuditHarness(tmp_path)
        h.link.strict_session = True
        async with h:
            await ready(h)
            assert h.link.calls.count("start") == 1
            with pytest.raises(LitterError) as info:
                await h.service.sign_in("a@b.c", "wrong", "home")
            assert info.value.status == 401
            await h.until(lambda: h.link.calls.count("start") == 2)
            h.clock.t += 31
            await h.until(lambda: h.service.snapshot()["link"]["ok"])
            snap = h.service.snapshot()
            assert snap["signed_in"] is True and snap["robot"] is not None
            assert snap["link"]["error"] is None
            assert h.store.load() == TOKENS

    run(go())
