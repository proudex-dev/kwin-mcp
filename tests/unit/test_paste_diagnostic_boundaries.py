"""Check paste diagnostic boundaries with a synthetic clock and keys."""

from types import SimpleNamespace
from unittest.mock import Mock

import pytest

from kwin_mcp import core
from kwin_mcp import input as inputs


@pytest.mark.parametrize("failure", [None, "before_deadline", "after_deadline", "cleanup"])
def test_chord_diagnostic_boundaries(monkeypatch, failure):
    engine = core.AutomationEngine()
    backend = object.__new__(inputs.InputBackend)
    clock = SimpleNamespace(now=10.0)
    monkeypatch.setattr(inputs.time, "monotonic", lambda: clock.now)
    monkeypatch.setattr(
        inputs.time, "sleep", lambda delay: setattr(clock, "now", clock.now + delay)
    )
    ctrl, shift, vee = inputs.chord_keycodes("ctrl+shift+v")
    presses, releases = [], []

    def emit(_, code, state):
        presses.append((code, state))
        clock.now += 0.060 if code == vee else 0.005

    def release(code, state):
        releases.append((code, state))
        clock.now += 0.025
        if failure == "cleanup" and code != ctrl:
            raise OSError("private cleanup")

    def full_check():
        clock.now += 0.080
        return True

    def held_guard(end):
        if failure in ("before_deadline", "after_deadline"):
            clock.now = end if failure == "after_deadline" else end - 0.001
            raise OSError("private guard")
        return failure != "cleanup"

    def before_v():
        clock.now += 0.020

    def offer(*_args, diagnostics, **_kwargs):
        return backend.guarded_paste_key(
            "ctrl+shift+v",
            20.0,
            full_check,
            before_paste=before_v,
            held_guard=held_guard,
            diagnostics=diagnostics,
        )

    client = SimpleNamespace(_live_device=lambda *_, **__: 1, _emit_key=emit, keyboard_key=release)
    monkeypatch.setattr(backend, "_client", client, raising=False)
    monkeypatch.setattr(engine, "_input_prologue", lambda: (Mock(paste_offer=offer), []))
    monkeypatch.setattr(engine, "_session_env", dict)
    monkeypatch.setattr(
        engine,
        "_run_kwin_query",
        lambda _: {"ok": True, "result": {"current": "desk", "active": "target"}},
    )
    monkeypatch.setattr(engine, "_run_atspi", lambda *_a, **_kw: {"result": "bound"})
    reply = engine._paste_key(
        dict(
            text="fixture", keys="ctrl+shift+v", deadline=20.0, workspace="desk", window_id="target"
        )
    )
    timings = reply["timings_ms"]
    assert timings["pre_ctrl"] == 80
    if failure is None:
        assert presses == [(ctrl, 1), (shift, 1), (vee, 1)]
        assert releases == [(vee, 0), (shift, 0), (ctrl, 0)]
        assert timings["ctrl_to_v"] == 50
    else:
        assert presses == [(ctrl, 1), (shift, 1)]
        assert releases == [(shift, 0), (ctrl, 0)]
        assert "ctrl_to_v" not in timings
        expected = {
            "before_deadline": ("rejected", "key_guard_failed"),
            "after_deadline": ("rejected", "deadline_expired"),
            "cleanup": ("unknown", "key_release"),
        }
        assert (reply["dispatch"], reply["subreason"]) == expected[failure]


@pytest.mark.parametrize("scenario", ["missing", "late_success"])
def test_paste_guard_requires_available_worker_and_timely_reply(monkeypatch, scenario):
    clock = SimpleNamespace(now=1.0)
    monkeypatch.setattr(core.time, "monotonic", lambda: clock.now)
    engine = core.AutomationEngine()

    def late_reply(*_):
        clock.now = 2.0
        return {"ok": True, "result": True}

    exchange = Mock(side_effect=late_reply)
    monkeypatch.setattr(engine, "_atspi_exchange", exchange)
    if scenario == "late_success":
        monkeypatch.setattr(engine, "_atspi_proc", object())
    reason = "window_query_failed" if scenario == "missing" else "deadline_expired"
    assert engine._paste_guard_failure("target", "desk", "ref", 2.0) == reason
    assert exchange.call_count == (0 if scenario == "missing" else 1)
