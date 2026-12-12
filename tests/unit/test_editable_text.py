import asyncio
import time
from types import SimpleNamespace

import pytest

from kwin_mcp import accessibility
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


def test_paste_key_checks_actual_focus_and_deadline(monkeypatch):
    engine = AutomationEngine()
    keys = []
    inp = SimpleNamespace(check_not_held=lambda *_args, **_kwargs: None, keyboard_key=keys.append)
    monkeypatch.setattr(engine, "_input_prologue", lambda: (inp, []))
    monkeypatch.setattr(
        engine,
        "_run_kwin_query",
        lambda _request: {
            "ok": True,
            "result": {"current": "desk", "active": "exact"},
        },
    )
    request = {
        "workspace": "desk",
        "window_id": "exact",
        "deadline": time.monotonic() + 2,
        "keys": "ctrl+v",
    }
    assert engine._paste_key({**request, "window_id": "other"}) == {"dispatch": "rejected"}
    assert engine._paste_key({**request, "deadline": 0}) == {"dispatch": "rejected"}
    assert engine._paste_key(request) == {"dispatch": "confirmed"}
    assert keys == ["ctrl+v"]
