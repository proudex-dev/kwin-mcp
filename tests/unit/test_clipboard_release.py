"""Exercise clipboard cleanup with a stub compositor and no Wayland socket."""

import os

import pytest

from kwin_mcp import clipboard as cb


@pytest.mark.parametrize(
    ("reads", "watch_first", "confirmed"),
    [
        ([(cb.MIME_TEXT, 10), (cb.MIME_TEXT_UTF8, 30)], False, True),
        ([(cb.MIME_TEXT, 10), (cb.MIME_TEXT_UTF8, 30)], True, True),
        ([(cb.MIME_TEXT, 10), (cb.MIME_KDE_HINT, 30)], True, False),
        ([(cb.MIME_TEXT, 10)], False, False),
        ([(cb.MIME_TEXT, 10)], True, False),
    ],
)
def test_watch_only_counts_completed_text_requests_after_dispatch(
    monkeypatch, reads, watch_first, confirmed
):
    helper = cb._ClipboardHelper(None)
    payload = b"fixture"
    source = cb._SourceCtx(
        1,
        {
            cb.MIME_TEXT: payload,
            cb.MIME_TEXT_UTF8: payload,
            cb.MIME_KDE_HINT: cb.HINT_PAYLOAD,
        },
    )
    helper.phase = "own-unarmed"
    helper._secret_src = source
    events = []
    monkeypatch.setattr(helper, "_say", events.append)
    monkeypatch.setattr(helper, "_roundtrip", lambda _seconds: True)

    def command(value):
        helper._inbuf.extend(value + b"\n")
        helper._validate_headers()
        helper._parse_commands()

    with monkeypatch.context() as clock:
        for mime, requested_ns in reads:
            clock.setattr(cb.time, "monotonic_ns", lambda value=requested_ns: value)
            reader, writer = os.pipe()
            try:
                os.set_blocking(reader, False)
                helper._on_source(source, "send", [mime, writer])
                if requested_ns == 10:
                    command(b"CHECK")
                    if watch_first:
                        clock.setattr(cb.time, "monotonic_ns", lambda: 20)
                        command(b"WATCH 20")
                helper._writable = {writer}
                helper._service_sends()
                assert os.read(reader, 32) == source.payloads[mime]
            finally:
                os.close(reader)
        if not watch_first:
            clock.setattr(cb.time, "monotonic_ns", lambda: 40)
            command(b"WATCH 20")

    assert events == ["OWNED"] + (["TRANSFERRED"] if confirmed else [])


def test_watch_does_not_confirm_a_failed_text_write(monkeypatch):
    helper = cb._ClipboardHelper(None)
    source = cb._SourceCtx(1, {cb.MIME_TEXT: b"fixture"})
    helper.phase = "own-unarmed"
    helper._secret_src = source
    events = []
    monkeypatch.setattr(helper, "_say", events.append)
    helper._inbuf.extend(b"WATCH 0\n")
    helper._validate_headers()
    helper._parse_commands()
    reader, writer = os.pipe()
    os.close(reader)
    helper._on_source(source, "send", [cb.MIME_TEXT, writer])
    helper._writable = {writer}
    helper._service_sends()
    assert events == []
    assert not helper._sends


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
