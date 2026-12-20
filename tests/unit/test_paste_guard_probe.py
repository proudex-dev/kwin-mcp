"""Time the guard only, without a clipboard helper or an input backend."""

import json
from types import SimpleNamespace

import pytest

from kwin_mcp import core


@pytest.mark.parametrize("outcome", ["ok", "slow", "changed", "unbound", "error"])
def test_read_only_probe(monkeypatch, outcome):
    from kwin_mcp.paste_guard_probe import measure

    engine = core.AutomationEngine()
    clock = SimpleNamespace(now=10.0)
    monkeypatch.setattr(core.time, "monotonic", lambda: clock.now)
    calls = []
    target = {"active": "private-window", "current": "private-desktop"}

    def snapshot(request):
        assert request["op"] == "window_snapshot"
        return {"ok": True, "result": target}

    def exchange(op, **kwargs):
        calls.append((op, kwargs))
        if op == "paste_focus":
            clock.now += 2
            return {"result": None if outcome == "unbound" else "private-ref"}
        clock.now += 0.301 if outcome == "slow" else 0.025
        if outcome == "error":
            raise RuntimeError("private-error")
        return {"result": outcome != "changed"}

    monkeypatch.setattr(engine, "_run_kwin_query", snapshot)
    monkeypatch.setattr(engine, "_run_atspi", exchange)
    monkeypatch.setattr(engine, "_input_prologue", lambda: pytest.fail("input"))
    monkeypatch.setattr(engine, "_paste_key", lambda *_: pytest.fail("paste"))
    result = measure(engine, 1)
    assert "private" not in json.dumps(result)
    if outcome == "unbound":
        assert result["setup_failed"] == 1 and not result["elapsed_ms"]
        return
    assert [op for op, _ in calls] == ["paste_focus", "paste_focus", "paste_guard"]
    assert "insert" in calls[1][1]
    guard = calls[-1][1]
    assert guard["workspace"] == target["current"] and guard["ref"] == "private-ref"
    assert guard["deadline"] == pytest.approx(14.300)
    assert result["elapsed_ms"] == [301.0 if outcome == "slow" else 25.0]
    assert result["passed"] == int(outcome == "ok")
    assert result["over_budget"] == int(outcome == "slow")
    assert result["refused"] == int(outcome in ("changed", "error"))
