"""A broken litter module must never stop climate or the garage.

A real ``Daemon`` runs against the in-memory fake controller, fake probes and a
fake clock next to a real ``LitterService`` whose link is made to raise, hang or
time out. Climate and the status file must keep going.
"""

from __future__ import annotations

import ast
import asyncio
import time
from pathlib import Path

from homebody.litter_link import LitterError, LitterTimeout
from homebody.litter_service import LitterService
from homebody.litter_tokens import TokenStore
from litter_fakes import TOKENS, FakeLitterLink
from test_daemon import COMFORT, A
from test_garage_isolation import PublishingRig, tick
from test_litter_service import Clock

ROOT = Path(__file__).resolve().parent.parent


async def fast_pause(stop, seconds):
    await asyncio.sleep(0.001)


def make_service(rig, link, *, call_timeout=0.1):
    store = TokenStore(rig.tmp_path / "litter" / "litter-tokens.json")
    store.save(TOKENS)
    service = LitterService(
        link=link,
        store=store,
        audit=None,
        request_publish=rig.daemon.request_publish,
        clock=Clock(),
        tick_seconds=0.002,
        pause=fast_pause,
        call_timeout=call_timeout,
    )
    rig.daemon.attach_litter(service.snapshot)
    return service


async def settle(n=5):
    for _ in range(n):
        await asyncio.sleep(0.01)


class Raising(FakeLitterLink):
    async def start(self, tokens):
        raise RuntimeError("start failed")

    async def refresh_robot(self):
        raise RuntimeError("refresh failed")


class Hanging(FakeLitterLink):
    def __init__(self):
        super().__init__()
        self.hang_on = {"start", "refresh_robot", "refresh_pets", "activity", "command"}


class TimingOut(FakeLitterLink):
    async def refresh_robot(self):
        raise LitterTimeout()

    async def activity(self):
        raise LitterError("Whisker could not be reached.", 502)


def _drive(tmp_path, link, expect_litter):
    rig = PublishingRig(tmp_path)
    service = make_service(rig, link)
    stop = asyncio.Event()

    async def scenario():
        task = asyncio.create_task(service.run(stop))
        await settle()
        rig.wifi.home = {A.wifi_mac}
        started = time.monotonic()
        await asyncio.wait_for(tick(rig), 1.0)
        await asyncio.wait_for(tick(rig), 1.0)
        assert time.monotonic() - started < 1.0
        assert rig.setpoint() == COMFORT
        doc = rig.document()
        assert doc["occupied"] is True and doc["settings"]["comfort_f"] == 72
        expect_litter(doc["litter"])
        stop.set()
        await asyncio.wait_for(task, 3)
        assert task.exception() is None

    asyncio.run(scenario())


def test_link_raising_on_every_call_leaves_climate_ticking(tmp_path):
    def check(litter):
        assert litter["signed_in"] is True and litter["link"]["ok"] is False

    _drive(tmp_path, Raising(), check)


def test_link_that_hangs_forever_does_not_delay_a_tick(tmp_path):
    def check(litter):
        assert litter is not None and litter["robot"] is None

    _drive(tmp_path, Hanging(), check)


def test_link_timing_out_leaves_climate_ticking(tmp_path):
    def check(litter):
        assert litter["link"]["ok"] is False

    _drive(tmp_path, TimingOut(), check)


def test_snapshot_raising_publishes_litter_null_and_climate_fields(tmp_path):
    rig = PublishingRig(tmp_path)

    def boom():
        raise RuntimeError("snapshot failed")

    rig.daemon.attach_litter(boom)

    async def scenario():
        rig.wifi.home = {A.wifi_mac}
        await tick(rig)
        await tick(rig)

    asyncio.run(scenario())
    doc = rig.document()
    assert doc["litter"] is None and doc["occupied"] is True
    assert rig.setpoint() == COMFORT


def test_not_attached_means_litter_null(tmp_path):
    rig = PublishingRig(tmp_path)
    asyncio.run(tick(rig))
    assert rig.document()["litter"] is None


def test_litter_task_cancel_and_stop_are_clean(tmp_path):
    rig = PublishingRig(tmp_path)
    service = make_service(rig, FakeLitterLink())

    async def scenario():
        for how in ("stop", "cancel"):
            stop = asyncio.Event()
            task = asyncio.create_task(service.run(stop))
            await settle(3)
            if how == "stop":
                stop.set()
                await asyncio.wait_for(task, 3)
                assert task.exception() is None
            else:
                task.cancel()
                try:
                    await task
                except asyncio.CancelledError:
                    pass
            await asyncio.sleep(0)
            assert asyncio.all_tasks() - {asyncio.current_task()} == set()

    asyncio.run(scenario())


def _imports(path: Path) -> set[str]:
    found: set[str] = set()
    for node in ast.parse(path.read_text()).body:
        if isinstance(node, ast.Import):
            found.update(a.name for a in node.names)
        elif isinstance(node, ast.ImportFrom):
            module = node.module or ""
            found.add(module)
            found.update(f"{module}.{a.name}" for a in node.names)
    return found


def test_litter_code_imports_no_climate_garage_or_daemon_module_and_never_ticks():
    files = sorted((ROOT / "src/homebody").glob("litter*.py"))
    assert len(files) == 5
    forbidden = {"climate", "daemon", "audit", "status", "matter", "presence", "notify"}
    for path in files:
        imports = _imports(path)
        for name in imports:
            leaf = name.split(".")
            if leaf[0] != "homebody":
                continue
            mod = leaf[1] if len(leaf) > 1 else ""
            assert mod not in forbidden and not mod.startswith("garage"), (
                path.name,
                name,
            )
        tree = ast.parse(path.read_text())
        names = {n.attr for n in ast.walk(tree) if isinstance(n, ast.Attribute)}
        names |= {n.id for n in ast.walk(tree) if isinstance(n, ast.Name)}
        assert "tick" not in names and "climate" not in names, path.name


def _mentions_pylitterbot(path: Path) -> bool:
    """True when the file has an import statement (at any depth) of pylitterbot."""
    for node in ast.walk(ast.parse(path.read_text())):
        if isinstance(node, ast.Import) and any(
            a.name.split(".")[0] == "pylitterbot" for a in node.names
        ):
            return True
        if isinstance(node, ast.ImportFrom) and (node.module or "").split(".")[0] == (
            "pylitterbot"
        ):
            return True
    return False


def test_only_the_adapter_imports_pylitterbot():
    for path in sorted((ROOT / "src/homebody").glob("*.py")):
        assert _mentions_pylitterbot(path) == (path.name == "litter_pylitterbot.py"), (
            path.name
        )
