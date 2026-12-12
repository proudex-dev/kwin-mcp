"""Exercise clipboard cleanup with a stub compositor and no Wayland socket."""

import pytest

from kwin_mcp import clipboard as cb


@pytest.mark.parametrize("cleanup", [b"RELEASE", b"RELEASE_CHECKED", b"RESTORE", b"QUIT", b""])
@pytest.mark.parametrize(
    "cancelled", [False, True], ids=["cancellation-queued", "cancellation-dispatched"]
)
def test_cleanup_preserves_new_copy(monkeypatch, cleanup, cancelled):
    helper = cb._ClipboardHelper(None)
    payload = bytearray(b"temporary")
    source = cb._SourceCtx(1, {"text/plain": payload})
    helper.phase = "own-armed"
    helper._secret = payload
    helper._secret_src = source
    helper._inbuf.extend(cleanup + b"\n")
    helper._stdin_open = bool(cleanup)
    # The compositor already installed source 2. The local helper may
    # still believe source 1 owns the selection.
    selection = 2
    events = []

    def destroy(proxy, opcode):
        nonlocal selection
        assert (proxy, opcode) == (1, cb._OP_SRC_DESTROY)
        if selection == proxy:
            selection = None

    monkeypatch.setattr(helper, "_connect", lambda: None)
    monkeypatch.setattr(helper, "_destroy_proxy", destroy)
    monkeypatch.setattr(helper, "_roundtrip", lambda _seconds: True)
    monkeypatch.setattr(helper, "_say", events.append)
    monkeypatch.setattr(
        helper, "_marshal", lambda *args: pytest.fail("cleanup sent a selection request")
    )
    if cancelled:
        helper._handle_cancelled(source)

    assert helper.run() == 0
    assert selection == 2
    assert not source.alive
    assert not any(payload)
    expected = (
        ["CANCELLED"]
        if cancelled or cleanup == b"RESTORE"
        else ["RELEASED"]
        if cleanup in {b"RELEASE", b"RELEASE_CHECKED"}
        else []
    )
    assert events == expected


@pytest.mark.parametrize("command", [b"CHECK", b"RELEASE_CHECKED"])
def test_ownership_roundtrip_observes_pending_cancellation(monkeypatch, command):
    helper = cb._ClipboardHelper(None)
    source = cb._SourceCtx(1, {})
    helper.phase = "own-armed"
    helper._secret_src = source
    helper._inbuf.extend(command + b"\n")
    events = []

    def roundtrip(_seconds):
        helper._handle_cancelled(source)
        return True

    monkeypatch.setattr(helper, "_roundtrip", roundtrip)
    monkeypatch.setattr(helper, "_destroy_proxy", lambda *_: None)
    monkeypatch.setattr(helper, "_say", events.append)
    helper._validate_headers()
    helper._parse_commands()
    assert events == ["CANCELLED"]
    assert not source.alive


def test_unconfirmed_set_does_not_attempt_restoring(monkeypatch):
    helper = cb._ClipboardHelper(None)
    source = cb._SourceCtx(1, {})
    requests = []
    monkeypatch.setattr(helper, "_new_source", lambda _: source)
    monkeypatch.setattr(helper, "_roundtrip", lambda _seconds: False)
    monkeypatch.setattr(helper, "_marshal", lambda *args: requests.append(args))
    monkeypatch.setattr(helper, "_destroy_proxy", lambda *_: None)
    monkeypatch.setattr(helper, "_say", lambda _: None)
    helper._cmd_copy(bytearray(b"temporary"))
    helper._cleanup()
    assert requests == [(helper.device, cb._OP_DEV_SET_SELECTION, [("o", 1)])]
    assert helper._exit_code == 2
    assert not source.alive
