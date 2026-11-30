"""The live litter wiring in ``homebody run``, over the fake link and a real socket."""

from __future__ import annotations

import asyncio
import json

from fakes import FakeConnectionContext, FakeController
from homebody import cli, daemon
from homebody.config import Config, LitterConfig
from homebody.presence import PresenceTracker
from litter_fakes import TOKENS, FakeLitterLink
from test_cli_garage import until
from test_daemon import A, Clock, Wifi

HOME = {"X-Snaphouse": "1", "X-Snaphouse-Origin": "home"}


async def post(port, path, body, headers=HOME):
    reader, writer = await asyncio.open_connection("127.0.0.1", port)
    payload = json.dumps(body).encode()
    head = f"POST {path} HTTP/1.1\r\nHost: x\r\nContent-Length: {len(payload)}\r\n"
    head += "".join(f"{k}: {v}\r\n" for k, v in headers.items()) + "\r\n"
    writer.write(head.encode() + payload)
    await writer.drain()
    raw = await reader.read()
    writer.close()
    first, _, rest = raw.partition(b"\r\n")
    return int(first.split()[1]), json.loads(rest.partition(b"\r\n\r\n")[2])


def rig(tmp_path, **config):
    clock = Clock()
    controller = FakeController()
    controller.add_thermostat(cooling_c100=2778)
    settings = Config(
        people=(A,),
        state_dir=tmp_path / "state",
        status_dir=tmp_path / "status",
        api_port=0,
        **config,
    )

    def build_daemon(cfg, *, url=None):
        presence = PresenceTracker(
            cfg.people, wifi=Wifi(), clock=clock, away_window=cfg.away_minutes * 60.0
        )
        return daemon.Daemon(
            cfg,
            presence=presence,
            connect=lambda: FakeConnectionContext(controller),
            clock=clock,
            status_writer=daemon.status.StatusWriter(cfg.status_dir),
        )

    return settings, build_daemon


def test_homebody_run_wires_litter_through_sign_in_status_and_command(tmp_path):
    settings, build_daemon = rig(tmp_path, litter=LitterConfig())
    link = FakeLitterLink()
    document = lambda: json.loads((tmp_path / "status" / "homebody.json").read_text())  # noqa: E731

    async def scenario():
        stop = asyncio.Event()
        ready: dict = {}
        task = asyncio.create_task(
            cli._serve_async(
                settings,
                stop,
                build_daemon=build_daemon,
                litter_link_factory=lambda cfg: link,
                on_started=lambda server, service: ready.update(
                    port=server.sockets[0].getsockname()[1]
                ),
            )
        )
        await until(lambda: "port" in ready)
        port = ready["port"]
        await until(lambda: (tmp_path / "status" / "homebody.json").exists())
        assert document()["litter"]["signed_in"] is False
        code, doc = await post(
            port,
            "/api/homebody/litter/sign-in",
            {"email": "a@example.invalid", "password": "correct-horse"},
        )
        assert (code, doc) == (200, {"robot": True})
        assert (tmp_path / "state" / "litter-tokens.json").exists()
        await until(lambda: document()["litter"]["robot"] is not None)
        code, doc = await post(
            port, "/api/homebody/litter/command", {"action": "volume", "value": 20}
        )
        assert code == 200 and doc["litter"]["signed_in"] is True
        assert link.commands == [("volume", 20)]
        stop.set()
        await asyncio.wait_for(task, 5)
        assert asyncio.all_tasks() == {asyncio.current_task()}

    asyncio.run(scenario())


def test_saved_tokens_start_signed_in_after_a_restart(tmp_path):
    settings, build_daemon = rig(tmp_path, litter=LitterConfig())
    from homebody.litter_tokens import TokenStore

    TokenStore(tmp_path / "state" / "litter-tokens.json").save(TOKENS)
    link = FakeLitterLink()
    document = lambda: json.loads((tmp_path / "status" / "homebody.json").read_text())  # noqa: E731

    async def scenario():
        stop = asyncio.Event()
        task = asyncio.create_task(
            cli._serve_async(
                settings,
                stop,
                build_daemon=build_daemon,
                litter_link_factory=lambda cfg: link,
            )
        )
        await until(
            lambda: (
                (tmp_path / "status" / "homebody.json").exists()
                and (document()["litter"] or {}).get("robot") is not None
            )
        )
        assert link.started_with == TOKENS
        stop.set()
        await asyncio.wait_for(task, 5)

    asyncio.run(scenario())


def test_litter_off_by_default_and_when_disabled(tmp_path):
    for litter in (None, LitterConfig(enabled=False)):
        settings, build_daemon = rig(tmp_path / str(litter is None), litter=litter)

        async def scenario(settings=settings, build_daemon=build_daemon):
            stop = asyncio.Event()
            ready: dict = {}
            task = asyncio.create_task(
                cli._serve_async(
                    settings,
                    stop,
                    build_daemon=build_daemon,
                    on_started=lambda s, d: ready.update(
                        port=s.sockets[0].getsockname()[1]
                    ),
                )
            )
            await until(lambda: "port" in ready)
            out = settings.status_dir / "homebody.json"
            await until(out.exists)
            assert json.loads(out.read_text())["litter"] is None
            code, _ = await post(
                ready["port"], "/api/homebody/litter/command", {"action": "clean"}
            )
            assert code == 404
            stop.set()
            await asyncio.wait_for(task, 5)

        asyncio.run(scenario())
