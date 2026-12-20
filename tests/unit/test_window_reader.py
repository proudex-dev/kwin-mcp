"""The persistent observer shares neither an engine nor script paths with tools."""

import io
import json
import sys
from types import SimpleNamespace

import pytest

from kwin_mcp import _window_observer as observer
from kwin_mcp import geometry
from kwin_mcp import window_reader as reader


def test_session_gate_and_protocol(monkeypatch: pytest.MonkeyPatch) -> None:
    engine = observer._Observer()
    calls = []

    def snapshot() -> dict:
        calls.append(True)
        return dict(current="a", desktops=["a"], windows=[], active=None)

    monkeypatch.setattr(geometry, "window_snapshot", snapshot)
    with pytest.raises(RuntimeError, match="No session"):
        observer._read(engine)
    engine._session = SimpleNamespace(is_running=False)
    with pytest.raises(RuntimeError, match="No session"):
        observer._read(engine)
    assert not calls
    engine._session.is_running = True
    output = io.StringIO()
    observer._stream(engine, io.StringIO("read\nread\nmove\nread\n"), output)
    assert len(calls) == 2
    assert [json.loads(line) for line in output.getvalue().splitlines()] == [
        dict(current_desktop_id="a", desktop_ids=["a"], windows=[], active_window_id=None)
    ] * 2


def test_dead_child_scripts_are_unloaded(monkeypatch: pytest.MonkeyPatch) -> None:
    unloaded = []
    monkeypatch.setattr(geometry, "_unload_orphan", lambda _, path: unloaded.append(path))

    crash = """
import os
from pathlib import Path
path = Path(os.environ["KWIN_MCP_SCRIPT_ROOT"]) / "kwin-mcp-script-test"
path.mkdir()
(path / "script.js").touch()
os._exit(3)
"""
    monkeypatch.setattr(reader, "_COMMAND", [sys.executable, "-I", "-c", crash])
    assert reader.serve() == 3
    assert len(unloaded) == 1
    assert not unloaded[0].parent.parent.exists()


@pytest.mark.parametrize("fault", [None, "duplicate", "missing_active", "wrong_desktop"])
def test_observer_contract(monkeypatch: pytest.MonkeyPatch, fault: str | None) -> None:
    from .test_kwin_script_render import _record

    calls = []

    def connect(self, *, observe):
        assert observe
        self._session = SimpleNamespace(is_running=True)

    def report(script, *, read_only):
        assert read_only
        calls.append(script)
        key = str(len(calls))
        record = _record(key, active=True, normal=True)
        return json.dumps(
            dict(
                active=None if fault == "missing_active" else key,
                desktops=["d1"],
                current="d2" if fault == "wrong_desktop" else "d1",
                windows=[record, record] if fault == "duplicate" else [record],
            )
        )

    detached = []
    output = io.StringIO()
    monkeypatch.setattr(observer._Observer, "session_connect", connect)
    monkeypatch.setattr(observer._Observer, "session_stop", lambda self: detached.append(True))
    monkeypatch.setattr(geometry, "run_kwin_script", report)
    monkeypatch.setattr(sys, "stdin", io.StringIO("read\nread\n"))
    monkeypatch.setattr(sys, "stdout", output)
    if fault:
        with pytest.raises(ValueError):
            observer._worker()
        assert not output.getvalue()
    else:
        observer._worker()
        replies = [json.loads(line) for line in output.getvalue().splitlines()]
        assert [reply["active_window_id"] for reply in replies] == ["1", "2"]
        for reply in replies:
            (window,) = reply["windows"]
            assert "caption" not in window
            assert window["id"] == reply["active_window_id"]
            assert window["app_id"] == "x11-app"
    assert detached == [True]
