"""Deadlines across the gateway, worker and input device."""

from types import SimpleNamespace
from unittest.mock import Mock

import pytest

from kwin_mcp import core, geometry
from kwin_mcp import input as inputs


@pytest.mark.parametrize("end", [1, 1.0, True, False, 0])
def test_gateway_snapshot_respects_remaining_budget(monkeypatch, end):
    engine = core.AutomationEngine()
    monkeypatch.setattr(engine, "_session_env", dict)
    monkeypatch.setattr(core.time, "monotonic", lambda: 0.875)
    calls = []

    def run(*args, **kwargs):
        calls.append(kwargs["timeout"])
        return SimpleNamespace(returncode=0, stdout='{"ok":true}')

    monkeypatch.setattr(core.subprocess, "run", run)
    reply = engine._run_kwin_query({"op": "window_snapshot", "guard_deadline": end})
    valid = type(end) in (int, float) and end > 0.875
    assert reply["ok"] is valid
    assert calls == ([0.125] if valid else [])


@pytest.mark.parametrize("end", [1, 1.0, True])
def test_guard_ipc_clamps_to_absolute_deadline(monkeypatch, end):
    engine = core.AutomationEngine()
    monkeypatch.setattr(core.time, "monotonic", lambda: 0.875)
    monkeypatch.setattr(engine, "_atspi_proc", object())
    calls = []

    def exchange(proc, line, heartbeat, timeout):
        calls.append(timeout)
        return {"ok": True, "result": True}

    monkeypatch.setattr(engine, "_atspi_exchange", exchange)
    reply = engine._run_atspi("paste_guard", timeout_s=30, retry=False, deadline=end)
    assert reply["result"] is (end is not True)
    assert calls == ([] if end is True else [0.125])


def test_activation_deadline_excludes_bool(monkeypatch):
    monkeypatch.setattr(core.time, "monotonic", lambda: 2.0)
    with pytest.raises(ValueError, match="deadline"):
        geometry._dispatch({"op": "activate_cas", "deadline": True})


@pytest.mark.parametrize("deadline", [11, 11.0, 20])
def test_keyboard_replacement_wait_ends_with_guard(monkeypatch, deadline):
    clock = SimpleNamespace(now=10.875)
    monkeypatch.setattr(inputs.time, "monotonic", lambda: clock.now)
    monkeypatch.setattr(inputs.time, "sleep", lambda s: setattr(clock, "now", clock.now + s))
    client = object.__new__(inputs.EISClient)
    client._keyboard = 1
    client._disconnected = False
    client._lost_at = {}
    waits, keys = [], []

    def drain(seconds):
        if seconds:
            waits.append(seconds)
            clock.now += seconds

    def emit(device, code, state):
        keys.append((code, state))
        client._lost_at["keyboard"] = clock.now

    monkeypatch.setattr(client, "_drain_events", drain)
    monkeypatch.setattr(client, "_emit_key", emit)
    monkeypatch.setattr(client, "keyboard_key", lambda code, state: keys.append((code, state)))
    backend = object.__new__(inputs.InputBackend)
    monkeypatch.setattr(backend, "_client", client, raising=False)
    reply = backend.guarded_paste_key("ctrl+v", deadline, lambda: True, held_guard=lambda _: True)
    ctrl, _ = inputs.chord_keycodes("ctrl+v")
    assert reply["dispatch"] == "rejected"
    assert keys == [(ctrl, 1), (ctrl, 0)]
    assert waits == pytest.approx([0.115 if deadline == 11 else 0.29])


@pytest.mark.parametrize("deadline", [1, 1.0])
def test_worker_reads_one_complete_snapshot_with_remaining_budget(monkeypatch, deadline):
    import json

    from .test_kwin_script_render import _record

    calls = []
    monkeypatch.setattr(core.time, "monotonic", lambda: 0.875)

    def report(script, timeout, *, read_only):
        assert read_only
        calls.append(timeout)
        assert all(name in script for name in ("currentDesktop", "activeWindow", "windowList"))
        return json.dumps(
            {"current": "d", "active": "w", "windows": [_record("w"), _record("x", deleted=True)]}
        )

    monkeypatch.setattr(geometry, "run_kwin_script", report)
    current, active, windows = geometry.paste_snapshot(deadline)
    assert (current, active) == ("d", "w")
    assert [w["id"] for w in windows] == ["w", "x"]
    assert calls == [0.125]


def test_invalid_deadline_cannot_start_a_guard(monkeypatch):
    monkeypatch.setattr(core.time, "monotonic", lambda: 0.5)
    engine = core.AutomationEngine()
    monkeypatch.setattr(engine, "_run_atspi", lambda *a, **kw: pytest.fail("worker request"))
    assert not engine._paste_guard("target", "desk", "ref", True)


def test_invalid_deadline_cannot_load_a_script(monkeypatch):
    monkeypatch.setattr(core.time, "monotonic", lambda: 0.5)
    monkeypatch.setattr(geometry, "run_kwin_script", lambda *_: pytest.fail("script"))
    with pytest.raises(ValueError, match="deadline"):
        geometry.paste_snapshot(True)


@pytest.mark.parametrize("stage", ["offer", "chord", "device"])
def test_boolean_deadline_cannot_touch_input(monkeypatch, stage):
    monkeypatch.setattr(inputs.time, "monotonic", lambda: 0.5)
    monkeypatch.setattr(inputs, "_ClipboardHelper", lambda _: pytest.fail("helper"))
    client = object.__new__(inputs.EISClient)
    monkeypatch.setattr(client, "_drain_events", lambda _: pytest.fail("device"))
    backend = object.__new__(inputs.InputBackend)
    monkeypatch.setattr(backend, "_client", client, raising=False)
    if stage == "device":
        with pytest.raises(ValueError, match="deadline"):
            client._live_device("keyboard", deadline=True)
        return
    if stage == "offer":
        reply = backend.paste_offer("x", {}, "ctrl+v", True, lambda: True)
    else:
        reply = backend.guarded_paste_key("ctrl+v", True, lambda: True)
    assert reply["dispatch"] == "rejected"


@pytest.mark.parametrize("end", [True, float("nan"), float("inf"), -float("inf")])
def test_internal_deadline_consumers_reject_invalid_values_before_io(monkeypatch, end):
    from kwin_mcp import accessibility, clipboard

    engine = core.AutomationEngine()
    monkeypatch.setattr(engine, "_run_atspi", lambda *a, **kw: pytest.fail("worker"))
    assert not engine._prepare_activation("target", end)
    engine._confirm_activation("target", {"transitioned": True, "activated_at": 1}, end)
    with pytest.raises(TimeoutError):
        engine._atspi_read(Mock(), end, None)
    with pytest.raises(ValueError, match="deadline"):
        accessibility._WalkLimits(deadline=end)
    with pytest.raises(clipboard._AbortError, match="deadline"):
        object.__new__(clipboard._ClipboardHelper)._pump(end)
    helper = object.__new__(inputs._ClipboardHelper)
    assert not helper.send(b"", end)
    assert not helper.owns_selection(end)
    assert helper._read_line(end) is None


def test_busy_atspi_paste_guard_is_distinct_from_changed_focus(monkeypatch):
    engine = core.AutomationEngine()
    monkeypatch.setattr(core.time, "monotonic", lambda: 1.0)
    exchange = Mock(side_effect=AssertionError("worker I/O"))
    monkeypatch.setattr(engine, "_atspi_exchange", exchange)
    with engine._atspi_lock:
        assert engine._paste_guard_failure("target", "desk", "ref", 2.0) == "atspi_busy"
    exchange.assert_not_called()
