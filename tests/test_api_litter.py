"""The litter endpoints: guard, origin rules, bodies, status codes, secrecy."""

from __future__ import annotations

import asyncio
import json
import logging

import pytest

from homebody import api
from homebody.litter_link import LitterError
from test_api import _http
from test_litter_commands import LEAKY, PASSWORD, AuditHarness

SIGN_IN = "/api/homebody/litter/sign-in"
SIGN_OUT = "/api/homebody/litter/sign-out"
COMMAND = "/api/homebody/litter/command"
HOME = {"x-snaphouse": "1", "x-snaphouse-origin": "home"}
EMAIL = "cf-access-authenticated-user-email"
TUNNEL = {"x-snaphouse": "1", EMAIL: "person@example.invalid"}
MEMBER = {**TUNNEL, "x-snaphouse-origin": "member"}


class Daemon:
    def __init__(self, service=None):
        self.service = service

    def publish(self):
        return {
            "version": 1,
            "litter": self.service.snapshot() if self.service else None,
        }


class Spy:
    """A LitterTarget that records what the API handed it."""

    timeout_seconds = 5.0

    def __init__(self, result=None, error=None):
        self.calls = []
        self.result, self.error = result, error

    def snapshot(self):
        return {"signed_in": True}

    def actor_tag(self, email):
        return "ab12"

    async def sign_in(self, email, password, origin):
        self.calls.append(("sign_in", email, password, origin))
        if self.error:
            raise self.error
        return self.result or {"robot": True}

    async def sign_out(self, origin):
        self.calls.append(("sign_out", origin))
        if self.error:
            raise self.error

    async def command(self, action, value, origin, actor):
        self.calls.append(("command", action, value, origin, actor))
        if self.error:
            raise self.error


def call(target, path, body, headers=HOME, method="POST"):
    raw = body if isinstance(body, bytes) else json.dumps(body).encode()
    return asyncio.run(
        api.handle_litter(target, Daemon(target), method, path, headers, raw)
    )


def test_unconfigured_module_is_404():
    assert call(None, COMMAND, {"action": "clean"})[0] == 404
    assert call(Spy(), "/api/homebody/litter/other", {})[0] == 404


@pytest.mark.parametrize("path", [SIGN_IN, SIGN_OUT, COMMAND])
def test_get_is_405_and_missing_guard_is_403(path):
    spy = Spy()
    assert call(spy, path, {}, method="GET")[0] == 405
    assert call(spy, path, {}, headers={"x-snaphouse-origin": "home"})[0] == 403
    assert call(spy, path, {}, headers={"x-snaphouse": "0"})[0] == 403
    assert spy.calls == []


def test_sign_in_passes_credentials_through_and_answers_robot_true():
    spy = Spy()
    code, doc = call(spy, SIGN_IN, {"email": "a@b.c", "password": PASSWORD})
    assert (code, doc) == (200, {"robot": True})
    assert spy.calls == [("sign_in", "a@b.c", PASSWORD, "home")]


def test_sign_in_from_the_tunnel_is_403_before_the_service_is_called():
    spy = Spy()
    code, doc = call(spy, SIGN_IN, {"email": "a@b.c", "password": "x"}, TUNNEL)
    assert code == 403 and "home Wi-Fi" in doc["error"]
    assert (
        call(spy, SIGN_IN, {"email": "a", "password": "x"}, {"x-snaphouse": "1"})[0]
        == 403
    )
    assert spy.calls == []


def test_sign_out_from_tunnel_is_403_and_from_home_answers_the_document():
    spy = Spy()
    assert call(spy, SIGN_OUT, {}, TUNNEL)[0] == 403
    assert call(spy, SIGN_OUT, b"", HOME) == (
        200,
        {"version": 1, "litter": {"signed_in": True}},
    )
    assert spy.calls == [("sign_out", "home")]


@pytest.mark.parametrize(
    "body",
    [
        b"not json",
        b"[]",
        b'"x"',
        b"null",
        b'{"email": "a", "password": "b", "x": 1}',
        b'{"email": "a"}',
        b"\xff\xfe",
    ],
)
def test_sign_in_bodies_are_400(body):
    spy = Spy(error=LitterError("Enter the Whisker email and password.", 400))
    code, doc = call(spy, SIGN_IN, body)
    assert code == 400 and "error" in doc


def test_command_home_needs_no_email_header():
    spy = Spy()
    code, doc = call(spy, COMMAND, {"action": "volume", "value": 40})
    assert code == 200 and doc["litter"] == {"signed_in": True}
    assert spy.calls == [("command", "volume", 40, "home", None)]


def test_command_without_value_passes_none():
    spy = Spy()
    call(spy, COMMAND, {"action": "clean"})
    assert spy.calls == [("command", "clean", None, "home", None)]


def test_member_command_passes_the_access_email_as_a_tag_only():
    spy = Spy()
    assert call(spy, COMMAND, {"action": "clean"}, {"x-snaphouse": "1"})[0] == 403
    assert call(spy, COMMAND, {"action": "clean"}, {**TUNNEL, EMAIL: "  "})[0] == 403
    assert spy.calls == []
    code, _ = call(spy, COMMAND, {"action": "clean"}, MEMBER)
    assert code == 200
    assert spy.calls == [("command", "clean", None, "tunnel", "ab12")]
    assert "person" not in repr(spy.calls)


def test_a_bare_tunnel_command_is_refused_and_a_member_needs_no_email():
    spy = Spy()
    assert call(spy, COMMAND, {"action": "clean"}, TUNNEL)[0] == 403
    assert spy.calls == []
    member = {"x-snaphouse": "1", "x-snaphouse-origin": "member"}
    assert call(spy, COMMAND, {"action": "clean"}, member)[0] == 200
    assert spy.calls == [("command", "clean", None, "tunnel", None)]


def test_a_member_cannot_sign_in_or_out():
    spy = Spy()
    assert call(spy, SIGN_IN, {"email": "a@b.c", "password": "x"}, MEMBER)[0] == 403
    assert call(spy, SIGN_OUT, {}, MEMBER)[0] == 403
    assert spy.calls == []


def test_forged_origin_is_the_tunnel():
    spy = Spy()
    forged = {"x-snaphouse": "1", "x-snaphouse-origin": "HOME"}
    assert call(spy, COMMAND, {"action": "clean"}, forged)[0] == 403


@pytest.mark.parametrize(
    "body", [b"nope", b"[]", b'{"action": "clean", "nonce": "x"}', b'{"value": 1}']
)
def test_command_bodies(body):
    spy = Spy(error=LitterError("Unknown litter action.", 400))
    code, _ = call(spy, COMMAND, body)
    assert code == 400


@pytest.mark.parametrize("status", [400, 401, 409, 429, 502, 504])
def test_service_errors_carry_their_status_and_reason(status):
    spy = Spy(error=LitterError("Some reason.", status))
    assert call(spy, COMMAND, {"action": "clean"}) == (
        status,
        {"error": "Some reason."},
    )


def test_command_validation_table_end_to_end(tmp_path):
    """Real service and fake link: garbage and mistyped values are 400, no call."""

    async def go():
        h = AuditHarness(tmp_path)
        async with h:
            await h.until(lambda: h.service.snapshot()["link"]["ok"])
            out = []
            for body in (
                {"action": "volume", "value": True},
                {"action": "volume", "value": "40"},
                {"action": "wait_time", "value": 4},
                {"action": "clean", "value": 1},
                {"action": ["clean"]},
                {"action": "x" * 100000},
            ):
                raw = json.dumps(body).encode()
                out.append(
                    (
                        await api.handle_litter(
                            h.service, Daemon(h.service), "POST", COMMAND, HOME, raw
                        )
                    )[0]
                )
            assert out == [400] * 6 and h.link.commands == []

    asyncio.run(go())


def test_response_and_logs_never_hold_the_password(tmp_path, caplog):
    caplog.set_level(logging.DEBUG)

    async def go():
        h = AuditHarness(tmp_path, tokens=None)
        h.link.sign_in_error = RuntimeError(f"upstream echoed {LEAKY}")
        async with h:
            body = json.dumps({"email": "a@b.c", "password": LEAKY}).encode()
            code, doc = await api.handle_litter(
                h.service, Daemon(h.service), "POST", SIGN_IN, HOME, body
            )
            assert code == 502 and LEAKY not in json.dumps(doc)
            h.link.sign_in_error = None
            code, doc = await api.handle_litter(
                h.service, Daemon(h.service), "POST", SIGN_IN, HOME, body
            )
            assert code == 401 and LEAKY not in json.dumps(doc)
        assert LEAKY not in caplog.text
        for path in tmp_path.rglob("*"):
            if path.is_file():
                assert LEAKY not in path.read_text(errors="ignore")

    asyncio.run(go())


def _raw(port, path, body, headers):
    lines = [f"POST {path} HTTP/1.1", "Host: x", f"Content-Length: {len(body)}"]
    lines += [f"{k}: {v}" for k, v in headers.items()]
    return _http(port, ("\r\n".join(lines) + "\r\n\r\n").encode() + body)


def test_server_routes_litter_paths_with_their_own_timeout_and_cap(tmp_path):
    async def go():
        h = AuditHarness(tmp_path)
        daemon = Daemon(h.service)
        async with h:
            await h.until(lambda: h.service.snapshot()["link"]["ok"])
            server = await api.start(daemon, "127.0.0.1", 0, litter=h.service)
            port = server.sockets[0].getsockname()[1]
            try:
                ok = await _raw(
                    port, COMMAND, b'{"action": "volume", "value": 10}', HOME
                )
                big = await _raw(port, COMMAND, b"x" * (70 * 1024), HOME)
                h.service.timeout_seconds = 0.3  # only the slow request needs it short
                h.link.hang_on = {"command"}
                h.service._call_timeout = 5.0
                slow = await _raw(
                    port, COMMAND, b'{"action": "volume", "value": 11}', HOME
                )
            finally:
                server.close()
                await server.wait_closed()
            return ok, big, slow

    ok, big, slow = asyncio.run(go())
    assert ok[0] == 200 and ok[1]["litter"]["signed_in"] is True
    assert big[0] == 413
    assert slow[0] == 504


def test_server_without_litter_answers_404_for_litter_paths(tmp_path):
    async def go():
        server = await api.start(Daemon(), "127.0.0.1", 0)
        port = server.sockets[0].getsockname()[1]
        try:
            return await _raw(port, COMMAND, b"{}", HOME)
        finally:
            server.close()
            await server.wait_closed()

    assert asyncio.run(go())[0] == 404
