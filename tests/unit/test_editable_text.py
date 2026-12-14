import asyncio
import threading
import time
from types import SimpleNamespace

import pytest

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
    assert edit(fields("replace", "fixture", window_id="other"))["dispatch"] == "rejected"
    assert edit(fields("replace", "fixture", deadline=0))["dispatch"] == "rejected"
    assert edit(fields("inspect", focused=True))["dispatch"] == "rejected"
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
        assert op == "paste_focus" and fields["window_id"] == "exact" and fields["ref"] == "e1.1"
        result = "e1.1" if first_focus or disturbance != "field" else None
        first_focus = False
        return {"result": result}

    monkeypatch.setattr(inputs.time, "monotonic", lambda: now)
    monkeypatch.setattr(inputs.time, "sleep", sleep)
    inp = object.__new__(inputs.InputBackend)
    inp._client = SimpleNamespace(
        _live_device=lambda _role: 1,
        _emit_key=lambda _device, code, state: keys.append((code, state)),
        keyboard_key=lambda code, state: keys.append((code, state)),
    )
    monkeypatch.setattr(inp, "check_not_held", lambda *_args, **_kwargs: None)
    monkeypatch.setattr(
        inp,
        "paste_offer",
        lambda _text, _env, key, deadline, guard: inp.guarded_paste_key(key, deadline, guard),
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
        "deadline": now + (0.005 if disturbance == "deadline" else 2),
        "keys": "ctrl+v",
        "text": "fixture",
        "ref": "e1.1",
    }
    ctrl, vee = inputs.chord_keycodes(request["keys"])
    assert engine._paste_key(request) == {
        "dispatch": "confirmed" if disturbance == "none" else "rejected"
    }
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
    assert dispatch == (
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
        return {"dispatch": inp.guarded_paste_key(fields["keys"], fields["deadline"], guard)}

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
        assert (await original).structured_content == {"dispatch": "superseded"}
        assert keys == ([(ctrl, 1), (ctrl, 0)] if paused == "before_v" else [])
        keys.clear()
        assert (await server.call_tool("paste_key", fields)).structured_content == {
            "dispatch": "superseded"
        }
        restarted = build_server(engine=engine)
        assert (await restarted.call_tool("paste_key", fields)).structured_content == {
            "dispatch": "superseded"
        }
        replacement = await restarted.call_tool(
            "input_fence", {**binding, "token": "3", "drain": True}
        )
        assert set(replacement.structured_content) == {"generation"}
        assert replacement.structured_content["generation"] != generation
        assert keys == []

    asyncio.run(exercise())
