"""Private native clipboard helper for issue #45 (internal, not public API).

One-shot data-control client for the official ext-data-control-v1 Wayland
protocol. It falls back to zwlr-data-control-unstable-v1, which has the same
wire layout under different interface names; KWin 6.3 advertises only zwlr.
The bindings are stdlib ctypes over libwayland-client. There is no pywayland,
GTK, generated code or hand-rolled wire formatting. Requests go through
wl_proxy_marshal_array / wl_proxy_marshal_array_flags /
wl_proxy_marshal_array_constructor_versioned, using wl_interface/wl_message
tables that match generated protocol code. Events arrive through
wl_proxy_add_dispatcher.

Invocation: `python -m kwin_mcp.clipboard [--release-only]`. The optional
flag lets callers require a helper that supports release-only cleanup.

stdin command protocol (binary-safe framing):

    COPY <len>\\n<len raw bytes>
        One COPY per process, limited to MAX_COPY_BYTES. Offer text/plain
        (with and without a UTF-8 charset) and x-kde-passwordManagerHint.
        READY confirms the compositor processed the selection request.
    ARM\\n
        Reply ARMED and count the first fully written text send as
        TRANSFERRED. Hint sends and failed sends never count.
    WATCH <monotonic_ns>\\n
        Use the dispatch clock to count only fully written text sends whose
        requests were observed at or after dispatch, including sends already
        completed before WATCH arrived. Mutually exclusive with ARM.
    CHECK\\n
        Roundtrip with the compositor and reply OWNED only if our source is
        still current. CANCELLED takes precedence over OWNED.
    RELEASE\\n
        Destroy our temporary source, confirm with a roundtrip, reply
        RELEASED and exit. An already observed replacement emits CANCELLED
        and exits. Legacy RESTORE requests release the source too and use
        CANCELLED as the completion reply for older clients.
    RELEASE_CHECKED\\n
        Check ownership with a roundtrip before destroying the source;
        never report RELEASED if cancellation was observed instead.
    QUIT\\n
        Exit and release any temporary source. EOF, timeout, signal, and
        terminal errors also release it.

Wayland data-control has no atomic compare-and-swap for restoring a selection.
Cleanup only destroys our own source. A previous selection may be lost.
A newer selection stays with its owner even if CANCELLED is still queued.
TRANSFERRED means the helper wrote all the text to a requester's fd. Wayland
does not identify the reader or confirm that a field accepted the text.
The KDE hint keeps the temporary content out of cooperating managers' history.
Payloads stay in pipes and memory. The helper wipes its canonical buffers.
Framing errors emit one ERR line and close stdin. Exit codes are 0 for clean
completion, 1 for startup or usage failure, and 2 for protocol/runtime failure.
"""

import contextlib
import ctypes
import ctypes.util
import fcntl
import os
import select
import signal
import sys
import time
from collections.abc import Callable
from typing import Any

from kwin_mcp.deadline import valid_deadline

# ---------------------------------------------------------------------------
# Tunables
# ---------------------------------------------------------------------------

MIME_TEXT_UTF8 = "text/plain;charset=utf-8"
MIME_TEXT = "text/plain"
MIME_KDE_HINT = "x-kde-passwordManagerHint"
HINT_PAYLOAD = b"secret"

MAX_COPY_BYTES = 1024 * 1024
MAX_INBUF_BYTES = MAX_COPY_BYTES + 4096
MAX_HEADER_BYTES = 64

ROUNDTRIP_DEADLINE_S = 1.5
SET_ROUNDTRIP_S = 2.0
SEND_DEADLINE_S = 30.0
UNARMED_DEADLINE_S = 60.0
ARMED_DEADLINE_S = 120.0
RELEASE_ROUNDTRIP_S = 3.0
# COPY to READY includes two connect roundtrips and the set_selection roundtrip.
READY_BUDGET_S = 2 * ROUNDTRIP_DEADLINE_S + SET_ROUNDTRIP_S
IDLE_DEADLINE_S = 3600.0

_OP_DISPLAY_SYNC = 0
_OP_DISPLAY_GET_REGISTRY = 1
_OP_REGISTRY_BIND = 0

# Opcodes shared by ext- and zwlr-data-control interfaces (same wire layout).
_OP_MGR_CREATE_SOURCE = 0
_OP_MGR_GET_DATA_DEVICE = 1
_OP_MGR_DESTROY = 2
_OP_DEV_SET_SELECTION = 0
_OP_DEV_DESTROY = 1
_OP_SRC_OFFER = 0
_OP_SRC_DESTROY = 1
_OP_OFFER_DESTROY = 1


# ---------------------------------------------------------------------------
# libwayland-client ctypes surface
# ---------------------------------------------------------------------------


class _WlInterface(ctypes.Structure):
    pass


class _WlMessage(ctypes.Structure):
    _fields_ = [
        ("name", ctypes.c_char_p),
        ("signature", ctypes.c_char_p),
        ("types", ctypes.POINTER(ctypes.POINTER(_WlInterface))),
    ]


_WlInterface._fields_ = [
    ("name", ctypes.c_char_p),
    ("version", ctypes.c_int),
    ("method_count", ctypes.c_int),
    ("methods", ctypes.POINTER(_WlMessage)),
    ("event_count", ctypes.c_int),
    ("events", ctypes.POINTER(_WlMessage)),
]


class _WlArgument(ctypes.Union):
    _fields_ = [
        ("i", ctypes.c_int32),
        ("u", ctypes.c_uint32),
        ("f", ctypes.c_int32),
        ("s", ctypes.c_char_p),
        ("o", ctypes.c_void_p),
        ("n", ctypes.c_uint32),
        ("a", ctypes.c_void_p),
        ("h", ctypes.c_int32),
    ]


_DISPATCHER_T = ctypes.CFUNCTYPE(
    ctypes.c_int,
    ctypes.c_void_p,  # dispatcher_data
    ctypes.c_void_p,  # target wl_object* (== wl_proxy* on the client)
    ctypes.c_uint32,  # opcode
    ctypes.POINTER(_WlMessage),
    ctypes.POINTER(_WlArgument),
)


def _load_lib() -> ctypes.CDLL:
    candidates = []
    found = ctypes.util.find_library("wayland-client")
    if found:
        candidates.append(found)
    candidates += ["libwayland-client.so.0", "libwayland-client.so"]
    for name in candidates:
        try:
            return ctypes.CDLL(name, use_errno=True)
        except OSError:
            continue
    raise RuntimeError("libwayland-client not found")


class _Wl:
    """libwayland-client function signatures (pointer-width safe)."""

    def __init__(self) -> None:
        lib = _load_lib()
        self.lib = lib
        vp = ctypes.c_void_p
        ui = ctypes.c_uint32
        ip = ctypes.POINTER(_WlInterface)
        ap = ctypes.POINTER(_WlArgument)

        lib.wl_display_connect.restype = vp
        lib.wl_display_connect.argtypes = [ctypes.c_char_p]
        lib.wl_display_disconnect.restype = None
        lib.wl_display_disconnect.argtypes = [vp]
        lib.wl_display_get_fd.restype = ctypes.c_int
        lib.wl_display_get_fd.argtypes = [vp]
        lib.wl_display_dispatch.restype = ctypes.c_int
        lib.wl_display_dispatch.argtypes = [vp]
        lib.wl_display_dispatch_pending.restype = ctypes.c_int
        lib.wl_display_dispatch_pending.argtypes = [vp]
        lib.wl_display_flush.restype = ctypes.c_int
        lib.wl_display_flush.argtypes = [vp]
        lib.wl_display_get_error.restype = ctypes.c_int
        lib.wl_display_get_error.argtypes = [vp]

        lib.wl_proxy_add_dispatcher.restype = ctypes.c_int
        lib.wl_proxy_add_dispatcher.argtypes = [vp, _DISPATCHER_T, vp, vp]
        lib.wl_proxy_destroy.restype = None
        lib.wl_proxy_destroy.argtypes = [vp]
        lib.wl_proxy_marshal_array.restype = None
        lib.wl_proxy_marshal_array.argtypes = [vp, ui, ap]
        lib.wl_proxy_marshal_array_flags.restype = vp
        lib.wl_proxy_marshal_array_flags.argtypes = [vp, ui, ip, ui, ui, ap]
        lib.wl_proxy_marshal_array_constructor_versioned.restype = vp
        lib.wl_proxy_marshal_array_constructor_versioned.argtypes = [
            vp,
            ui,
            ap,
            ip,
            ui,
        ]

        # Core interfaces generated into the library.
        self.wl_callback_interface = _WlInterface.in_dll(lib, "wl_callback_interface")
        self.wl_registry_interface = _WlInterface.in_dll(lib, "wl_registry_interface")
        self.wl_seat_interface = _WlInterface.in_dll(lib, "wl_seat_interface")


# ---------------------------------------------------------------------------
# Data-control interface tables (identical to generated protocol code)
# ---------------------------------------------------------------------------


class _ProtocolTables:
    """wl_interface/wl_message definitions; kept alive for process lifetime."""

    def __init__(self, prefix: str, seat_iface: _WlInterface) -> None:
        self._keep: list[object] = []
        self.manager_global = f"{prefix}_data_control_manager_v1"

        self.source = _WlInterface()
        self.device = _WlInterface()
        self.offer = _WlInterface()
        self.manager = _WlInterface()

        def types(*ifaces: _WlInterface | None) -> object:
            arr = (ctypes.POINTER(_WlInterface) * len(ifaces))()
            for i, f in enumerate(ifaces):
                if f is not None:
                    arr[i] = ctypes.pointer(f)
            self._keep.append(arr)
            return arr

        def msgs(spec: list[tuple[str, bytes, object]]) -> object:
            arr = (_WlMessage * len(spec))()
            for i, (name, sig, ty) in enumerate(spec):
                arr[i].name = name.encode()
                arr[i].signature = sig
                arr[i].types = ty
            self._keep.append(arr)
            return arr

        self.source.name = f"{prefix}_data_control_source_v1".encode()
        self.source.version = 1
        self.source.methods = msgs(
            [
                ("offer", b"s", types(None)),
                ("destroy", b"", types()),
            ]
        )
        self.source.method_count = 2
        self.source.events = msgs(
            [
                ("send", b"sh", types(None, None)),
                ("cancelled", b"", types()),
            ]
        )
        self.source.event_count = 2

        self.device.name = f"{prefix}_data_control_device_v1".encode()
        self.device.version = 2
        self.device.methods = msgs(
            [
                ("set_selection", b"?o", types(self.source)),
                ("destroy", b"", types()),
                ("set_primary_selection", b"2?o", types(self.source)),
            ]
        )
        self.device.method_count = 3
        self.device.events = msgs(
            [
                ("data_offer", b"n", types(self.offer)),
                ("selection", b"?o", types(self.offer)),
                ("finished", b"", types()),
                ("primary_selection", b"2?o", types(self.offer)),
            ]
        )
        self.device.event_count = 4

        self.offer.name = f"{prefix}_data_control_offer_v1".encode()
        self.offer.version = 1
        self.offer.methods = msgs(
            [
                ("receive", b"sh", types(None, None)),
                ("destroy", b"", types()),
            ]
        )
        self.offer.method_count = 2
        self.offer.events = msgs([("offer", b"s", types(None))])
        self.offer.event_count = 1

        self.manager.name = self.manager_global.encode()
        self.manager.version = 2
        self.manager.methods = msgs(
            [
                ("create_data_source", b"n", types(self.source)),
                ("get_data_device", b"no", types(self.device, seat_iface)),
                ("destroy", b"", types()),
            ]
        )
        self.manager.method_count = 3
        self.manager.event_count = 0
        self.manager.events = msgs([])


# ---------------------------------------------------------------------------
# Helper runtime
# ---------------------------------------------------------------------------


class _AbortError(Exception):
    """Abort the current bounded operation (timeout, selection change, IO)."""


class _TerminateError(Exception):
    """SIGTERM/SIGINT."""


def _sig_args(sig: bytes) -> list[int]:
    """Wire-type chars of a signature, skipping since/'?'/'!' markers."""
    return [b for b in sig if chr(b) not in "?!" and not chr(b).isdigit()]


class _SendCtx:
    """One in-flight non-blocking write to a requester's fd."""

    __slots__ = ("data", "deadline", "fd", "mime", "offset", "requested_ns")

    def __init__(self, fd: int, mime: str, data: bytes | bytearray) -> None:
        self.fd = fd
        self.mime = mime
        self.data = data
        self.offset = 0
        self.requested_ns = time.monotonic_ns()
        self.deadline = time.monotonic() + SEND_DEADLINE_S


class _SourceCtx:
    __slots__ = ("alive", "payloads", "proxy")

    def __init__(self, proxy: int, payloads: dict[str, bytes | bytearray]) -> None:
        self.proxy = proxy
        self.payloads = payloads
        self.alive = True


class _ClipboardHelper:
    """Single-shot data-control client driven by the stdin protocol."""

    def __init__(self, wl: _Wl) -> None:
        self._wl = wl
        self.display = 0
        self.wl_fd = -1
        self._handlers: dict[int, Callable[[str, list], None]] = {}
        self._trampoline = _DISPATCHER_T(self._dispatch_event)
        self._out = sys.stdout.buffer
        self._err = sys.stderr
        self._inbuf = bytearray()
        self._stdin_open = True
        self._scan_pos = 0
        self._pending_copy_len: int | None = None
        self._abort_pending: str | None = None
        self._sig_pending = False
        self._sig_r = -1
        self._protocol_failed = False

        self.tables: _ProtocolTables | None = None
        self.registry = 0
        self.manager = 0
        self.seat = 0
        self.device = 0
        self.manager_version = 1

        self._global_names: list[tuple[int, str, int]] = []  # (name, iface, ver)
        self._seat_globals: list[tuple[int, int]] = []

        self._offers: list[int] = []

        # idle|setting|own-unarmed|own-armed
        self.phase = "idle"
        self.phase_deadline = time.monotonic() + IDLE_DEADLINE_S
        self._secret: bytearray | None = None
        self._copied = False
        self._set_cancelled = False
        self._secret_src: _SourceCtx | None = None
        self._sends: list[_SendCtx] = []
        self._writable: set[int] = set()
        self._transferred = False
        self._last_text_request_ns = -1
        self._watch_from_ns: int | None = None
        self._exit_code = 0
        self._done = False

    # -- output -------------------------------------------------------------

    def _say(self, line: str) -> None:
        try:
            self._out.write(line.encode() + b"\n")
            self._out.flush()
        except OSError:
            pass  # parent gone; state continues regardless

    def _diag(self, msg: str) -> None:
        try:
            self._err.write(f"kwin-mcp-clipboard: {msg}\n")
            self._err.flush()
        except OSError:
            pass

    def _fail(self, why: str) -> None:
        self._say(f"ERR {why}")

    # -- proxy plumbing -----------------------------------------------------

    def _register(self, proxy: int, handler: Callable[[str, list], None]) -> None:
        self._handlers[int(proxy)] = handler

    def _add_dispatcher(self, proxy: int) -> None:
        rc = self._wl.lib.wl_proxy_add_dispatcher(proxy, self._trampoline, None, None)
        if rc != 0:
            raise _AbortError("wl_proxy_add_dispatcher failed")

    def _fill_args(self, args: list) -> object:
        arr = (_WlArgument * max(len(args), 1))()
        for i, (kind, val) in enumerate(args):
            if kind == "u":
                arr[i].u = val
            elif kind == "i" or kind == "h":
                arr[i].i = val
            elif kind == "s":
                arr[i].s = val.encode()
            elif kind == "o":
                arr[i].o = val or None
            elif kind == "n":
                arr[i].n = 0  # overwritten by create_outgoing_proxy
        return arr

    def _marshal(self, proxy: int, opcode: int, args: list) -> None:
        self._wl.lib.wl_proxy_marshal_array(proxy, opcode, self._fill_args(args))

    def _marshal_new(
        self, proxy: int, opcode: int, iface: _WlInterface, version: int, args: list
    ) -> int:
        new_proxy = self._wl.lib.wl_proxy_marshal_array_constructor_versioned(
            proxy, opcode, self._fill_args(args), ctypes.byref(iface), version
        )
        if not new_proxy:
            raise _AbortError("proxy construction failed")
        return new_proxy

    def _destroy_proxy(self, proxy: int, opcode: int | None = None) -> None:
        if not proxy:
            return
        try:
            if opcode is not None:
                self._marshal(proxy, opcode, [])
            self._wl.lib.wl_proxy_destroy(proxy)
        except Exception:
            pass  # teardown must never raise
        self._handlers.pop(int(proxy), None)

    # -- event dispatch -----------------------------------------------------

    def _dispatch_event(
        self,
        _user_data: int,
        target: int,
        opcode: int,
        msg: Any,
        args: Any,
    ) -> int:
        try:
            name = msg.contents.name.decode()
            decoded: list[object] = []
            for i, k in enumerate(_sig_args(msg.contents.signature)):
                a = args[i]
                if k == ord("i") or k == ord("f") or k == ord("h"):
                    decoded.append(a.i)
                elif k == ord("u"):
                    decoded.append(a.u)
                elif k == ord("s"):
                    decoded.append(a.s.decode(errors="replace") if a.s else "")
                elif k == ord("o") or k == ord("n"):
                    decoded.append(a.o)  # events carry wl_object* for new_id
                else:
                    decoded.append(None)
            handler = self._handlers.get(int(target))
            if handler is not None:
                handler(name, decoded)
        except Exception as exc:  # never unwind through libwayland
            self._abort_pending = f"event handler error: {exc}"
        return 0

    # -- display pump -------------------------------------------------------

    def _read_stdin(self) -> None:
        try:
            chunk = os.read(0, 65536)
        except OSError:
            chunk = b""
        if not chunk:
            self._stdin_open = False
            return
        self._inbuf += chunk
        if len(self._inbuf) > MAX_INBUF_BYTES:
            self._protocol_error("stdin input exceeds bound")
            return
        self._validate_headers()

    def _validate_headers(self) -> None:
        """Fail fast on bad framing as soon as a header line is buffered.

        Scans complete command lines in ``_inbuf`` without consuming them;
        ``_parse_commands`` still parses and executes them in order once it
        runs. This also fires while ``_connect()`` roundtrips are still
        draining stdin, so a malformed, oversized or unknown header is
        rejected (and stdin swapped for /dev/null) at header availability
        instead of after up to MAX_INBUF_BYTES of payload. A COPY header ends
        the scan: everything after it is payload, never command lines.
        ``_scan_pos`` marks the first unvalidated byte so re-scans are O(new
        input), not O(buffered input); front deletions must shift it.
        """
        if self._pending_copy_len is not None or self._protocol_failed:
            return
        pos = self._scan_pos
        while True:
            # Record progress first: a _protocol_error below resets it to 0.
            self._scan_pos = pos
            idx = self._inbuf.find(b"\n", pos, pos + MAX_HEADER_BYTES + 1)
            if idx < 0:
                if len(self._inbuf) - pos > MAX_HEADER_BYTES:
                    self._protocol_error("command line too long")
                return
            line = bytes(self._inbuf[pos:idx]).strip()
            pos = idx + 1
            if not line:
                continue
            parts = line.split(None, 1)
            cmd = parts[0].upper()
            if cmd == b"COPY":
                n = int(parts[1]) if len(parts) == 2 and parts[1].isdigit() else -1
                if n < 0:
                    self._protocol_error("bad copy length")
                elif n > MAX_COPY_BYTES:
                    self._protocol_error("copy length out of bounds")
                return  # a valid COPY header is followed by payload, not lines
            if cmd not in (
                b"ARM",
                b"WATCH",
                b"CHECK",
                b"RELEASE",
                b"RELEASE_CHECKED",
                b"RESTORE",
                b"QUIT",
            ):
                self._protocol_error("unknown command")
                return

    def _protocol_error(self, why: str) -> None:
        """Unrecoverable stdin framing error: stop interpreting input at once.

        Remaining bytes may be payload, so nothing after the bad frame is ever
        parsed as a command. stdin is replaced with /dev/null so a parent
        still writing gets EPIPE instead of blocking. Exactly one ERR line
        is printed. Cleanup releases any temporary source. The final exit
        code is 2.
        """
        self._protocol_failed = True
        self._inbuf[:] = bytes(len(self._inbuf))
        self._inbuf.clear()
        self._scan_pos = 0
        self._pending_copy_len = None
        if self._stdin_open:
            self._stdin_open = False
            try:
                devnull = os.open(os.devnull, os.O_RDONLY)
                os.dup2(devnull, 0)
                os.close(devnull)
            except OSError:
                pass
        self._fail(f"protocol {why}")
        self._exit_code = 2
        if self.phase == "idle":
            self._done = True

    def _pump(self, deadline: float) -> None:
        """Dispatch queued events, flush, then poll once up to ``deadline``.

        stdin bytes are buffered for the main loop. Wayland events are
        dispatched inline. Sets self._writable for send fds.
        """
        if not valid_deadline(deadline):
            raise _AbortError("Invalid clipboard deadline")
        wl = self._wl.lib
        self._writable = set()
        while True:
            if wl.wl_display_dispatch_pending(self.display) < 0:
                raise _AbortError(self._display_error())
            if self._abort_pending:
                raise _AbortError(self._abort_pending)
            if self._protocol_failed and self.phase == "idle":
                # A framing error found while draining stdin (e.g. during a
                # connect roundtrip) is terminal before READY: stop pumping
                # instead of waiting out the roundtrip deadline.
                raise _AbortError("stdin protocol error")
            if self._sig_pending:
                self._sig_pending = False
                raise _TerminateError()
            if wl.wl_display_flush(self.display) < 0:
                self._diag("flush failed")
            remaining = deadline - time.monotonic()
            if remaining <= 0:
                return

            p = select.poll()
            p.register(self.wl_fd, select.POLLIN)
            if self._sig_r >= 0:
                p.register(self._sig_r, select.POLLIN)
            if self._stdin_open:
                p.register(0, select.POLLIN)
            for c in self._sends:
                p.register(c.fd, select.POLLOUT)
            try:
                events = p.poll(int(remaining * 1000))
            except InterruptedError:
                continue

            wl_ready = False
            for fd, ev in events:
                if fd == self._sig_r:
                    with contextlib.suppress(OSError):
                        os.read(self._sig_r, 512)
                elif fd == self.wl_fd:
                    if ev & (select.POLLIN | select.POLLHUP | select.POLLERR):
                        wl_ready = True
                elif fd == 0:
                    if ev & (select.POLLIN | select.POLLHUP | select.POLLERR):
                        self._read_stdin()
                else:
                    for c in self._sends:
                        if c.fd == fd and ev & (select.POLLOUT | select.POLLERR | select.POLLHUP):
                            self._writable.add(fd)
            if wl_ready and wl.wl_display_dispatch(self.display) < 0:
                raise _AbortError(self._display_error())
            if self._abort_pending:
                raise _AbortError(self._abort_pending)
            if self._protocol_failed and self.phase == "idle":
                raise _AbortError("stdin protocol error")
            return

    def _display_error(self) -> str:
        err = self._wl.lib.wl_display_get_error(self.display)
        return f"display dispatch failed (errno {err})"

    def _roundtrip(self, timeout_s: float) -> bool:
        """Bounded wl_display.sync roundtrip; False on timeout."""
        state = {"done": False}

        def on_cb(name: str, _a: list) -> None:
            if name == "done":
                state["done"] = True

        cb = self._marshal_new(
            self.display, _OP_DISPLAY_SYNC, self._wl.wl_callback_interface, 1, []
        )
        self._add_dispatcher(cb)
        self._register(cb, on_cb)
        deadline = time.monotonic() + timeout_s
        try:
            while not state["done"]:
                if time.monotonic() >= deadline:
                    return False
                self._pump(deadline)
            return True
        finally:
            self._destroy_proxy(cb)

    # -- connect / registry ---------------------------------------------------

    def _on_registry(self, name: str, args: list) -> None:
        if name == "global":
            gname, iface, ver = int(args[0]), str(args[1]), int(args[2])
            self._global_names.append((gname, iface, ver))
            if iface == "wl_seat":
                self._seat_globals.append((gname, ver))

    def _bind(self, name: int, iface: _WlInterface, version: int) -> int:
        arr = (_WlArgument * 4)()
        arr[0].u = name
        arr[1].s = iface.name
        arr[2].u = version
        arr[3].n = 0
        proxy = self._wl.lib.wl_proxy_marshal_array_flags(
            self.registry, _OP_REGISTRY_BIND, ctypes.byref(iface), version, 0, arr
        )
        if not proxy:
            raise _AbortError(f"bind failed for {iface.name!r}")
        return proxy

    def _connect(self) -> None:
        wl = self._wl.lib
        self.display = wl.wl_display_connect(None)
        if not self.display:
            raise _AbortError("wl_display_connect failed (WAYLAND_DISPLAY unset?)")
        self.wl_fd = wl.wl_display_get_fd(self.display)
        # wl_display_get_registry is a header-inline wrapper, not an export.
        self.registry = self._marshal_new(
            self.display,
            _OP_DISPLAY_GET_REGISTRY,
            self._wl.wl_registry_interface,
            1,
            [("n", 0)],
        )
        self._add_dispatcher(self.registry)
        self._register(self.registry, self._on_registry)
        if not self._roundtrip(ROUNDTRIP_DEADLINE_S):
            raise _AbortError("registry roundtrip timed out")

        for prefix in ("ext", "zwlr"):
            gname = f"{prefix}_data_control_manager_v1"
            hit = [g for g in self._global_names if g[1] == gname]
            if hit:
                self.tables = _ProtocolTables(prefix, self._wl.wl_seat_interface)
                self.manager_version = min(hit[0][2], 1)
                self.manager = self._bind(hit[0][0], self.tables.manager, self.manager_version)
                break
        if self.tables is None or not self.manager:
            raise _AbortError("compositor lacks ext/zwlr data-control protocol")
        if not self._seat_globals:
            raise _AbortError("no wl_seat global")

        sname, sver = self._seat_globals[0]
        self.seat = self._bind(sname, self._wl.wl_seat_interface, min(sver, 1))
        self.device = self._marshal_new(
            self.manager,
            _OP_MGR_GET_DATA_DEVICE,
            self.tables.device,
            self.manager_version,
            [("n", 0), ("o", self.seat)],
        )
        self._add_dispatcher(self.device)
        self._register(self.device, self._on_device)
        if not self._roundtrip(ROUNDTRIP_DEADLINE_S):
            raise _AbortError("device roundtrip timed out")

    # -- device / offer / source events --------------------------------------

    def _on_device(self, name: str, args: list) -> None:
        if name == "data_offer":
            offer = int(args[0])
            self._offers.append(offer)
            self._add_dispatcher(offer)
        elif name == "finished":
            self._abort_pending = "data-control device finished"

    def _discard_offers(self) -> None:
        # Dispatch has consumed the MIME advertisements. We never read
        # the clipboard, so neither regular nor primary offers are needed.
        for offer in self._offers:
            self._destroy_proxy(offer, _OP_OFFER_DESTROY)
        self._offers.clear()

    def _on_source(self, ctx: _SourceCtx, name: str, args: list) -> None:
        if name == "send":
            mime, fd = str(args[0]), int(args[1])
            if not ctx.alive:
                os.close(fd)  # source retired; never serve wiped bytes
                return
            payload = ctx.payloads.get(mime, b"")
            with contextlib.suppress(OSError):
                fcntl.fcntl(fd, fcntl.F_SETFL, os.O_NONBLOCK)
            self._sends.append(_SendCtx(fd, mime, payload))
        elif name == "cancelled":
            self._handle_cancelled(ctx)

    def _retire(self, ctx: _SourceCtx) -> None:
        """Destroy a source once; drop its pending sends before any wipe."""
        if not ctx.alive:
            return
        ctx.alive = False
        for c in list(self._sends):
            self._drop_send(c)
        self._destroy_proxy(ctx.proxy, _OP_SRC_DESTROY)

    def _handle_cancelled(self, ctx: _SourceCtx) -> None:
        self._retire(ctx)
        self._secret_src = None
        if self.phase == "setting":
            self._set_cancelled = True
            return
        self._say("CANCELLED")
        self._wipe_secret()
        self._done = True

    def _new_source(self, payloads: dict[str, bytes | bytearray]) -> _SourceCtx:
        assert self.tables is not None
        src = self._marshal_new(
            self.manager,
            _OP_MGR_CREATE_SOURCE,
            self.tables.source,
            self.manager_version,
            [("n", 0)],
        )
        ctx = _SourceCtx(src, payloads)
        self._add_dispatcher(src)
        self._register(src, lambda n, a, c=ctx: self._on_source(c, n, a))
        for mime in payloads:
            self._marshal(src, _OP_SRC_OFFER, [("s", mime)])
        return ctx

    # -- commands -------------------------------------------------------------

    def _fatal_before_ready(self, why: str) -> None:
        """Any failure before READY is terminal (exit 2), never lingering."""
        self._wipe_secret()
        if not self._protocol_failed:
            self._fail(why)  # a protocol error already printed its one ERR
        self._exit_code = 2
        self._done = True

    def _cmd_copy(self, payload: bytearray) -> None:
        if self.phase != "idle" or self._copied:
            payload[:] = bytes(len(payload))
            self._fail("busy")
            return
        self._copied = True
        self._secret = payload
        if not self._stdin_open:
            # Parent gave up before READY: abort without mutation.
            self._fatal_before_ready("stdin closed before set_selection")
            return
        payloads: dict[str, bytes | bytearray] = {
            MIME_TEXT_UTF8: payload,
            MIME_TEXT: payload,
            MIME_KDE_HINT: HINT_PAYLOAD,
        }
        try:
            ctx = self._new_source(payloads)
        except _AbortError as exc:
            self._fatal_before_ready(f"copy {exc}")
            return
        self._secret_src = ctx
        self._set_cancelled = False
        self.phase = "setting"
        try:
            self._marshal(self.device, _OP_DEV_SET_SELECTION, [("o", ctx.proxy)])
            confirmed = self._roundtrip(SET_ROUNDTRIP_S)
        except _AbortError as exc:
            self._retire(ctx)
            self._secret_src = None
            self.phase = "idle"
            self._fatal_before_ready(f"copy {exc}")
            return
        if self._set_cancelled:
            # Replaced before READY: never restore over the new copy.
            self._secret_src = None
            self.phase = "idle"
            self._fatal_before_ready("selection replaced during set")
            return
        if not confirmed:
            self._fatal_before_ready("set_selection roundtrip timed out")
            return
        self.phase = "own-unarmed"
        self.phase_deadline = time.monotonic() + UNARMED_DEADLINE_S
        self._say("READY")

    def _cmd_arm(self) -> None:
        if self.phase == "own-unarmed":
            self.phase = "own-armed"
            self.phase_deadline = time.monotonic() + ARMED_DEADLINE_S
            self._say("ARMED")
        elif self.phase == "own-armed" and self._watch_from_ns is None:
            self._say("ARMED")
        else:
            self._fail("cannot arm now")

    def _cmd_watch(self, parts: list[bytes]) -> None:
        timestamp = int(parts[1]) if len(parts) == 2 and parts[1].isdigit() else -1
        if not 0 <= timestamp <= time.monotonic_ns():
            self._protocol_error("bad watch timestamp")
        elif self.phase != "own-unarmed" or self._secret_src is None:
            self._fail("cannot watch now")
        else:
            self._watch_from_ns = timestamp
            self.phase = "own-armed"
            self.phase_deadline = time.monotonic() + ARMED_DEADLINE_S
            self._report_transfer()

    def _cmd_release(self, event: str, *, check: bool = False) -> None:
        if self._secret_src is None:
            self._fail("nothing to release")
            return
        if check:
            if not self._roundtrip(ROUNDTRIP_DEADLINE_S):
                self._fail("ownership roundtrip timed out")
                return
            if self._secret_src is None:
                return
        # Retire this source only. An unconditional set_selection (even
        # with NULL) could replace a newer copy whose cancellation is queued.
        self._retire(self._secret_src)
        self._secret_src = None
        self._wipe_secret()
        self._done = True
        confirmed = self._roundtrip(RELEASE_ROUNDTRIP_S)
        if self._protocol_failed:
            return
        if confirmed:
            self._say(event)
        else:
            self._fail("source release roundtrip timed out")
            self._exit_code = 2

    def _cmd_check(self) -> None:
        if self.phase not in ("own-unarmed", "own-armed") or self._secret_src is None:
            self._fail("no current source")
        elif not self._roundtrip(ROUNDTRIP_DEADLINE_S):
            self._fail("ownership roundtrip timed out")
        elif self._secret_src is not None:
            self._say("OWNED")

    def _parse_commands(self) -> None:
        while True:
            if self._pending_copy_len is not None:
                need = self._pending_copy_len
                if len(self._inbuf) < need:
                    return
                payload = bytearray(self._inbuf[:need])
                self._inbuf[:need] = bytes(need)
                del self._inbuf[:need]
                self._scan_pos = max(0, self._scan_pos - need)
                self._pending_copy_len = None
                self._cmd_copy(payload)
                continue
            if self._protocol_failed or self._done:
                return  # after a protocol error nothing more is interpreted
            idx = self._inbuf.find(b"\n", 0, MAX_HEADER_BYTES + 1)
            if idx < 0:
                if len(self._inbuf) > MAX_HEADER_BYTES:
                    self._protocol_error("command line too long")
                return
            line = bytes(self._inbuf[:idx]).strip()
            del self._inbuf[: idx + 1]
            self._scan_pos = max(0, self._scan_pos - (idx + 1))
            if not line:
                continue
            parts = line.split(None, 1)
            cmd = parts[0].upper()
            if cmd == b"COPY":
                n = int(parts[1]) if len(parts) == 2 and parts[1].isdigit() else -1
                if n < 0:
                    self._protocol_error("bad copy length")
                    return
                if n > MAX_COPY_BYTES:
                    self._protocol_error("copy length out of bounds")
                    return
                self._pending_copy_len = n
            elif cmd == b"ARM":
                self._cmd_arm()
            elif cmd == b"WATCH":
                self._cmd_watch(parts)
            elif cmd == b"CHECK":
                self._cmd_check()
            elif cmd in (b"RELEASE", b"RELEASE_CHECKED", b"RESTORE"):
                self._cmd_release(
                    "CANCELLED" if cmd == b"RESTORE" else "RELEASED",
                    check=cmd == b"RELEASE_CHECKED",
                )
                if self._done:
                    return
            elif cmd == b"QUIT":
                self._done = True
                return
            else:
                self._protocol_error("unknown command")
                return

    # -- sends ----------------------------------------------------------------

    def _service_sends(self) -> None:
        for c in list(self._sends):
            if c.fd not in self._writable:
                if time.monotonic() > c.deadline:
                    self._drop_send(c)
                continue
            try:
                n = os.write(c.fd, bytes(c.data[c.offset : c.offset + 65536]))
            except BlockingIOError:
                continue
            except OSError:
                self._drop_send(c)  # EPIPE etc: never counts
                continue
            c.offset += n
            if c.offset >= len(c.data):
                self._drop_send(c, completed=True)

    def _drop_send(self, c: _SendCtx, completed: bool = False) -> None:
        with contextlib.suppress(OSError):
            os.close(c.fd)
        if c in self._sends:
            self._sends.remove(c)
        if completed and c.mime in (MIME_TEXT_UTF8, MIME_TEXT):
            self._last_text_request_ns = max(self._last_text_request_ns, c.requested_ns)
            self._report_transfer()

    def _report_transfer(self) -> None:
        if (
            self.phase == "own-armed"
            and not self._transferred
            and (self._watch_from_ns is None or self._last_text_request_ns >= self._watch_from_ns)
        ):
            self._transferred = True
            self._say("TRANSFERRED")

    # -- secret hygiene --------------------------------------------------------

    def _wipe_secret(self) -> None:
        if self._secret is not None:
            self._secret[:] = bytes(len(self._secret))
            self._secret = None

    def _wipe_all(self) -> None:
        self._wipe_secret()
        self._inbuf[:] = bytes(len(self._inbuf))
        self._inbuf.clear()
        self._scan_pos = 0

    # -- main loop --------------------------------------------------------------

    def run(self) -> int:
        try:
            self._connect()
        except _AbortError as exc:
            if not self._protocol_failed:
                self._fail(str(exc))  # a protocol error already printed its ERR
                self._exit_code = 1
            self._cleanup()
            return self._exit_code

        try:
            while not self._done:
                self._discard_offers()
                self._service_sends()
                self._parse_commands()
                if self._done or not self._stdin_open or time.monotonic() >= self.phase_deadline:
                    break
                self._pump(min(time.monotonic() + 0.25, self.phase_deadline))
        except _TerminateError:
            pass
        except _AbortError as exc:
            if not self._protocol_failed:
                self._fail(str(exc))  # a protocol error already printed its ERR
            self._exit_code = 2
        finally:
            self._wipe_all()
            self._cleanup()
        return self._exit_code

    def _cleanup(self) -> None:
        for c in list(self._sends):
            with contextlib.suppress(OSError):
                os.close(c.fd)
        self._sends.clear()
        self._discard_offers()
        if self._secret_src is not None:
            self._retire(self._secret_src)
            self._secret_src = None
        if self.device:
            self._destroy_proxy(self.device, _OP_DEV_DESTROY)
            self.device = 0
        if self.manager:
            self._destroy_proxy(self.manager, _OP_MGR_DESTROY)
            self.manager = 0
        if self.registry:
            self._wl.lib.wl_proxy_destroy(self.registry)
            self.registry = 0
        if self.display:
            with contextlib.suppress(Exception):
                self._wl.lib.wl_display_flush(self.display)
            self._wl.lib.wl_display_disconnect(self.display)
            self.display = 0


def main() -> int:
    if sys.argv[1:] not in ([], ["--release-only"]):
        sys.stderr.write("usage: python3 -m kwin_mcp.clipboard [--release-only]\n")
        return 1
    try:
        wl = _Wl()
    except (RuntimeError, AttributeError, ValueError) as exc:
        sys.stderr.write(f"kwin-mcp-clipboard: {exc}\n")
        return 1

    helper = _ClipboardHelper(wl)

    # Signals only set a flag and wake poll through a self-pipe; raising from
    # a Python signal handler could otherwise unwind through a libwayland
    # dispatcher callback.
    sig_r, sig_w = os.pipe()
    os.set_blocking(sig_r, False)
    os.set_blocking(sig_w, False)
    signal.set_wakeup_fd(sig_w, warn_on_full_buffer=False)
    helper._sig_r = sig_r

    def _sig(_signum: int, _frame: object) -> None:
        helper._sig_pending = True

    signal.signal(signal.SIGTERM, _sig)
    signal.signal(signal.SIGINT, _sig)
    signal.signal(signal.SIGPIPE, signal.SIG_IGN)

    return helper.run()


if __name__ == "__main__":
    sys.exit(main())
