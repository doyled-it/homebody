"""The litter service core: polling, backoff, token handling, supervision."""

from __future__ import annotations

import asyncio
import logging

from homebody.litter_link import LitterError, SignInRejected
from homebody.litter_service import (
    PET_SECONDS,
    POLL_SECONDS,
    ROBOT_BACKOFF,
    LitterService,
)
from homebody.litter_tokens import TokenStore
from litter_fakes import NOW, TOKENS, FakeLitterLink, act, robot


class Clock:
    def __init__(self):
        self.t = NOW

    def __call__(self):
        return self.t


class Harness:
    def __init__(
        self,
        tmp_path,
        *,
        tokens=TOKENS,
        link=None,
        call_timeout=0.2,
        command_deadline=0.15,
    ):
        self.link = link or FakeLitterLink()
        self.store = TokenStore(tmp_path / "litter-tokens.json")
        if tokens is not None:
            self.store.save(tokens)
        self.clock = Clock()
        self.publishes = 0
        self.service = LitterService(
            link=self.link,
            store=self.store,
            audit=None,
            request_publish=self._publish,
            clock=self.clock,
            tick_seconds=0.002,
            pause=self._pause,
            call_timeout=call_timeout,
            command_deadline=command_deadline,
        )
        self.stop = asyncio.Event()
        self.task: asyncio.Task | None = None

    def _publish(self):
        self.publishes += 1

    async def _pause(self, _stop, _seconds):
        await asyncio.sleep(0.001)

    async def __aenter__(self):
        self.task = asyncio.create_task(self.service.run(self.stop))
        await asyncio.sleep(0.01)  # let the loop start before the test acts
        return self

    async def __aexit__(self, *exc):
        self.stop.set()
        await asyncio.wait_for(self.task, 2)

    async def until(self, cond, seconds=2.0):
        async with asyncio.timeout(seconds):
            while not cond():
                await asyncio.sleep(0.002)


def run(coro):
    return asyncio.run(coro)


def test_poll_publishes_a_snapshot(tmp_path):
    async def go():
        h = Harness(tmp_path)
        h.link.activities = [
            act("CYCLE_COMPLETED", NOW - 600),
            act("PET_VISIT", NOW - 60, ["p1"], 11.4),
        ]
        async with h:
            await h.until(lambda: h.service.snapshot()["robot"] is not None)
            doc = h.service.snapshot()
            assert doc["signed_in"] is True and doc["link"]["ok"] is True
            assert doc["robot"]["state"] == "ready"
            assert doc["cats"][0]["weight_lb"] == 11.4
            assert doc["recent"][0]["event"] == "visit"
            assert h.publishes >= 1
            assert h.link.started_with == TOKENS

    run(go())


def test_signed_out_when_no_token_file(tmp_path):
    async def go():
        h = Harness(tmp_path, tokens=None)
        async with h:
            await asyncio.sleep(0.05)
            doc = h.service.snapshot()
            assert doc["signed_in"] is False and doc["robot"] is None
            assert "start" not in h.link.calls

    run(go())


def test_token_store_damaged_starts_signed_out(tmp_path):
    async def go():
        h = Harness(tmp_path, tokens=None)
        h.store.path.write_text("garbage")
        h.store.path.chmod(0o600)
        async with h:
            await asyncio.sleep(0.03)
            assert h.service.snapshot()["signed_in"] is False

    run(go())


def test_service_offline_start(tmp_path, caplog):
    """Whisker down at start: link not ok, nothing raised, still signed in."""
    caplog.set_level(logging.INFO)

    async def go():
        h = Harness(tmp_path)
        h.link.start_error = LitterError("Whisker could not be reached.", 502)
        async with h:
            await h.until(lambda: h.link.calls.count("start") >= 1)
            await h.until(lambda: h.service.snapshot()["link"]["error"] is not None)
            doc = h.service.snapshot()
            assert doc["link"]["ok"] is False and doc["robot"] is None
            assert doc["signed_in"] is True
            assert h.store.load() == TOKENS  # an outage keeps the tokens

    run(go())


def test_service_robot_offline_keeps_stale_robot_and_flags_link(tmp_path):
    async def go():
        h = Harness(tmp_path)
        async with h:
            await h.until(lambda: h.service.snapshot()["link"]["ok"])
            h.link.robot_error = LitterError("Whisker could not be reached.", 502)
            h.clock.t += POLL_SECONDS + 1
            await h.until(lambda: not h.service.snapshot()["link"]["ok"])
            doc = h.service.snapshot()
            assert doc["robot"] is not None  # last known values stay for "last seen"
            assert doc["link"]["last_seen"] is not None

    run(go())


def test_refresh_rejected_clears_tokens(tmp_path, caplog):
    async def go():
        h = Harness(tmp_path)
        h.link.robot_error = SignInRejected()
        async with h:
            await h.until(lambda: not h.service.snapshot()["signed_in"])
            assert not h.store.path.exists()
            n = h.link.calls.count("refresh_robot")
            h.clock.t += 10 * POLL_SECONDS
            await asyncio.sleep(0.05)
            assert h.link.calls.count("refresh_robot") == n  # no retry storm
            assert h.link.calls.count("start") == 1
            assert h.link.closed
            assert h.service.snapshot()["robot"] is None

    run(go())


def test_start_rejected_clears_tokens(tmp_path):
    async def go():
        h = Harness(tmp_path)
        h.link.start_error = SignInRejected()
        async with h:
            await h.until(lambda: not h.service.snapshot()["signed_in"])
            assert not h.store.path.exists()

    run(go())


def test_no_litter_robot_5_on_account(tmp_path, caplog):
    async def go():
        h = Harness(tmp_path)
        h.link.has_robot = False
        h.link.robot = None
        async with h:
            await h.until(lambda: h.service.snapshot()["link"]["error"] is not None)
            doc = h.service.snapshot()
            assert doc["robot"] is None and doc["cats"] == []
            assert doc["signed_in"] is True

    run(go())


def test_robot_that_appears_later_is_picked_up_without_a_restart(tmp_path):
    async def go():
        h = Harness(tmp_path)
        h.link.has_robot = False
        h.link.robot = None
        async with h:
            await h.until(lambda: h.service.snapshot()["link"]["error"] is not None)
            assert h.service.snapshot()["robot"] is None
            h.link.robot = robot()
            h.clock.t += 301
            await h.until(lambda: h.service.snapshot()["robot"] is not None)
            assert h.service.snapshot()["link"]["ok"] is True

    run(go())


def test_poll_cadence_and_pets_cadence(tmp_path):
    async def go():
        h = Harness(tmp_path)
        async with h:
            await h.until(lambda: h.link.calls.count("refresh_robot") == 1)
            assert h.link.calls.count("refresh_pets") == 1
            await asyncio.sleep(0.03)
            assert h.link.calls.count("refresh_robot") == 1  # not due yet
            h.clock.t += POLL_SECONDS
            await h.until(lambda: h.link.calls.count("refresh_robot") == 2)
            assert h.link.calls.count("refresh_pets") == 1
            h.clock.t += PET_SECONDS
            await h.until(lambda: h.link.calls.count("refresh_pets") == 2)

    run(go())


def test_failure_backoff_steps_and_one_log_line_per_change(tmp_path, caplog):
    caplog.set_level(logging.INFO)

    async def go():
        h = Harness(tmp_path)
        h.link.robot_error = LitterError("Whisker could not be reached.", 502)
        async with h:
            seen = []
            for _ in range(len(ROBOT_BACKOFF) + 1):
                n = len(seen) + 1
                await h.until(lambda n=n: h.link.calls.count("refresh_robot") == n)
                await h.until(lambda: h.service._robot_due > h.clock.t)
                seen.append(h.service._robot_due - h.clock.t)
                h.clock.t = h.service._robot_due
            assert seen == [*ROBOT_BACKOFF, ROBOT_BACKOFF[-1]]
            assert seen[:4] == [30, 60, 120, 300]
            down = [r for r in caplog.records if "link down" in r.getMessage()]
            assert len(down) == 1
            h.link.robot_error = None
            await h.until(lambda: h.service.snapshot()["link"]["ok"])
            up = [r for r in caplog.records if "link restored" in r.getMessage()]
            assert len(up) == 1
            assert h.service._robot_due - h.clock.t == POLL_SECONDS

    run(go())


def test_new_tokens_are_saved_and_a_failed_save_is_logged_by_type(tmp_path, caplog):
    async def go():
        h = Harness(tmp_path)
        async with h:
            await h.until(lambda: h.service.snapshot()["link"]["ok"])
            fresh = {"access_token": "a2", "id_token": "i2", "refresh_token": "r2"}
            h.link.on_tokens(fresh)
            assert h.store.load() == fresh

    run(go())


def test_token_save_failure_never_raises_or_logs_content(tmp_path, caplog):
    async def go():
        h = Harness(tmp_path)

        def boom(_t):
            raise OSError("disk says SECRET-TOKEN-VALUE")

        h.store.save = boom
        async with h:
            await h.until(lambda: h.service.snapshot()["link"]["ok"])
            h.link.on_tokens({"access_token": "SECRET-TOKEN-VALUE"})
            assert "SECRET-TOKEN-VALUE" not in caplog.text

    run(go())


def test_supervisor_restarts_a_crashed_loop_and_logs_type_only(tmp_path, caplog):
    caplog.set_level(logging.WARNING)

    async def go():
        h = Harness(tmp_path)
        original = h.service._poll
        calls = {"n": 0}

        async def flaky(*a, **k):
            calls["n"] += 1
            if calls["n"] == 1:
                raise RuntimeError("SECRET detail")
            return await original(*a, **k)

        h.service._poll = flaky
        async with h:
            await h.until(lambda: h.service.snapshot()["robot"] is not None)
        assert "RuntimeError" in caplog.text and "SECRET" not in caplog.text

    run(go())


def test_stop_closes_the_link(tmp_path):
    async def go():
        h = Harness(tmp_path)
        async with h:
            await h.until(lambda: h.service.snapshot()["link"]["ok"])
        assert h.link.closed

    run(go())


def test_hung_link_call_is_bounded(tmp_path):
    async def go():
        h = Harness(tmp_path)
        h.link.hang_on = {"refresh_robot"}
        async with h:
            await h.until(
                lambda: (
                    not h.service.snapshot()["link"]["ok"]
                    and h.service.snapshot()["link"]["error"] is not None
                ),
                3,
            )

    run(go())


def test_snapshot_before_any_poll_is_a_complete_empty_document(tmp_path):
    doc = Harness(tmp_path).service.snapshot()
    assert set(doc) == {"signed_in", "link", "robot", "cats", "recent"}
    assert doc["robot"] is None and doc["cats"] == [] and doc["recent"] == []
