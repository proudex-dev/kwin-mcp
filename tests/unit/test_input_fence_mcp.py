"""Exercise fence receipts over MCP without connecting to a desktop."""

import asyncio
import threading
import time

import anyio
import pytest
from mcp import ClientSession
from mcp.shared.memory import create_client_server_memory_streams

from kwin_mcp.core import AutomationEngine
from kwin_mcp.input import EISClient, InputBackend, chord_keycodes
from kwin_mcp.models import KeyboardPressResult
from kwin_mcp.server import build_server


@pytest.mark.parametrize(
    ("tool", "legacy_input_dir"),
    [("keyboard_press", False), ("paste_key", False), ("paste_key", True)],
)
def test_superseded_input_receives_mcp_result_and_releases_modifiers(
    monkeypatch, tool, legacy_input_dir
):
    entered = threading.Event()
    resume = threading.Event()
    keys = []
    chord = "ctrl+v"
    ctrl, _primary = chord_keycodes(chord)
    client = object.__new__(EISClient)
    monkeypatch.setattr(
        client, "_emit_key", lambda _device, code, state: keys.append((code, state))
    )

    def device(_role):
        if keys == [(ctrl, 1)]:
            entered.set()
            assert resume.wait(5)
        return 1

    monkeypatch.setattr(client, "_live_device", device)
    inp = object.__new__(InputBackend)
    inp._client = client
    monkeypatch.setattr(inp, "check_not_held", lambda *_args, **_kwargs: None)
    engine = AutomationEngine()
    engine._session = object()
    engine._input = inp
    monkeypatch.setattr(engine, "_input_prologue", lambda: (inp, []))
    monkeypatch.setattr(
        engine,
        "_paste_key",
        lambda fields: inp.guarded_paste_key(fields["keys"], fields["deadline"], lambda: True),
    )
    server = build_server(engine=engine)._lowlevel_server

    async def exercise():
        async with (
            create_client_server_memory_streams() as (client_streams, server_streams),
            anyio.create_task_group() as tasks,
        ):
            tasks.start_soon(server.run, *server_streams, server.create_initialization_options())
            async with ClientSession(*client_streams) as session:
                await session.initialize()
                info = await session.call_tool("input_fence", {})
                binding = {"generation": info.structured_content["generation"], "token": "1"}
                fields = {"keys": chord, "input_fence": binding}
                if tool == "paste_key":
                    fields.update(
                        workspace="desk",
                        window_id="exact",
                        text="fixture",
                        deadline=time.monotonic() + 10,
                    )
                    if legacy_input_dir:
                        fields["input_dir"] = "/dev/input"
                call = asyncio.create_task(session.call_tool(tool, fields))
                try:
                    assert await asyncio.to_thread(entered.wait, 5)
                    advanced = await session.call_tool("input_fence", {**binding, "token": "2"})
                    assert advanced.structured_content == {**binding, "token": "2"}
                finally:
                    resume.set()
                    result = await asyncio.wait_for(call, 5)
                assert not result.is_error
                expected = {"dispatch": "superseded"}
                if tool == "paste_key":
                    expected["reason"] = expected["subreason"] = "input_superseded"
                    assert result.structured_content.pop("timings_ms")["total"] >= 0
                assert result.structured_content == expected
                assert result.content[0].text == "superseded"
                assert keys == [(ctrl, 1), (ctrl, 0)]
                if tool == "keyboard_press":
                    typed = KeyboardPressResult.model_validate(result.structured_content)
                    assert typed.keys is None and typed.render() == "superseded"
            tasks.cancel_scope.cancel()

    asyncio.run(exercise())
