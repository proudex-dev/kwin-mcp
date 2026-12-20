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
