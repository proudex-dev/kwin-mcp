"""Exercise script lifetime without a desktop bus or signalling a real process."""

import os
import subprocess
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import Mock

import dbus.bus
import dbus.service
import pytest

from kwin_mcp import core, geometry


@pytest.mark.parametrize(
    "fault", ["setup", "load", "start", "timeout", "unload", "read_unload", "both", "success"]
)
def test_script_cleanup(monkeypatch, tmp_path, fault, caplog):
    from kwin_mcp.accessibility import GLib

    context = SimpleNamespace(iteration=lambda _: False)
    monkeypatch.setattr(GLib, "MainContext", SimpleNamespace(default=lambda: context))
    clock = SimpleNamespace(now=0.0)
    monkeypatch.setattr(geometry.time, "monotonic", lambda: clock.now)
    monkeypatch.setattr(
        geometry.time, "sleep", lambda seconds: setattr(clock, "now", clock.now + seconds)
    )
    monkeypatch.setenv("KWIN_MCP_SCRIPT_ROOT", str(tmp_path))
    monkeypatch.setattr(dbus.bus, "BusConnection", Mock())
    monkeypatch.setenv("DBUS_SESSION_BUS_ADDRESS", "fixture")
    monkeypatch.setattr(dbus.service, "BusName", Mock())
    sinks = []
    monkeypatch.setattr(dbus.service.Object, "__init__", lambda self, *_: sinks.append(self))
    remove = Mock()
    monkeypatch.setattr(dbus.service.Object, "remove_from_connection", remove)
    script = Mock()
    interface = Mock(return_value=script)
    monkeypatch.setattr(dbus, "Interface", interface)
    timeouts = []

    def load(path, **kwargs):
        assert Path(path).is_relative_to(tmp_path) and Path(path).is_file()
        timeouts.append(kwargs["timeout"])
        clock.now += 0.075
        if fault == "load":
            raise TimeoutError

    def start(**kwargs):
        timeouts.append(kwargs["timeout"])
        if fault == "start":
            raise RuntimeError
        if fault != "timeout":
            sinks[0].Report("ok")

    script.loadScript.side_effect = load
    script.start.side_effect = start
    if fault == "setup":
        interface.side_effect = RuntimeError
    fallback = Mock()
    monkeypatch.setattr(geometry, "_unload_orphan", fallback)
    if fault == "both":
        fallback.side_effect = RuntimeError("private")
    if fault in {"unload", "read_unload", "both"}:
        script.unloadScript.side_effect = RuntimeError
    if fault in {"read_unload", "both"}:
        assert geometry.run_kwin_script("fixture", 0.125, read_only=True) == "ok"
        assert "unload failed" in caplog.text and "private" not in caplog.text
    elif fault == "success":
        assert geometry.run_kwin_script("fixture", 0.125) == "ok"
    else:
        with pytest.raises((TimeoutError, RuntimeError)):
            geometry.run_kwin_script("fixture", 0.125)
    assert ("possible_leftovers=1" in caplog.text) is (fault == "both")
    remove.assert_called_once()
    assert fallback.call_count == int(fault in {"unload", "read_unload", "both"})
    if fault != "setup":
        script.unloadScript.assert_called_once()
        assert script.unloadScript.call_args.args == script.loadScript.call_args.args
        assert timeouts == pytest.approx([0.125] if fault == "load" else [0.125, 0.05])
    assert clock.now <= 0.131
    assert not list(tmp_path.iterdir())


def orphan(env):
    root = Path(env["KWIN_MCP_SCRIPT_ROOT"])
    directory = root / "kwin-mcp-script-fixture"
    directory.mkdir()
    path = directory / "script.js"
    path.touch()
    return path


def test_killed_geometry_subprocess_cleanup(monkeypatch):
    engine = core.AutomationEngine()
    monkeypatch.setattr(engine, "_session_env", dict)
    unload = Mock()
    monkeypatch.setattr(geometry, "_unload_orphan", unload)
    paths = []

    def run(*args, **kwargs):
        paths.append(orphan(kwargs["env"]))
        raise subprocess.TimeoutExpired("fixture", 0.1)

    monkeypatch.setattr(core.subprocess, "run", run)
    assert not engine._run_kwin_query({"op": "window_snapshot"})["ok"]
    unload.assert_called_once_with("", paths[0])
    assert not paths[0].parent.parent.exists()


def test_worker_death_cleanup_without_another_request(monkeypatch):
    # Substitute a finite pipe for pidfd readiness on worker death.
    read, write = os.pipe()
    monkeypatch.setattr(os, "pidfd_open", lambda pid: read)
    unload = Mock(side_effect=RuntimeError)
    monkeypatch.setattr(geometry, "_unload_orphan", unload)
    env = {"DBUS_SESSION_BUS_ADDRESS": "fixture"}
    try:
        with geometry.script_owner(env) as owner:
            watcher = owner.watch(123)
            path = orphan(env)
    finally:
        os.close(write)
    watcher.join(2)
    assert not watcher.is_alive()
    unload.assert_called_once_with("fixture", path)
    assert not path.parent.parent.exists()


@pytest.mark.parametrize("timeout", [False, True])
def test_public_script_owns_worker(monkeypatch, timeout):
    from kwin_mcp import scripts

    unload = Mock()
    monkeypatch.setattr(geometry, "_unload_orphan", unload)
    monkeypatch.setenv("DBUS_SESSION_BUS_ADDRESS", "fixture")
    paths = []

    def run(command, **kwargs):
        paths.append(orphan(kwargs["env"]))
        assert kwargs["input"] == "fixture source"
        assert kwargs["timeout"] == 4
        assert kwargs["check"]
        if timeout:
            raise subprocess.TimeoutExpired(command, 4)
        return subprocess.CompletedProcess(command, 0, '"receipt"')

    monkeypatch.setattr(subprocess, "run", run)
    if timeout:
        with pytest.raises(subprocess.TimeoutExpired):
            scripts.run_script("fixture source", timeout=4)
    else:
        assert scripts.run_script("fixture source", timeout=4) == '"receipt"'
    unload.assert_called_once_with("fixture", paths[0])
    assert not paths[0].parent.parent.exists()
