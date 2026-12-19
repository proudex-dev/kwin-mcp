"""Exercise the private gateway protocol and the actual scripts without a compositor."""

import asyncio
import json
import subprocess
import time

import pytest
from mcp.types import CallToolResult

from kwin_mcp import geometry
from kwin_mcp.server import build_server


def request():
    return dict(window_id="t", expected=["d", "p"], deadline=time.monotonic() + 8)


@pytest.mark.parametrize("cas", [True, False])
@pytest.mark.parametrize(
    ("active", "blocked", "changed"),
    [("p", False, True), ("t", False, False), ("p", True, False)],
)
def test_script_transition_requires_changed_and_observed(
    monkeypatch, cas, active, blocked, changed
):
    stub_script(monkeypatch, active, blocked)
    fields = dict(request(), expected=["d", active])
    result = (
        geometry._dispatch(dict(op="activate_cas", **fields)) if cas else geometry.activate("t")
    )
    assert isinstance(result, dict)
    assert result["transitioned"] is changed
    assert ("activated_at" in result) is changed
    if cas:
        assert result["dispatch"] == ("unconfirmed" if blocked else "confirmed")
        if not blocked:
            assert result["focus"] == ["next", "t"]


def stub_script(monkeypatch, active, blocked=False):
    def run(script, timeout, *, received_at):
        source = """
        const t={internalId:"t"}, p={internalId:"p"};
        let active = ACTIVE === "p" ? p : t;
        const workspace = {
          currentDesktop:{id:"d"}, windowList:()=>[p,t],
          get activeWindow(){return active;},
          set activeWindow(w){
            if (!BLOCKED) { active=w; this.currentDesktop.id="next"; }
          }
        };
        function callDBus(a,b,c,d,data){process.stdout.write(data);}
        """.replace("ACTIVE", json.dumps(active)).replace("BLOCKED", json.dumps(blocked))
        output = subprocess.run(
            ["node"], input=source + script, capture_output=True, text=True, check=True, timeout=3
        )
        received_at.append(time.monotonic())
        return output.stdout

    monkeypatch.setattr(geometry, "run_kwin_script", run)


@pytest.mark.parametrize("change", ["desktop", "active", "deadline", "gone"])
def test_cas_script_refuses_without_assignment(monkeypatch, change):
    stub_script(monkeypatch, "p")
    fields = request()
    if change == "deadline":
        fields["deadline"] -= 9
    elif change == "gone":
        fields["window_id"] = "gone"
    else:
        fields["expected"][int(change == "active")] = None if change == "active" else "other"
    result = geometry._dispatch(dict(op="activate_cas", **fields))
    assert isinstance(result, dict)
    assert result["dispatch"] == ("mismatch" if change in {"desktop", "active"} else "refused")
    assert "activated_at" not in result


@pytest.mark.parametrize(
    "outcome", ["confirmed", "unprepared", "mismatch", "refused", "unconfirmed", "race", "lost"]
)
def test_private_cas_brackets_only_verified_activation(monkeypatch, outcome):
    server = build_server()
    fields = request()
    steps = []

    async def inline(fn):
        return fn()

    def query(req):
        steps.append(req["op"])
        if req["op"] == "activate_cas":
            assert req == dict(op="activate_cas", **fields)
            if outcome == "lost":
                return {"ok": False}
            return {
                "ok": True,
                "result": dict(
                    dispatch="confirmed" if outcome in {"race", "unprepared"} else outcome,
                    focus=["next", "t"],
                    transitioned=True,
                    activated_at=1.0,
                ),
            }
        assert req["op"] == "window_snapshot"
        return {
            "ok": True,
            "result": dict(current="next", active="p" if outcome == "race" else "t"),
        }

    def worker(op, **kwargs):
        steps.append(op)
        assert kwargs["window_id"] == "t"
        return {"ok": True, "result": outcome != "unprepared"}

    monkeypatch.setattr("kwin_mcp.server._on_tool_thread", inline)
    monkeypatch.setattr(server.engine, "_require_control", lambda: None)
    monkeypatch.setattr(server.engine, "_run_kwin_query", query)
    monkeypatch.setattr(server.engine, "_run_atspi", worker)
    reply = asyncio.run(server.call_tool("window_focus_cas", fields))
    assert isinstance(reply, CallToolResult)
    assert steps[:2] == ["prepare_activation", "activate_cas"]
    if outcome in {"confirmed", "unprepared"}:
        expected = ["window_snapshot"]
        if outcome == "confirmed":
            expected.append("confirm_activation")
        assert steps[2:] == expected
        assert reply.structured_content == {"dispatch": "confirmed", "focus": ["next", "t"]}
    else:
        assert "confirm_activation" not in steps
        status = {"lost": "unknown", "race": "unconfirmed"}.get(outcome, outcome)
        assert reply.structured_content == {"dispatch": status}
    assert "window_focus_cas" not in {tool.name for tool in asyncio.run(server.list_tools())}


@pytest.mark.parametrize(
    "bad", [{"deadline": 0}, {"expected": ["d", False]}, {"expected": []}, {"extra": 1}]
)
def test_invalid_cas_refused_before_dispatch(bad):
    server = build_server()
    reply = asyncio.run(server.call_tool("window_focus_cas", request() | bad))
    assert isinstance(reply, CallToolResult)
    assert reply.structured_content == {"dispatch": "refused"}


@pytest.mark.parametrize("fenced", [False, True])
def test_no_session_refuses_cas_without_backend_calls(monkeypatch, fenced):
    server = build_server()
    calls = []
    monkeypatch.setattr(server.engine, "_run_atspi", lambda op, **kw: calls.append(op))
    monkeypatch.setattr(server.engine, "_run_kwin_query", lambda req: calls.append(req["op"]))
    fields = request()
    if fenced:
        fence = asyncio.run(server.call_tool("input_fence", {}))
        fields["input_fence"] = {"generation": fence.structured_content["generation"], "token": "5"}
    reply = asyncio.run(server.call_tool("window_focus_cas", fields))
    assert calls == []
    assert reply.structured_content == {"dispatch": "refused"}
