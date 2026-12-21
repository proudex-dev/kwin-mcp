"""Version 1 of the caption-free window snapshot stream. See docs/window-reader.md."""

from __future__ import annotations

import os
import sys
from contextlib import suppress
from typing import TYPE_CHECKING, Any

from kwin_mcp import geometry
from kwin_mcp.core import AutomationEngine

if TYPE_CHECKING:
    from typing import TextIO


class _Observer(AutomationEngine):
    """Private to a dedicated, single-threaded process with its own GLib context."""

    def _run_kwin_query(self, request: dict[str, object]) -> dict[str, Any]:
        self._require_session()
        if request == {"op": "outputs"}:
            # session_connect requests screen size for input. We never need it.
            return {"ok": False, "error": "Window reader has no screen size"}
        if request != {"op": "window_snapshot"}:
            raise ValueError("Unsupported window reader operation")
        return {"ok": True, "result": geometry.window_snapshot()}


def _read(engine: _Observer) -> str:
    view = engine.window_list(snapshot=True)
    ids = [window.id for window in view.windows]
    active = [window.id for window in view.windows if window.active]
    expected = [] if view.active_window_id is None else [view.active_window_id]
    if (
        view.current_desktop_id not in (view.desktop_ids or [])
        or len(set(ids)) != len(ids)
        or active != expected
    ):
        raise ValueError("Inconsistent window snapshot")
    return view.model_dump_json(exclude={"filter": True, "windows": {"__all__": {"caption"}}})


def _stream(engine: _Observer, requests: TextIO, replies: TextIO) -> None:
    while requests.readline(6) == "read\n":
        print(_read(engine), file=replies, flush=True)


def _worker() -> None:
    engine = _Observer()
    try:
        engine.session_connect(observe=True)
        _stream(engine, sys.stdin, sys.stdout)
    finally:
        engine.session_stop()


if __name__ == "__main__":
    try:
        _worker()
    except Exception:
        # Validation errors can contain private window fields.
        sys.exit(1)
    finally:
        if sys.argv[1:] == ["--remove-script-root"]:
            # Scripts and session scratch are already cleaned up. Remove the
            # empty root even if the supervisor's pidfd watcher is gone.
            with suppress(KeyError, OSError):
                os.rmdir(os.environ[geometry._SCRIPT_ROOT])
