"""Worker ref round trips over the production launcher, without a desktop bus."""

from __future__ import annotations

import os
import textwrap
import time
from pathlib import Path
from typing import TYPE_CHECKING

from kwin_mcp.core import AutomationEngine
from kwin_mcp.paste_guard_probe import measure

if TYPE_CHECKING:
    import pytest


def test_worker_query_ref_is_shared_with_text_operations(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    """A ref minted by query must resolve in both private text operations."""
    (tmp_path / "sitecustomize.py").write_text(
        textwrap.dedent(
            """
            from types import SimpleNamespace

            from kwin_mcp import accessibility, geometry
            from unit._atspi_tree import Node, _text_count, _text_slice, kwin_window

            Atspi = accessibility.Atspi

            class Entry(Node):
                def get_editable_text_iface(self):
                    return self

                def get_text_iface(self):
                    return self

            def replace(entry, text):
                entry.text = text
                return True

            entry = Entry("Fixture", "text", rect=(10, 10, 80, 20), text="before",
                          states=["editable", "enabled", "sensitive", "focused"])
            frame = Node("Fixture", "frame", rect=(0, 0, 100, 50), children=[entry])
            app = Node("Fixture app", "application", pid=1, children=[frame])
            desktop = Node("desktop", "desktop frame", children=[app])

            Atspi.get_desktop = lambda index: desktop
            Atspi.EventListener.new = lambda callback: SimpleNamespace(register=lambda event: True)
            Atspi.Text.get_character_count = _text_count
            Atspi.Text.get_text = _text_slice
            Atspi.EditableText.set_text_contents = replace
            window = kwin_window(1, "fixture-window", "Fixture", [0, 0, 100, 50], active=True)
            geometry.collect_windows = lambda *args: [window]
            geometry.paste_snapshot = lambda end: ("desk", "fixture-window", [window])
            """
        ),
        encoding="utf-8",
    )
    engine = AutomationEngine()
    bus = "unix:path=/nonexistent/kwin-mcp-worker-test"
    env = {
        "PYTHONPATH": os.pathsep.join((str(tmp_path), str(Path(__file__).resolve().parents[1]))),
        "DBUS_SESSION_BUS_ADDRESS": bus,
        "DBUS_SYSTEM_BUS_ADDRESS": bus,
    }
    monkeypatch.setattr(engine, "_session_env", lambda: env.copy())
    monkeypatch.setattr(engine, "_a11y_bus_address", lambda _env: (bus, "fixture"))
    try:
        query = engine._run_atspi("query", locator={"role": "text"}, retry=False, timeout_s=5)
        elements = engine._atspi_result(query)
        assert len(elements) == 1, query
        (element,) = elements
        assert element["window_id"] == "fixture-window"
        target = {"ref": element["ref"], "window_id": element["window_id"]}
        inspect = engine._run_atspi("edit_text", mode="inspect", retry=False, timeout_s=5, **target)
        assert engine._atspi_result(inspect) == {
            "dispatch": "inspected",
            "native": True,
            "observed": "before",
        }
        focus = engine._run_atspi("paste_focus", retry=False, timeout_s=5, insert="x", **target)
        assert engine._atspi_result(focus) == element["ref"]
        guard = engine._run_atspi(
            "paste_guard",
            retry=False,
            timeout_s=0.3,
            deadline=time.monotonic() + 0.3,
            workspace="desk",
            **target,
        )
        assert engine._atspi_result(guard) is True
        monkeypatch.setattr(
            engine,
            "_run_kwin_query",
            lambda _: {"ok": True, "result": {"active": "fixture-window", "current": "desk"}},
        )
        probe = measure(engine, 2)
        assert probe["passed"] == 2
        assert len(probe["elapsed_ms"]) == 2
        edit = engine._run_atspi(
            "edit_text",
            mode="replace",
            text="after",
            deadline=time.monotonic() + 5,
            retry=False,
            timeout_s=5,
            **target,
        )
        assert engine._atspi_result(edit) == {"dispatch": "verified", "observed": "after"}
    finally:
        engine._teardown_atspi_worker()
