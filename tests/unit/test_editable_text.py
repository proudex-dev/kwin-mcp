import asyncio
import threading
import time
from types import SimpleNamespace

import pytest
from mcp.types import CallToolResult

from kwin_mcp import accessibility
from kwin_mcp import input as inputs
from kwin_mcp.core import AutomationEngine
from kwin_mcp.editable_text import edit
from kwin_mcp.server import build_server


class Entry:
    def __init__(self):
        self.value = "a|b"
        self.writes = []

    def get_editable_text_iface(self):
        return self

    def get_text_iface(self):
        return self

    def get_character_count(self):
        return len(self.value)

    def get_text(self, start, end):
        return self.value[start:end]

    def get_n_selections(self):
        return 0

    def get_caret_offset(self):
        return 1

    def insert_text(self, position, value, length):
        assert len(value.encode()) == length
        self.writes.append(value)
        self.value = self.value[:position] + value + self.value[position:]
        return True

    def set_text_contents(self, value):
        self.writes.append(value)
        self.value = value
        return True


@pytest.fixture
def field(monkeypatch):
    entry = Entry()
    info = SimpleNamespace(
        window_id="exact", role="text", states=["enabled", "sensitive", "editable"]
    )
    result = SimpleNamespace(entry=SimpleNamespace(accessible=entry), info=info)
    monkeypatch.setattr(accessibility, "_resolve_refs", lambda refs, *, read_text: [result])
    monkeypatch.setattr(accessibility, "Atspi", SimpleNamespace(Text=Entry, EditableText=Entry))
    return entry, info


def fields(mode, text="", **overrides):
    return {
        "mode": mode,
        "text": text,
        "ref": "e1.1",
        "window_id": "exact",
        "deadline": time.monotonic() + 5,
        **overrides,
    }


def test_unicode_multiline_native_insert_and_empty_replace(field):
    entry, _ = field
    text = "\u4e2d\u6587\n$;"
    assert edit(fields("insert", text)) == {"dispatch": "verified", "observed": "a" + text + "|b"}
    assert edit(fields("replace")) == {"dispatch": "verified", "observed": ""}
    assert entry.writes == [text, ""]


@pytest.mark.parametrize(
    ("states", "allowed"),
    [
        (["editable", "sensitive"], True),
        (["editable", "enabled"], True),
        (["editable"], False),
        (["editable", "sensitive", "read-only"], False),
        (["enabled", "sensitive"], False),
    ],
)
def test_native_text_availability(field, states, allowed):
    entry, info = field
    info.states = states
    assert edit(fields("inspect"))["dispatch"] == ("inspected" if allowed else "rejected")
    assert edit(fields("replace", "fixture"))["dispatch"] == ("verified" if allowed else "rejected")
    assert entry.writes == (["fixture"] if allowed else [])


def test_window_focus_and_deadline_refuse_before_editing(field):
    entry, _ = field
    assert edit(fields("replace", "fixture", window_id="other"))["reason"] == "element_unmapped"
    assert edit(fields("replace", "fixture", deadline=0))["reason"] == "deadline_expired"
    assert edit(fields("inspect", focused=True))["reason"] == "element_not_focused"
    assert entry.writes == []


def test_password_has_no_readback_and_failure_has_no_exception_text(field, monkeypatch):
    _, info = field
    info.role = "password text"
    monkeypatch.setattr(Entry, "get_character_count", lambda _self: pytest.fail("read password"))
    assert edit(fields("replace", "fixture")) == {
        "dispatch": "dispatched_unverified",
        "observed": None,
    }

    def fail(_self, value):
        raise RuntimeError(value)

    monkeypatch.setattr(Entry, "set_text_contents", fail)
    assert edit(fields("replace", "fixture")) == {"dispatch": "unknown"}


def test_gateway_extension_routes_structured_result_without_publishing_tool(monkeypatch):
    server = build_server()

    async def inline(fn):
        return fn()

    monkeypatch.setattr("kwin_mcp.server._on_tool_thread", inline)
    monkeypatch.setattr(
        server.engine,
        "_element_text",
        lambda args: {"dispatch": "verified", "observed": args["text"]},
    )
    result = asyncio.run(server.call_tool("element_text", fields("replace", "fixture")))
    assert result.structured_content == {"dispatch": "verified", "observed": "fixture"}
    assert result.content[0].text == "verified"
    tools = asyncio.run(server.list_tools())
    assert "element_text" not in {tool.name for tool in tools}


@pytest.mark.parametrize("disturbance", ["none", "window", "deadline", "field"])
def test_paste_key_checks_actual_focus_and_deadline(monkeypatch, disturbance):
    engine = AutomationEngine()
    keys = []
    now = 100.0
    first_focus = True

    def sleep(seconds):
        nonlocal now
        now += seconds

    def focus(op, **fields):
        nonlocal first_focus
        if op == "paste_guard":
            assert 0 < fields["timeout_s"] <= 0.300 and not fields["retry"]
            return {"result": True}
        if disturbance == "none":
            assert fields["timeout_s"] > 8 and not fields["retry"]
        assert op == "paste_focus" and fields["window_id"] == "exact" and fields["ref"] == "e1.1"
        result = "e1.1" if first_focus or disturbance != "field" else None
        first_focus = False
        return {"result": result}

    monkeypatch.setattr(inputs.time, "monotonic", lambda: now)
    monkeypatch.setattr(inputs.time, "sleep", sleep)
    inp = object.__new__(inputs.InputBackend)
    inp._client = SimpleNamespace(
        _live_device=lambda _role, **kwargs: 1,
        _emit_key=lambda _device, code, state: keys.append((code, state)),
        keyboard_key=lambda code, state: keys.append((code, state)),
    )
    monkeypatch.setattr(inp, "check_not_held", lambda *_args, **_kwargs: None)
    monkeypatch.setattr(
        inp,
        "paste_offer",
        lambda _text, _env, key, deadline, guard, after_transfer, held_guard, diagnostics: (
            inp.guarded_paste_key(key, deadline, guard, held_guard=held_guard)
        ),
    )
    monkeypatch.setattr(engine, "_input_prologue", lambda: (inp, []))
    monkeypatch.setattr(engine, "_session_env", dict)
    monkeypatch.setattr(engine, "_run_atspi", focus)
    monkeypatch.setattr(
        engine,
        "_run_kwin_query",
        lambda _request: {
            "ok": True,
            "result": {
                "current": "desk",
                "active": "other" if disturbance == "window" else "exact",
            },
        },
    )
    request = {
        "workspace": "desk",
        "window_id": "exact",
        "deadline": now + (0.005 if disturbance == "deadline" else 20),
        "keys": "ctrl+v",
        "text": "fixture",
        "ref": "e1.1",
    }
    ctrl, vee = inputs.chord_keycodes(request["keys"])
    reasons = {
        "window": "window_not_focused",
        "deadline": "deadline_expired",
        "field": "focus_changed",
    }
    result = engine._paste_key(request)
    assert result.pop("timings_ms")["total"] >= 0
    assert result.pop("subreason") == reasons.get(disturbance, "expected_missing")
    assert result == (
        # This stub dispatches keys without providing any readback.
        {
            "dispatch": "uncertain",
            "post_structure": {"unavailable": True},
            "post_snapshot": {"unavailable": True},
        }
        if disturbance == "none"
        else {"dispatch": "rejected", "reason": reasons[disturbance]}
    )
    expected = (
        [(ctrl, 1), (vee, 1), (vee, 0), (ctrl, 0)]
        if disturbance == "none"
        else [(ctrl, 1), (ctrl, 0)]
    )
    assert keys == ([] if disturbance in {"window", "field"} else expected)


@pytest.mark.parametrize(
    "cancellation",
    [
        "before_v",
        "after_v",
        "after_transfer",
        "focus_during_ownership",
        "focus_after_v",
        "unobserved",
        "none",
    ],
)
def test_cancelled_offer_never_confirms(monkeypatch, cancellation):
    keys = []
    ctrl, vee = inputs.chord_keycodes("ctrl+v")
    events = ["READY", "OWNED"]
    if cancellation == "before_v":
        events += ["CANCELLED"]
    else:
        events += ["OWNED"]
        events += [
            "CANCELLED"
            if cancellation == "after_v"
            else None
            if cancellation == "unobserved"
            else "TRANSFERRED"
        ]
    responses = iter(events)
    focused = True

    def next_event(_seconds):
        nonlocal focused
        event = next(responses)
        if cancellation == "focus_during_ownership" and event == "OWNED" and keys:
            assert keys == [(ctrl, 1)]
            focused = False
        if cancellation == "focus_after_v" and event == "TRANSFERRED":
            assert (vee, 1) in keys
            focused = False
        if event == "CANCELLED":
            assert (vee, 1) in keys if cancellation == "after_v" else (vee, 1) not in keys
        return event

    def send(command, _deadline):
        if command.startswith(b"WATCH "):
            assert keys == [(ctrl, 1), (vee, 1), (vee, 0), (ctrl, 0)]
            assert command == b"WATCH 101\n"
        return True

    helper = SimpleNamespace(
        send=send,
        next_event=next_event,
        release=lambda **options: options.get("require_owned") and cancellation != "after_transfer",
    )
    original = inputs._ClipboardHelper
    helper.owns_selection = lambda deadline: original.owns_selection(helper, deadline)
    monkeypatch.setattr(inputs, "_ClipboardHelper", lambda _env: helper)
    monkeypatch.setattr(inputs.time, "monotonic_ns", lambda: 100 + len(keys))
    inp = object.__new__(inputs.InputBackend)
    inp._client = SimpleNamespace(
        _live_device=lambda _role: 1,
        _emit_key=lambda _device, code, state: keys.append((code, state)),
        keyboard_key=lambda code, state: keys.append((code, state)),
    )
    dispatch = inp.paste_offer("fixture", {}, "ctrl+v", time.monotonic() + 2, lambda: focused)
    rejected = cancellation in {"before_v", "focus_during_ownership"}
    if rejected:
        assert dispatch["reason"] == (
            "selection_not_owned" if cancellation == "before_v" else "target_changed"
        )
    assert dispatch["dispatch"] == (
        "rejected" if rejected else "confirmed" if cancellation == "none" else "uncertain"
    )
    assert keys == (
        [(ctrl, 1), (ctrl, 0)] if rejected else [(ctrl, 1), (vee, 1), (vee, 0), (ctrl, 0)]
    )


@pytest.mark.parametrize("paused", ["before_ctrl", "before_v"])
def test_fence_advance_supersedes_an_in_flight_paste_and_restart_rejects_it(monkeypatch, paused):
    engine = AutomationEngine()
    server = build_server(engine=engine)
    entered = threading.Event()
    resume = threading.Event()
    keys = []
    inp = object.__new__(inputs.InputBackend)
    inp._client = SimpleNamespace(
        _live_device=lambda _role: 1,
        _emit_key=lambda _device, code, state: keys.append((code, state)),
        keyboard_key=lambda code, state: keys.append((code, state)),
    )
    ctrl, _vee = inputs.chord_keycodes("ctrl+v")

    def guard():
        if bool(keys) == (paused == "before_v"):
            entered.set()
            assert resume.wait(3)
        return True

    def paste_key(fields):
        return inp.guarded_paste_key(fields["keys"], fields["deadline"], guard)

    monkeypatch.setattr(engine, "_paste_key", paste_key)

    async def exercise():
        info = await server.call_tool("input_fence", {})
        generation = info.structured_content["generation"]
        binding = {"generation": generation, "token": "1"}
        fields = {
            "keys": "ctrl+v",
            "workspace": "desk",
            "window_id": "exact",
            "text": "fixture",
            "deadline": time.monotonic() + 5,
            "input_fence": binding,
        }
        original = asyncio.create_task(server.call_tool("paste_key", fields))
        try:
            assert await asyncio.to_thread(entered.wait, 2)
            advanced = await server.call_tool("input_fence", {**binding, "token": "2"})
            assert advanced.structured_content == {**binding, "token": "2"}
        finally:
            resume.set()
        receipt = (await original).structured_content
        assert receipt.pop("timings_ms")["total"] >= 0
        assert receipt == {
            "dispatch": "superseded",
            "reason": "input_superseded",
            "subreason": "input_superseded",
        }
        assert keys == ([(ctrl, 1), (ctrl, 0)] if paused == "before_v" else [])
        keys.clear()
        assert (await server.call_tool("paste_key", fields)).structured_content == {
            "dispatch": "superseded",
            "reason": "input_superseded",
            "subreason": "input_superseded",
        }
        restarted = build_server(engine=engine)
        assert (await restarted.call_tool("paste_key", fields)).structured_content == {
            "dispatch": "superseded",
            "reason": "input_superseded",
            "subreason": "input_superseded",
        }
        replacement = await restarted.call_tool(
            "input_fence", {**binding, "token": "3", "drain": True}
        )
        assert set(replacement.structured_content) == {"generation"}
        assert replacement.structured_content["generation"] != generation
        assert keys == []

    asyncio.run(exercise())


@pytest.mark.parametrize(
    "failure", ["clipboard_not_ready", "selection_not_owned", "clipboard_send_failed"]
)
def test_offer_refusal_identifies_failed_guard(monkeypatch, failure):
    helper = SimpleNamespace(
        send=lambda *_: failure != "clipboard_send_failed",
        next_event=lambda *_: None if failure == "clipboard_not_ready" else "READY",
        owns_selection=lambda *_: False,
        release=lambda **_: True,
    )
    monkeypatch.setattr(inputs, "_ClipboardHelper", lambda _: helper)
    inp = object.__new__(inputs.InputBackend)
    result = inp.paste_offer("fixture", {}, "ctrl+v", time.monotonic() + 2, lambda: True)
    assert result.pop("timings_ms")["total"] >= 0
    assert result == {
        "subreason": failure,
        "dispatch": "rejected",
        "reason": failure,
    }


@pytest.mark.parametrize("reason", ["walk_truncated", "activation_switch_required"])
def test_paste_focus_failure_reaches_structured_result_and_log(monkeypatch, caplog, reason):
    engine = AutomationEngine()
    server = build_server(engine=engine)
    inp = SimpleNamespace(check_not_held=lambda *a, **kw: None)
    monkeypatch.setattr(engine, "_input_prologue", lambda: (inp, []))
    monkeypatch.setattr(
        engine, "_run_kwin_query", lambda _: {"ok": True, "result": {"current": "d", "active": "w"}}
    )
    calls = []

    def focus(op, **kwargs):
        calls.append(kwargs)
        return {"ok": True, "result": None, "reason": reason}

    monkeypatch.setattr(engine, "_run_atspi", focus)

    async def exercise():
        info = await server.call_tool("input_fence", {})
        assert isinstance(info, CallToolResult) and info.structured_content
        fields = {
            "input_fence": {"generation": info.structured_content["generation"], "token": "1"},
            "keys": "ctrl+v",
            "workspace": "d",
            "window_id": "w",
            "text": "private_fixture",
            "deadline": time.monotonic() + 15,
        }
        return await server.call_tool("paste_key", fields)

    result = asyncio.run(exercise())
    assert result.structured_content.pop("timings_ms")["bind"] >= 0
    assert result.structured_content == {
        "dispatch": "rejected",
        "reason": reason,
        "subreason": reason,
    }
    assert reason in caplog.text and "private_fixture" not in caplog.text
    assert 8 < calls[0]["timeout_s"] <= 9


def test_invalid_paste_fence_and_expired_deadline_are_diagnosed(caplog):
    server = build_server()

    async def exercise():
        invalid = await server.call_tool("paste_key", {})
        assert isinstance(invalid, CallToolResult)
        assert invalid.structured_content == {
            "dispatch": "rejected",
            "reason": "invalid_fence",
            "subreason": "invalid_fence",
        }
        info = await server.call_tool("input_fence", {})
        assert isinstance(info, CallToolResult) and info.structured_content
        expired = await server.call_tool(
            "paste_key",
            {
                "input_fence": {"generation": info.structured_content["generation"], "token": "1"},
                "keys": "ctrl+v",
                "workspace": "d",
                "window_id": "w",
                "text": "private_fixture",
                "deadline": 0,
            },
        )
        assert isinstance(expired, CallToolResult)
        assert expired.structured_content == {
            "dispatch": "rejected",
            "reason": "deadline_expired",
            "subreason": "deadline_expired",
        }

    asyncio.run(exercise())
    assert "invalid_fence" in caplog.text and "deadline_expired" in caplog.text
    assert "private_fixture" not in caplog.text


@pytest.mark.parametrize("overrun", [False, True])
def test_shift_paste_shares_one_deadline_through_ownership_and_guard(monkeypatch, overrun):
    clock = SimpleNamespace(now=10.0)
    monkeypatch.setattr(inputs.time, "monotonic", lambda: clock.now)
    monkeypatch.setattr(inputs.time, "sleep", lambda s: setattr(clock, "now", clock.now + s))
    keys = []
    steps = []
    inp = object.__new__(inputs.InputBackend)
    client = SimpleNamespace(
        _live_device=lambda _role, **kwargs: 1,
        _emit_key=lambda _device, code, state: keys.append((code, state)),
        keyboard_key=lambda code, state: keys.append((code, state)),
    )

    monkeypatch.setattr(inp, "_client", client, raising=False)

    def full():
        steps.append(("full", len(keys)))
        clock.now += 5
        return True

    def owns(end):
        steps.append(("owns", end))
        clock.now += 0.15
        return True

    def guard(end):
        steps.append(("guard", end))
        clock.now += 0.14 if overrun else 0.10
        return True

    reply = inp.guarded_paste_key("ctrl+shift+v", 30.0, full, owns, held_guard=guard)
    assert steps == [("full", 0), ("owns", 15.3), ("guard", 15.3)]
    ctrl, shift, vee = inputs.chord_keycodes("ctrl+shift+v")
    assert reply["dispatch"] == ("rejected" if overrun else "confirmed")
    main = [] if overrun else [(vee, 1), (vee, 0)]
    assert keys == [(ctrl, 1), (shift, 1), *main, (shift, 0), (ctrl, 0)]


@pytest.mark.parametrize("end", [False, float("nan"), float("inf"), -float("inf"), 10**400])
def test_invalid_deadlines_fail_before_paste_io(end):
    from kwin_mcp import accessibility, geometry

    inp = object.__new__(inputs.InputBackend)
    engine = AutomationEngine()
    assert inp.guarded_paste_key("ctrl+v", end, lambda: True)["dispatch"] == "rejected"
    assert inp.paste_offer("x", {}, "ctrl+v", end, lambda: True)["dispatch"] == "rejected"
    assert engine._paste_key({"keys": "ctrl+v", "deadline": end})["dispatch"] == "rejected"
    assert not engine._paste_guard("target", "desk", "ref", end)
    assert not engine._run_kwin_query({"guard_deadline": end})["ok"]
    assert not accessibility._handle_request({"op": "paste_focus", "deadline": end})["ok"]
    with pytest.raises(ValueError):
        geometry.paste_snapshot(end)


@pytest.mark.parametrize(
    "fault",
    [
        "emit",
        "key_release",
        "watch",
        "transfer",
        "post_focus",
        "release",
        "final_focus",
        "deadline",
        "input_superseded",
        "expected_missing",
        "observed_missing",
        "digest_mismatch",
        "backend_unknown",
        None,
    ],
)
def test_paste_diagnostics_and_single_attempt(monkeypatch, fault):
    engine = AutomationEngine()
    backend = object.__new__(inputs.InputBackend)
    clock = SimpleNamespace(now=10.0)
    monkeypatch.setattr(time, "monotonic", lambda: clock.now)
    monkeypatch.setattr(time, "sleep", lambda seconds: setattr(clock, "now", clock.now + seconds))
    ctrl, vee = inputs.chord_keycodes("ctrl+v")
    keys = []
    reads = []
    written = False

    original_fence = inputs.key_fence

    def fence():
        if fault == "input_superseded" and len(reads) == 4:
            raise inputs.SupersededError("private fixture")
        return original_fence()

    monkeypatch.setattr(inputs, "key_fence", fence)

    def emit(device, code, state):
        nonlocal written
        keys.append((code, state))
        if code == vee:
            if fault == "emit":
                raise OSError
            written = True

    def lift(code, state):
        keys.append((code, state))
        if fault == "key_release" and code == vee:
            raise OSError

    def send(command, end):
        if fault == "backend_unknown":
            raise RuntimeError
        if command.startswith(b"WATCH"):
            clock.now += 0.025
            return fault != "watch"
        return True

    def release(**options):
        if options.get("require_owned"):
            clock.now += 0.015
            return fault != "release"
        return True

    def worker(op, **kwargs):
        assert kwargs["retry"] is False
        if op == "paste_guard":
            clock.now += 0.030
            return {"result": True}
        if op == "paste_structure":
            return {"result": {"name": "private-marker"}}
        reads.append(op)
        clock.now += 0.050
        reply = {"result": "bound"}
        if "insert" in kwargs and fault != "expected_missing":
            reply["text_digest"] = "expected"
        if kwargs.get("after_paste"):
            assert written
            final = len(reads) == 4
            if fault == ("final_focus" if final else "post_focus"):
                return {"result": None}
            if final and fault == "deadline":
                clock.now = 20.0
            # A successful first read cannot replace missing final evidence.
            if not final or fault != "observed_missing":
                reply["text_digest"] = (
                    "different" if final and fault == "digest_mismatch" else "expected"
                )
        return reply

    events = iter(["READY", None if fault == "transfer" else "TRANSFERRED"])
    helper = SimpleNamespace(
        send=send, next_event=lambda _: next(events), owns_selection=lambda _: True, release=release
    )
    monkeypatch.setattr(inputs, "_ClipboardHelper", lambda _: helper)
    client = SimpleNamespace(_live_device=lambda *a, **kw: 1, _emit_key=emit, keyboard_key=lift)
    monkeypatch.setattr(backend, "_client", client, raising=False)
    monkeypatch.setattr(backend, "check_not_held", lambda *a, **kw: None)
    monkeypatch.setattr(engine, "_input_prologue", lambda: (backend, []))
    monkeypatch.setattr(engine, "_session_env", dict)
    monkeypatch.setattr(engine, "_run_atspi", worker)
    monkeypatch.setattr(
        engine,
        "_run_kwin_query",
        lambda request: {"ok": True, "result": {"active": "target", "current": "desk"}},
    )
    reply = engine._paste_key(
        dict(text="fixture", keys="ctrl+v", deadline=20.0, window_id="target", workspace="desk")
    )
    timings = reply.pop("timings_ms")
    assert all(type(v) is int and v >= 0 for v in timings.values())
    assert timings["bind"] == 50
    assert timings["total"] == round((clock.now - 10) * 1000)
    if fault == "backend_unknown":
        assert reply == {"dispatch": "unknown", "subreason": fault}
        assert not keys
        return
    assert keys == [(ctrl, 1), (vee, 1), (vee, 0), (ctrl, 0)]
    assert timings["pre_ctrl"] == 50 and timings["ctrl_to_v"] == 40
    if fault:
        assert reply.pop("post_structure") == reply.pop("post_snapshot") == {"unavailable": True}
    if fault in {"post_focus", "final_focus"}:
        assert reply.pop("post_focus_detail") == "focus_changed"
    assert reply == (
        {"dispatch": "uncertain", "subreason": fault} if fault else {"dispatch": "confirmed"}
    )
    if fault in {
        None,
        "observed_missing",
        "deadline",
        "input_superseded",
        "expected_missing",
        "digest_mismatch",
        "final_focus",
    }:
        assert written and len(reads) == 4
        assert timings["watch_transfer"] == 25 and timings["release"] == 15
        assert timings["post_focus"] == 50
        assert timings["final_readback"] == (9770 if fault == "deadline" else 50)
