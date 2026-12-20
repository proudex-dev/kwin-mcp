"""Read-only latency probe for the worker check between Ctrl and V."""

from __future__ import annotations

import argparse
import json
import os
import tempfile
import time
from pathlib import Path
from typing import Any

from kwin_mcp.core import AutomationEngine
from kwin_mcp.editable_text import PASTE_WALK_S
from kwin_mcp.input import _PASTE_MODIFIER_TIMEOUT
from kwin_mcp.session import LiveSession


def _arm(engine: AutomationEngine) -> tuple[str, str, str] | None:
    view = engine._run_kwin_query({"op": "window_snapshot"})["result"]
    window, workspace = view["active"], view["current"]
    if not window or not workspace:
        return None
    options: dict[str, Any] = {
        "retry": False,
        "timeout_s": PASTE_WALK_S + 1,
        "deadline": time.monotonic() + 30,
        "window_id": window,
    }
    ref = engine._atspi_result(engine._run_atspi("paste_focus", ref=None, **options))
    if not ref:
        return None
    # insert only requests a prediction and arms the one-shot check.
    armed = engine._run_atspi("paste_focus", ref=ref, insert="", **options)
    if engine._atspi_result(armed) != ref:
        return None
    return window, workspace, ref


def measure(engine: AutomationEngine, samples: int) -> dict[str, Any]:
    elapsed = []
    passed = refused = over_budget = setup_failed = 0
    for _ in range(samples):
        try:
            target = _arm(engine)
        except Exception:
            target = None
        if target is None:
            setup_failed += 1
            continue
        start = time.monotonic()
        deadline = start + _PASTE_MODIFIER_TIMEOUT
        try:
            allowed = engine._paste_guard(*target, deadline)
        except Exception:
            allowed = False
        finish = time.monotonic()
        elapsed.append(round((finish - start) * 1000, 3))
        if finish >= deadline:
            over_budget += 1
        elif allowed:
            passed += 1
        else:
            refused += 1
    return {
        "elapsed_ms": elapsed,
        "passed": passed,
        "refused": refused,
        "over_budget": over_budget,
        "setup_failed": setup_failed,
    }


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--samples", type=int, default=5)
    parser.add_argument("--delay", type=int, default=5, help="seconds before the first sample")
    args = parser.parse_args()
    if not 1 <= args.samples <= 100 or not 0 <= args.delay <= 60:
        parser.error("samples must be 1..100 and delay must be 0..60")
    bus = os.environ.get("DBUS_SESSION_BUS_ADDRESS")
    display = os.environ.get("WAYLAND_DISPLAY")
    if not bus or not display:
        print("A Wayland session and session bus are required.")
        return 2
    time.sleep(args.delay)
    # Use the session metadata only. Never enable accessibility, connect
    # to EIS, acquire an input fence or create a clipboard offer.
    with tempfile.TemporaryDirectory() as directory:
        engine = AutomationEngine()
        engine._observe = True
        engine._session = LiveSession(bus, display, Path(directory))
        try:
            result = measure(engine, args.samples)
        finally:
            engine._teardown_atspi_worker()
    print(json.dumps(result))
    return int(result["passed"] != args.samples)


if __name__ == "__main__":
    raise SystemExit(main())
