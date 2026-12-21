"""Synthetic cross-bus ordering and focus tests. No session is needed."""

from types import SimpleNamespace

import pytest

from kwin_mcp import accessibility as ax
from kwin_mcp import input as inputs
from kwin_mcp.core import AutomationEngine
from kwin_mcp.models import WindowSelector

from ._atspi_tree import Node, install, kwin_window

RECT = (0, 0, 800, 600)


def worker(op, **fields):
    return ax._handle_request({"op": op, "window_id": "target", **fields})


@pytest.fixture
def twins(monkeypatch):
    field = Node("", "entry")
    peer_field = Node("", "document web", states=["editable"])
    frame = Node("Shared", "frame", RECT, [field])
    peer = Node("Shared", "frame", RECT, [peer_field])
    app = Node("", "application", children=[peer, frame], pid=42)
    windows = [kwin_window(42, name, "Shared", list(RECT)) for name in ("peer", "target")]
    install(monkeypatch, [app], windows)
    callbacks = {}

    def listen(callback):
        def register(kind):
            callbacks[kind] = callback
            return True

        return SimpleNamespace(register=register)

    monkeypatch.setattr(ax.Atspi, "EventListener", SimpleNamespace(new=listen), raising=False)
    monkeypatch.setattr(ax, "_ACTIVATION", ax.ActivationTracker())
    state = SimpleNamespace(
        now=10.0,
        windows=windows,
        frame=frame,
        peer=peer,
        field=field,
        peer_field=peer_field,
        app=app,
    )
    monkeypatch.setattr(ax.time, "monotonic", lambda: state.now)

    def emit(source, kind="window:activate", value=1):
        callbacks[kind](SimpleNamespace(source=source, type=kind, detail1=value))

    def activate(source=frame, kind="window:activate", stamp=11.0, value=1):
        assert worker("prepare_activation")["result"]
        state.now = 11.1
        windows[1]["active"] = True
        if source:
            emit(source, kind, value)
        field.states.append("focused")
        state.now = 11.3
        worker("confirm_activation", activated_at=stamp)

    state.activate = activate
    state.emit = emit
    return state


@pytest.mark.parametrize("kind", ["window:activate", "object:state-changed:active"])
def test_event_and_unique_focused_descendant_only_authorize_paste(twins, kind):
    twins.activate(kind=kind)
    ref = worker("paste_focus")["result"]
    assert ref
    assert worker("paste_focus", ref=ref)["result"] == ref
    info = ax._resolve_refs([ref])[0].info
    assert info is not None and info.window_id is None
    assert not ax._walk(
        ax._Criteria(states=("focused",)), ax._WalkLimits(windows=frozenset({"target"}))
    )


@pytest.mark.parametrize(
    ("case", "reason"),
    [
        ("missing", "activation_missing"),
        ("early", "activation_missing"),
        ("expired", "activation_expired"),
        ("late", "activation_expired"),
        ("peer", "activation_conflict"),
        ("both", "multiple_focused"),
        ("none", "focus_not_reported"),
        ("aba", "activation_conflict"),
        ("loss", "activation_conflict"),
        ("negative", "activation_missing"),
        ("focused_only", "activation_missing"),
        ("unreadable", "focus_unreadable"),
        ("stale_active", "activation_conflict"),
    ],
)
def test_refuse_incomplete_or_contradictory_evidence(twins, case, reason):
    if case == "early":
        twins.activate(stamp=11.2)
    elif case in ("missing", "late"):
        twins.activate(None)
        if case == "late":
            twins.now += 4
            twins.emit(twins.frame)
    elif case == "negative":
        twins.activate(kind="object:state-changed:active", value=0)
    elif case == "focused_only":
        twins.activate(twins.field, "object:state-changed:focused")
    else:
        twins.activate(twins.peer if case == "peer" else twins.frame)
    if case == "expired":
        twins.now += 181
    if case == "both":
        twins.peer_field.states.append("focused")
    if case == "none":
        twins.field.states.clear()
    if case == "aba":
        twins.emit(twins.peer)
        twins.emit(twins.frame)
    if case == "loss":
        twins.emit(twins.frame, "window:deactivate")
    if case == "stale_active":
        twins.peer.states.append("active")
    if case == "unreadable":
        twins.peer.children.append(None)
    assert worker("paste_focus") == {"ok": True, "result": None, "reason": reason}


@pytest.mark.parametrize("toolkit", ["Chrome", "Chromium", "unknown"])
def test_active_state_alone_cannot_rescue_identical_target(twins, monkeypatch, toolkit):
    monkeypatch.setattr(twins.app, "get_toolkit_name", lambda: toolkit, raising=False)
    twins.frame.states.append("active")
    twins.windows[1]["active"] = True
    twins.field.states.append("focused")
    assert worker("paste_focus")["result"] is None


@pytest.mark.parametrize("toolkit", ["Qt", "GTK", "gtk+"])
@pytest.mark.parametrize("change", ["active", "focus", "multiple", "moved", "missing_peer"])
def test_native_active_state_binds_without_event_and_is_rechecked(
    twins, monkeypatch, toolkit, change
):
    monkeypatch.setattr(twins.app, "get_toolkit_name", lambda: toolkit, raising=False)
    twins.frame.states.append("active")
    twins.windows[1]["active"] = True
    twins.field.states.append("focused")
    ref = worker("paste_focus")["result"]
    assert ref
    assert worker("paste_focus", ref=ref)["result"] == ref
    info = ax._resolve_refs([ref])[0].info
    assert info is not None and info.window_id is None
    if change == "active":
        twins.frame.states.remove("active")
    elif change == "focus":
        twins.peer_field.states.append("focused")
    elif change == "multiple":
        twins.peer.states.append("active")
    elif change == "moved":
        twins.field.parent = twins.peer
    else:
        twins.app.children.pop(0)
    assert worker("paste_focus", ref=ref)["result"] is None
    assert worker("paste_focus")["result"] is None


@pytest.mark.parametrize(
    "change", ["peer", "move", "refocus", "recreate", "unique", "kwin", "restart", "expired"]
)
def test_recheck_pins_activation_and_ancestry(twins, change, monkeypatch):
    twins.activate()
    ref = worker("paste_focus")["result"]
    assert ref
    if change == "peer":
        twins.peer_field.states.append("focused")
    elif change == "move":
        twins.field.parent = twins.peer
    elif change == "refocus":
        twins.emit(twins.field, "object:state-changed:focused", 0)
        twins.emit(twins.field, "object:state-changed:focused")
    elif change == "recreate":
        twins.app.children[1] = Node("Shared", "frame", RECT, [twins.field])
    elif change == "unique":
        twins.windows.pop(0)
        twins.app.children.pop(0)
    elif change == "kwin":
        twins.windows[1]["active"] = False
    elif change == "restart":
        monkeypatch.setattr(ax, "_ACTIVATION", type(ax._ACTIVATION)())
    else:
        twins.now += 181
    assert worker("paste_focus", ref=ref)["result"] is None


def test_flatpak_proxy_uses_only_instance_pids(twins, monkeypatch, tmp_path):
    twins.app.pid = 101
    for pid in (101, 42):
        proc = tmp_path / str(pid)
        proc.mkdir()
        (proc / "comm").write_text("xdg-dbus-proxy")
        (proc / "cgroup").write_text("0::/app-flatpak-browser-42.scope")
    monkeypatch.setattr(ax, "_PROC", tmp_path)
    twins.activate()
    ref = worker("paste_focus")["result"]
    assert ref
    (tmp_path / "42" / "cgroup").write_text("0::/app-flatpak-browser-43.scope")
    assert worker("paste_focus", ref=ref)["result"] is None


def run_paste(
    chrome,
    monkeypatch,
    phase,
    disturb,
    text="x",
    *,
    deadline=24.0,
    on_press=None,
    snapshot=None,
    before_ctrl=None,
    engine=None,
):
    engine = engine or AutomationEngine()
    keys = []
    ctrl, vee = inputs.chord_keycodes("ctrl+v")
    view = {"current": "desk", "active": "target"}

    def emit(_device, code, state):
        keys.append((code, state))
        if state and on_press:
            on_press()
        if state and ((phase == "ctrl" and code == ctrl) or (phase == "v" and code == vee)):
            disturb(view)

    def release(**options):
        if phase == "release" and options.get("require_owned"):
            disturb(view)
        return True

    events = iter(["READY", "TRANSFERRED"])
    helper = SimpleNamespace(
        send=lambda *_: True,
        next_event=lambda _: next(events),
        owns_selection=lambda _: True,
        release=release,
    )
    monkeypatch.setattr(inputs, "_ClipboardHelper", lambda _: helper)
    inp = object.__new__(inputs.InputBackend)
    client = SimpleNamespace(
        _live_device=lambda _, **kwargs: 1,
        _emit_key=emit,
        keyboard_key=lambda code, state: emit(1, code, state),
    )
    monkeypatch.setattr(inp, "_client", client, raising=False)
    monkeypatch.setattr(inp, "check_not_held", lambda *a, **kw: None)
    monkeypatch.setattr(engine, "_input_prologue", lambda: (inp, []))
    monkeypatch.setattr(engine, "_session_env", dict)
    from kwin_mcp import geometry

    def run(op, **kw):
        response = ax._handle_request(dict(op=op, **kw))
        if before_ctrl and op == "paste_focus" and "insert" in kw:
            before_ctrl()
        return response

    def gateway(_request):
        if keys and keys[-1] == (ctrl, 1):
            pytest.fail("gateway subprocess under Ctrl")
        return {"ok": True, "result": view}

    monkeypatch.setattr(engine, "_run_atspi", run)
    monkeypatch.setattr(engine, "_run_kwin_query", gateway)
    monkeypatch.setattr(
        geometry,
        "paste_snapshot",
        snapshot or (lambda _: (view["current"], view["active"], chrome.windows)),
    )
    reply = engine._paste_key(
        dict(window_id="target", workspace="desk", deadline=deadline, keys="ctrl+v", text=text)
    )
    return reply, keys


@pytest.mark.parametrize("change", ["move", "second", "popup", "dropdown", "window"])
@pytest.mark.parametrize("phase", ["ctrl", "v", "release"])
def test_focus_change_rejects_before_v_or_is_uncertain_without_replay(
    chrome, monkeypatch, change, phase
):
    chrome.activate()
    ctrl, vee = inputs.chord_keycodes("ctrl+v")

    chrome.field.text = "ab"
    monkeypatch.setattr(ax.Atspi.Text, "get_n_selections", lambda _: 0, raising=False)
    monkeypatch.setattr(ax.Atspi.Text, "get_caret_offset", lambda _: 1, raising=False)

    def disturb(view):
        # Even a matching readback must not hide a changed focus or window.
        chrome.field.text = "axb"
        if change == "window":
            view["active"] = "peer"
        elif change == "dropdown":
            chrome.app.children.append(Node("", "list box", states=["active"], parent=chrome.app))
        elif change == "popup":
            add_focus(chrome.frame, "popup menu")
        else:
            if change == "move":
                chrome.field.states.clear()
            chrome.peer_field.states.append("focused")

    reply, keys = run_paste(chrome, monkeypatch, phase, disturb)
    if phase == "ctrl":
        assert reply["dispatch"] == "rejected"
        assert keys == [(ctrl, 1), (ctrl, 0)]
    else:
        assert reply["dispatch"] == "uncertain"
        assert reply["subreason"] == ("final_focus" if phase == "release" else "post_focus")
        assert keys == [(ctrl, 1), (vee, 1), (vee, 0), (ctrl, 0)]


@pytest.mark.parametrize(
    "transition,observed,success", [(True, True, True), (False, True, False), (True, False, False)]
)
def test_window_focus_brackets_confirmed_transition(
    twins, monkeypatch, transition, observed, success
):
    engine = AutomationEngine()
    monkeypatch.setattr(engine, "_require_control", lambda: None)
    monkeypatch.setattr(engine, "_capture", lambda *_: ([], []))

    def query(request):
        if request["op"] == "windows":
            return {"ok": True, "result": twins.windows}
        assert request["op"] == "activate"
        twins.now = 11.1
        twins.windows[1]["active"] = observed
        twins.emit(twins.frame)
        twins.field.states.append("focused")
        return {
            "ok": True,
            "result": {"found": True, "transitioned": transition, "activated_at": 11.0},
        }

    monkeypatch.setattr(engine, "_run_kwin_query", query)
    monkeypatch.setattr(
        engine, "_run_atspi", lambda op, **kw: ax._handle_request(dict(op=op, **kw))
    )
    engine.window_focus(WindowSelector(id="target"))
    assert bool(worker("paste_focus")["result"]) is success


def test_companion_notifications_for_one_frame_are_allowed(twins):
    twins.activate()
    twins.emit(twins.frame, "object:state-changed:active")
    twins.emit(twins.field, "object:state-changed:focused")
    assert worker("paste_focus")["result"]


@pytest.mark.parametrize("change", ["deactivate", "focus", "kwin", "expired"])
def test_evidence_invalidated_during_scan_is_never_returned(twins, monkeypatch, change):
    twins.activate()

    def snapshots():
        yield twins.windows, ""
        if change == "deactivate":
            twins.emit(twins.frame, "window:deactivate")
        elif change == "focus":
            twins.emit(twins.field, "object:state-changed:focused", 0)
        elif change == "kwin":
            twins.windows[1]["active"] = False
        else:
            twins.now += 181
        yield twins.windows, ""

    monkeypatch.setattr(ax, "_kwin_windows", iter(snapshots()).__next__)
    assert worker("paste_focus")["result"] is None


@pytest.mark.parametrize("change", ["pid", "peer", "overflow"])
def test_inconsistent_identity_or_incomplete_history_refused(twins, change):
    twins.activate()
    if change == "pid":
        twins.app.pid = 43
        for w in twins.windows:
            w["pid"] = 43
    elif change == "overflow":
        for _ in range(129):
            twins.emit(twins.field, "object:state-changed:focused")
    elif change == "peer":
        ref = worker("paste_focus")["result"]
        assert ref
        replacement = Node("Shared", "frame", RECT)
        replacement.parent = twins.app
        twins.app.children[0] = replacement
        assert worker("paste_focus", ref=ref)["result"] is None
        return
    assert worker("paste_focus")["result"] is None


def test_only_transitioning_script_reply_has_a_monotonic_boundary(monkeypatch):
    from kwin_mcp import geometry

    def report(script, timeout, *, received_at):
        assert "workspace.activeWindow !== w" in script
        assert "workspace.activeWindow === w" in script
        received_at.append(12.5)
        return next(replies)

    replies = iter(['{"found":true,"transitioned":true}', '{"found":true,"transitioned":false}'])
    monkeypatch.setattr(geometry, "run_kwin_script", report)
    assert geometry.activate("target")["activated_at"] == 12.5
    assert "activated_at" not in geometry.activate("target")


@pytest.mark.parametrize("case", ["early_peer", "deactivated_source", "no_transition"])
def test_reordered_or_unconfirmed_history_is_not_a_match(twins, case):
    assert worker("prepare_activation")["result"]
    twins.now = 10.5
    if case == "early_peer":
        twins.emit(twins.peer)
    twins.windows[1]["active"] = True
    twins.now = 11.1
    if case == "deactivated_source":
        twins.emit(twins.frame, "window:deactivate")
    twins.emit(twins.frame)
    twins.field.states.append("focused")
    if case != "no_transition":
        worker("confirm_activation", activated_at=11.0)
    assert worker("paste_focus")["result"] is None


def test_unique_target_never_scans_even_with_many_children(twins, monkeypatch):
    twins.peer.name = "other"
    twins.frame.children.extend(Node("") for _ in range(1500))
    scans = []
    monkeypatch.setattr(ax, "_focused_descendants", lambda *args: scans.append(True))
    assert not worker("prepare_activation")["result"]
    assert not scans


def install_collection(twins, monkeypatch, match):
    for key, value in dict(
        StateSet=SimpleNamespace(new=list),
        MatchRule=SimpleNamespace(new=lambda *args: args),
        StateType=SimpleNamespace(FOCUSED="focused"),
        CollectionMatchType=SimpleNamespace(ALL="all", INVALID="invalid"),
        CollectionSortOrder=SimpleNamespace(CANONICAL="canonical"),
        Collection=SimpleNamespace(get_matches=match),
    ).items():
        monkeypatch.setattr(ax.Atspi, key, value, raising=False)
    for frame in (twins.frame, twins.peer):
        monkeypatch.setattr(frame, "get_collection_iface", lambda f=frame: f, raising=False)


def test_collection_two_matches_in_one_frame_refused(twins, monkeypatch):
    twins.activate()
    install_collection(
        twins, monkeypatch, lambda frame, *_: [twins.field] * 2 if frame is twins.frame else []
    )
    assert worker("paste_focus") == {"ok": True, "result": None, "reason": "multiple_focused"}


def test_empty_collection_cannot_skip_a_slow_preparation_walk(twins, monkeypatch):
    install_collection(twins, monkeypatch, lambda *_: [])
    original = Node.get_state_set

    def slow(node):
        twins.now += 0.0003
        return original(node)

    monkeypatch.setattr(Node, "get_state_set", slow)
    for frame in (twins.frame, twins.peer):
        frame.children.extend(Node("") for _ in range(2600))
    assert not worker("prepare_activation")["result"]
    assert 11 <= twins.now < 11.01
    assert not ax._ACTIVATION.target


def add_focus(frame, role, *states):
    child = Node("", role, states=["focused", *states], parent=frame)
    frame.children.append(child)
    return child


@pytest.fixture
def chrome(twins, monkeypatch):
    monkeypatch.setattr(twins.app, "get_toolkit_name", lambda: "Chrome", raising=False)
    install_collection(twins, monkeypatch, lambda *_: [])
    for frame in (twins.frame, twins.peer):
        add_focus(frame, "document web")
        add_focus(frame, "document-web")
    # Only explicit evidence links this retained dialog to the inactive twin.
    dialog = Node("", "dialog", states=["focused"], parent=twins.app)
    relation = SimpleNamespace(
        get_relation_type=lambda: SimpleNamespace(value_nick="popup-for"),
        get_n_targets=lambda: 1,
        get_target=lambda _: twins.peer,
    )
    monkeypatch.setattr(dialog, "get_relation_set", lambda: [relation], raising=False)
    twins.app.children.append(dialog)
    return twins


@pytest.mark.parametrize("role", ["entry", "document web", "document-web", "section"])
def test_empty_collection_with_persistent_document_focus(chrome, role):
    chrome.field.role = role
    if role != "entry":
        chrome.field.states.append("editable")
    chrome.activate()
    ref = worker("paste_focus")["result"]
    assert ref and ax._REFS.resolve(ref).accessible is chrome.field
    assert worker("paste_focus", ref=ref)["result"] == ref
    if role != "entry":
        chrome.field.states.remove("editable")
        assert worker("paste_focus", ref=ref)["result"] is None


@pytest.mark.parametrize("where", ["frame", "peer"])
def test_empty_collection_cannot_hide_existing_input_before_activation(chrome, where):
    add_focus(getattr(chrome, where), "entry")
    assert not worker("prepare_activation")["result"]
    assert not ax._ACTIVATION.target


@pytest.mark.parametrize("where", ["frame", "peer"])
@pytest.mark.parametrize("role", ["entry", "document web"])
def test_second_input_blocks_binding_and_recheck(chrome, where, role):
    chrome.activate()
    ref = worker("paste_focus")["result"]
    assert ref
    add_focus(getattr(chrome, where), role, "editable")
    assert worker("paste_focus")["reason"] == "multiple_focused"
    assert worker("paste_focus", ref=ref)["reason"] == "multiple_focused"


@pytest.mark.parametrize("role", ["dialog", "popup", "popup-menu", "menu", "menu item"])
def test_focused_overlay_vetoes_the_evidence_frame(chrome, role):
    chrome.activate()
    ref = worker("paste_focus")["result"]
    assert ref
    add_focus(chrome.frame, role)
    assert worker("paste_focus")["reason"] == "activation_conflict"
    assert worker("paste_focus", ref=ref)["reason"] == "activation_conflict"


def test_document_focus_does_not_authorize_a_peer_input(chrome):
    chrome.activate()
    chrome.field.states.remove("focused")
    assert worker("paste_focus")["reason"] == "focus_not_reported"
    chrome.peer_field.states.append("focused")
    assert worker("paste_focus")["reason"] == "activation_conflict"


@pytest.mark.parametrize("fault", ["missing_child", "truncated", "defunct", "late"])
def test_incomplete_peer_census_with_empty_collection_refuses(chrome, fault, monkeypatch):
    chrome.activate()
    if fault == "missing_child":
        chrome.peer.children.append(None)
    elif fault == "truncated":
        monkeypatch.setattr(chrome.peer, "get_child_count", lambda: 20001)
    elif fault == "defunct":
        chrome.peer_field.states.append("defunct")
    else:

        def late_count():
            chrome.now += 9
            return 0

        monkeypatch.setattr(chrome.field, "get_child_count", late_count)
    assert worker("paste_focus") == {"ok": True, "result": None, "reason": "focus_unreadable"}


@pytest.mark.parametrize("hidden", ["entry", "dialog"])
def test_partial_positive_cannot_mask_a_conflict(chrome, monkeypatch, hidden):
    chrome.activate()
    install_collection(
        chrome, monkeypatch, lambda frame, *_: [chrome.field] if frame is chrome.frame else []
    )
    add_focus(chrome.frame, hidden)
    assert worker("paste_focus")["result"] is None


def test_positive_documents_cannot_hide_an_editor(chrome, monkeypatch):
    chrome.activate()
    install_collection(chrome, monkeypatch, lambda frame, *_: frame.children[-2:])
    ref = worker("paste_focus")["result"]
    assert ref and ax._REFS.resolve(ref).accessible is chrome.field


def test_slow_fallback_stops_at_prepare_deadline(twins, monkeypatch):
    twins.peer.children.extend(Node("") for _ in range(2600))
    original = Node.get_child_at_index

    def slow(node, index):
        twins.now += 0.001
        return original(node, index)

    monkeypatch.setattr(Node, "get_child_at_index", slow)
    assert not worker("prepare_activation", deadline=10.3)["result"]
    assert twins.now < 10.31
    assert not ax._ACTIVATION.target


def test_late_prepare_reply_keeps_worker_and_cannot_answer_next_request(monkeypatch):
    import io
    import os

    engine = AutomationEngine()
    read, write = os.pipe()
    with os.fdopen(read, "rb") as stdout, os.fdopen(write, "wb", buffering=0) as replies:
        worker_proc = SimpleNamespace(stdout=stdout, stdin=io.BytesIO())
        monkeypatch.setattr(engine, "_ensure_atspi_worker", lambda *_: worker_proc)
        teardowns = []
        monkeypatch.setattr(engine, "_teardown_atspi_worker", lambda: teardowns.append(True))
        assert not engine._prepare_activation("target", ax.time.monotonic() + 0.02)
        replies.write(b'{"ok":true,"result":true}\n{"ok":true,"result":"resolved"}\n')
        assert engine._run_atspi("resolve", retry=False, timeout_s=0.2)["result"] == "resolved"
        assert not teardowns


@pytest.mark.parametrize("size", [100, 3000])
def test_drain_finite_burst_but_never_pass_a_pending_barrier(monkeypatch, size):
    queue = list(range(size))
    context = SimpleNamespace(pending=lambda: bool(queue), iteration=lambda _: queue.pop())
    monkeypatch.setattr(
        ax, "GLib", SimpleNamespace(MainContext=SimpleNamespace(default=lambda: context))
    )
    if size == 100:
        ax._drain_activation_events()
        assert not queue
    else:
        with pytest.raises(ax.ActivationRefusedError, match="activation_conflict"):
            ax._drain_activation_events()
        assert queue


def test_prepare_budget_includes_bus_probe(monkeypatch):
    import subprocess

    engine = AutomationEngine()
    monkeypatch.setattr(engine, "_session_env", dict)

    def blocked(cmd, **kwargs):
        assert 0 < kwargs["timeout"] <= 0.3
        raise subprocess.TimeoutExpired(cmd, kwargs["timeout"])

    monkeypatch.setattr(subprocess, "run", blocked)
    assert not engine._prepare_activation("target", ax.time.monotonic() + 0.3)


@pytest.mark.parametrize(
    "loss", ["missing", "early", "late", "unrelated", "deactivate", "active_zero"]
)
def test_native_event_fallback_requires_ordered_departure(twins, loss, monkeypatch):
    monkeypatch.setattr(twins.app, "get_toolkit_name", lambda: "Qt", raising=False)
    twins.windows[0]["active"] = True
    assert worker("prepare_activation")["result"]
    twins.windows[0]["active"] = False
    twins.windows[1]["active"] = True
    twins.now = 10.9 if loss == "early" else 11.1
    if loss == "unrelated":
        twins.emit(Node(""), "window:deactivate")
    elif loss in {"deactivate", "early"}:
        twins.emit(twins.peer, "window:deactivate")
    elif loss == "active_zero":
        twins.emit(twins.peer, "object:state-changed:active", 0)
    twins.now = 11.2
    twins.emit(twins.frame)
    if loss == "late":
        twins.emit(twins.peer, "window:deactivate")
    twins.field.states.append("focused")
    worker("confirm_activation", activated_at=11.0)
    reply = worker("paste_focus")
    assert bool(reply["result"]) == (loss in {"deactivate", "active_zero"})


@pytest.mark.parametrize("toolkit", ["Chrome", "Chromium", None])
@pytest.mark.parametrize("kind", ["window", "object:state-changed:active"])
@pytest.mark.parametrize("lagging", [True, False])
def test_event_only_peer_switch_refused(twins, monkeypatch, toolkit, kind, lagging):
    # P2/P3: Chrome processes an old target-to-peer switch after KWin has
    # switched back. P4: even a synchronized switch looks identical.
    monkeypatch.setattr(twins.app, "get_toolkit_name", lambda: toolkit, raising=False)
    twins.windows[0]["active"] = True
    old, new = (twins.frame, twins.peer) if lagging else (twins.peer, twins.frame)
    old.children[0].states.append("focused")
    prepared = worker("prepare_activation")["result"]
    twins.windows[0]["active"] = False
    twins.windows[1]["active"] = True
    twins.now = 11.1
    twins.emit(old, "window:deactivate" if kind == "window" else kind, 0)
    twins.emit(new, "window:activate" if kind == "window" else kind)
    old.children[0].states.remove("focused")
    new.children[0].states.append("focused")
    if prepared:
        worker("confirm_activation", activated_at=11.0)
    reply = worker("paste_focus")
    assert reply["result"] is None
    assert reply["reason"] == "activation_switch_required"
    assert prepared is False


@pytest.mark.parametrize("signal", ["peer", "focused", "active", "preexisting_active"])
def test_either_peer_or_excluded_frame_blocks_prepare(twins, signal):
    if signal == "peer":
        twins.windows[0]["active"] = True
    elif signal == "preexisting_active":
        twins.frame.states.append("active")
    elif signal == "active":
        twins.peer.states.append("active")
    else:
        twins.field.states.append("focused")
    assert worker("prepare_activation")["result"] is False
    assert not ax._ACTIVATION.target
    twins.windows[0]["active"] = False
    twins.windows[1]["active"] = True
    twins.peer.states.clear()
    if signal == "preexisting_active":
        twins.frame.states.remove("active")
    if signal == "peer":
        twins.emit(twins.peer)
        twins.peer_field.states.append("focused")
    else:
        twins.field.states[:] = ["focused"]
    assert worker("prepare_activation")["result"] is False
    assert worker("paste_focus")["reason"] == "activation_switch_required"
    twins.windows[1]["active"] = False
    twins.field.states.clear()
    twins.peer_field.states.clear()
    twins.activate()
    assert worker("paste_focus")["result"]


def test_refocusing_same_active_target_preserves_but_does_not_renew_epoch(twins):
    twins.activate()
    ref = worker("paste_focus")["result"]
    assert ref
    twins.now += 90
    assert not worker("prepare_activation")["result"]
    assert worker("paste_focus", ref=ref)["result"] == ref
    twins.now += 100
    assert worker("paste_focus", ref=ref)["result"] is None


@pytest.mark.parametrize("kind", ["window:activate", "object:state-changed:active"])
def test_repeated_positive_on_one_source_is_a_conflict(twins, kind):
    twins.activate(kind=kind)
    twins.emit(twins.frame, kind)
    assert worker("paste_focus")["reason"] == "activation_conflict"


@pytest.mark.parametrize("stamp", [9.99, 10.0])
def test_confirm_must_be_strictly_after_arm(twins, stamp):
    twins.activate(stamp=stamp)
    assert ax._ACTIVATION.confirmed is None
    assert worker("paste_focus")["reason"] == "activation_missing"


def test_prepared_peer_replaced_before_first_paste(twins):
    twins.activate()
    replacement = Node("Shared", "frame", RECT)
    replacement.parent = twins.app
    twins.app.children[0] = replacement
    assert worker("paste_focus")["result"] is None


@pytest.mark.parametrize("race", [False, True])
def test_gateway_activation_feeds_paste_only_with_consistent_prestate(twins, monkeypatch, race):
    engine = AutomationEngine()
    monkeypatch.setattr(engine, "_require_control", lambda: None)
    monkeypatch.setattr(
        engine, "_run_atspi", lambda op, **kw: ax._handle_request(dict(op=op, **kw))
    )
    other = kwin_window(99, "other", "Other", list(RECT))
    other["active"] = not race
    twins.windows.append(other)

    def query(req):
        if req["op"] == "activate_cas":
            other["active"] = False
            twins.windows[1]["active"] = True
            twins.now = 11.1
            if not race:
                twins.emit(twins.frame)
            twins.field.states.append("focused")
            return {
                "ok": True,
                "result": dict(
                    dispatch="confirmed",
                    focus=["next", "target"],
                    transitioned=True,
                    activated_at=11.0,
                ),
            }
        return {"ok": True, "result": dict(current="next", active="target")}

    monkeypatch.setattr(engine, "_run_kwin_query", query)
    reply = engine._window_focus_cas(
        dict(window_id="target", expected=["desk", "other"], deadline=18)
    )
    assert reply == {"dispatch": "confirmed", "focus": ["next", "target"]}
    if race:
        assert ax._ACTIVATION.confirmed is None
    else:
        ref = worker("paste_focus")["result"]
        assert ref and worker("paste_focus", ref=ref)["result"] == ref


def test_collection_cannot_supply_a_foreign_document(chrome, monkeypatch):
    chrome.activate()
    doc = chrome.frame.children[-1]
    doc.parent = chrome.peer
    install_collection(chrome, monkeypatch, lambda f, *_: [doc] if f is chrome.frame else [])
    assert worker("paste_focus")["reason"] == "focus_unreadable"


def test_collection_conflict_short_circuits_the_walk(twins, monkeypatch):
    twins.activate()
    extra = add_focus(twins.frame, "entry")
    install_collection(
        twins, monkeypatch, lambda f, *_: [twins.field, extra] if f is twins.frame else []
    )
    monkeypatch.setattr(twins.frame, "get_child_count", lambda: pytest.fail("walked"))
    assert worker("paste_focus")["reason"] == "multiple_focused"


@pytest.mark.parametrize("role", ["text", "password text", "edit bar", "paragraph"])
def test_accepted_text_roles_count_even_without_editable_state(chrome, role):
    chrome.field.role = role
    chrome.activate()
    ref = worker("paste_focus")["result"]
    assert ref and ax._REFS.resolve(ref).accessible is chrome.field
    add_focus(chrome.peer, role)
    assert worker("paste_focus", ref=ref)["reason"] == "multiple_focused"


def test_document_only_peer_switch_still_needs_a_distinct_start(chrome):
    # No editable prestate to mask a missing peer-switch barrier.
    chrome.windows[0]["active"] = True
    prepared = worker("prepare_activation")["result"]
    chrome.windows[0]["active"] = False
    chrome.windows[1]["active"] = True
    chrome.now = 11.1
    chrome.emit(chrome.peer, "window:deactivate")
    chrome.emit(chrome.frame)
    chrome.field.states.append("focused")
    if prepared:
        worker("confirm_activation", activated_at=11.0)
    assert worker("paste_focus")["reason"] == "activation_switch_required"
    assert not prepared


def test_each_check_queries_both_candidates_and_walks_to_the_entry(chrome, monkeypatch):
    calls = []

    def match(frame, rule, order, count, traverse):
        calls.append((frame, rule[0], rule[1], order, count, traverse))
        return []

    install_collection(chrome, monkeypatch, match)
    branch = chrome.field
    for _ in range(6):
        branch = Node("", children=[branch])
    chrome.frame.children[0] = branch
    branch.parent = chrome.frame
    chrome.activate()
    ref = worker("paste_focus")["result"]
    assert ref and ax._REFS.resolve(ref).depth == 8
    for _ in range(2):
        assert worker("paste_focus", ref=ref)["result"] == ref
    assert (
        calls
        == [
            (frame, ["focused"], "all", "canonical", 2, True)
            for frame in (chrome.peer, chrome.frame)
        ]
        * 4
    )


def test_collection_hit_missing_from_walk_refuses(twins, monkeypatch):
    twins.activate()
    detached = Node("", "entry", states=["focused"], parent=twins.frame)
    install_collection(
        twins, monkeypatch, lambda frame, *_: [detached] if frame is twins.frame else []
    )
    assert worker("paste_focus")["reason"] == "focus_unreadable"


@pytest.mark.parametrize("toolkit", ["Qt", "GTK", "gtk+", "Gecko", "unknown", None])
@pytest.mark.parametrize("role", ["document-web", "panel"])
def test_structural_focus_excludes_preparation_candidate(twins, monkeypatch, toolkit, role):
    monkeypatch.setattr(twins.app, "get_toolkit_name", lambda: toolkit, raising=False)
    add_focus(twins.peer, role)
    prepared = worker("prepare_activation")["result"]
    if toolkit in ("Qt", "GTK", "gtk+"):
        assert prepared and ax._ACTIVATION.candidates == [twins.frame]
    else:
        assert not prepared and not ax._ACTIVATION.target


@pytest.mark.parametrize("toolkit", ["Qt", "GTK", "gtk+", "Gecko", "unknown", None])
def test_structural_focus_in_peer_blocks_input(twins, monkeypatch, toolkit):
    monkeypatch.setattr(twins.app, "get_toolkit_name", lambda: toolkit, raising=False)
    twins.activate()
    ref = worker("paste_focus")["result"]
    assert ref
    add_focus(twins.peer, "document web")
    assert worker("paste_focus", ref=ref)["result"] is None
    assert worker("paste_focus")["result"] is None


@pytest.mark.parametrize("owner", ["field", "frame", "missing", "ambiguous"])
def test_twin_overlay_requires_unambiguous_background_owner(chrome, monkeypatch, owner):
    chrome.activate()
    ref = worker("paste_focus")["result"]
    assert ref
    dialog = chrome.app.children[-1]
    relation = dialog.get_relation_set()[0]
    if owner == "missing":
        monkeypatch.setattr(dialog, "get_relation_set", lambda: [])
    elif owner == "ambiguous":
        relation.get_n_targets = lambda: 2
        relation.get_target = lambda i: (chrome.peer, chrome.frame)[i]
    else:
        relation.get_target = lambda _: getattr(chrome, owner)
    assert worker("paste_focus", ref=ref)["result"] is None
    assert worker("paste_focus")["result"] is None


@pytest.mark.parametrize(
    "case",
    [
        "insert",
        "selection",
        "unchanged",
        "unexpected",
        "same_selection",
        "password",
        "protected",
        "unreadable",
        "foreign_field",
        "wrong_position",
        "dropdown",
        "early_dropdown",
        "mid_scan_dropdown",
        "mid_scan_other_dropdown",
        "mid_scan_extra_dropdown",
        "atspi_dropdown",
        "other_dropdown",
        "focused_dropdown",
        "kwin_dropdown",
        "unowned_popup",
        "dropdown_no_change",
        "late_change",
    ],
)
def test_bound_field_readback_and_dropdown(chrome, monkeypatch, case):
    chrome.activate()
    field = chrome.field
    field.text = "axb" if case == "same_selection" else "a_b"
    start = field.text
    selected = case in {"selection", "same_selection"}
    text = ax.Atspi.Text
    monkeypatch.setattr(text, "get_n_selections", lambda _: int(selected), raising=False)
    monkeypatch.setattr(text, "get_caret_offset", lambda _: 1, raising=False)
    monkeypatch.setattr(
        text,
        "get_selection",
        lambda *_: SimpleNamespace(start_offset=1, end_offset=2),
        raising=False,
    )
    if case in {"password", "protected"}:
        if case == "password":
            field.role = "password text"
        else:
            field.states.append("protected")
        monkeypatch.setattr(text, "get_character_count", lambda _: pytest.fail("password read"))
    if case == "unreadable":
        monkeypatch.setattr(field, "get_text_iface", lambda: None)
    if case == "kwin_dropdown":
        field.states.append("supports-autocompletion")
    if case == "late_change":
        # Simulate an input that first updated as expected, then changed during release.
        original = text.get_text

        def observe(reader, begin, end):
            result = original(reader, begin, end)
            if result == "ax_b":
                field.text = start
            return result

        monkeypatch.setattr(text, "get_text", observe)

    def disturb(_view):
        if case == "foreign_field":
            chrome.peer_field.text = "ax_b"
        elif case not in {"unchanged", "dropdown_no_change", "early_dropdown"}:
            field.text = {"unexpected": "changed", "wrong_position": "a_bx"}.get(
                case, "axb" if selected else "ax_b"
            )
        if "dropdown" in case or case == "unowned_popup":
            popup = kwin_window(42, "suggestions", "", [0, 0, 856, 88])
            popup.update(popup=True, normal=False, transient=True, transientFor="target")
            if case != "atspi_dropdown":
                chrome.windows.append(popup)
            if case in {"kwin_dropdown", "unowned_popup"}:
                return
            top = Node("", "list box", (0, 0, 856, 88), parent=chrome.app)
            owner = chrome.peer_field if "other_dropdown" in case else field
            relation = SimpleNamespace(
                get_relation_type=lambda: SimpleNamespace(value_nick="popup-for"),
                get_n_targets=lambda: 1,
                get_target=lambda _: owner,
            )
            monkeypatch.setattr(top, "get_relation_set", lambda: [relation], raising=False)
            chrome.app.children.append(top)
            if case.startswith("mid_scan"):
                chrome.windows.pop()
                chrome.app.children.pop()

                def snapshots():
                    yield list(chrome.windows), ""
                    chrome.windows.append(popup)
                    chrome.app.children.append(top)
                    if case == "mid_scan_extra_dropdown":
                        chrome.windows.append(kwin_window(42, "new", "", [0, 0, 500, 200]))
                    for _ in range(3):
                        yield list(chrome.windows), ""

                monkeypatch.setattr(ax, "_kwin_windows", iter(snapshots()).__next__)
            if case == "focused_dropdown":
                add_focus(top, "entry")

    early = case == "early_dropdown"
    reply, keys = run_paste(chrome, monkeypatch, "ctrl" if early else "v", disturb)
    ctrl, vee = inputs.chord_keycodes("ctrl+v")
    if early:
        assert reply["dispatch"] == "rejected"
        assert keys == [(ctrl, 1), (ctrl, 0)]
    else:
        assert keys == [(ctrl, 1), (vee, 1), (vee, 0), (ctrl, 0)]
        verified = case in {
            "insert",
            "selection",
            "dropdown",
            "kwin_dropdown",
            "mid_scan_dropdown",
            "atspi_dropdown",
        }
        assert reply["dispatch"] == ("confirmed" if verified else "uncertain")
        if verified and "dropdown" in case:
            assert reply["subreason"] == "post_focus_target_popup_tolerated"
        elif verified:
            assert "subreason" not in reply
        if case == "unreadable":
            assert reply["subreason"] == "expected_missing"
        if case == "late_change":
            assert reply["subreason"] == "digest_mismatch"
        if case == "mid_scan_extra_dropdown":
            assert reply["subreason"] == "post_focus"


def test_focus_change_during_pre_key_text_read_refuses(chrome, monkeypatch):
    chrome.activate()
    chrome.field.text = "ab"
    text = ax.Atspi.Text
    monkeypatch.setattr(text, "get_n_selections", lambda _: 0, raising=False)
    monkeypatch.setattr(text, "get_caret_offset", lambda _: 1, raising=False)

    def read(*_args):
        chrome.field.states.clear()
        return "ab"

    monkeypatch.setattr(text, "get_text", read)
    reply, keys = run_paste(chrome, monkeypatch, "v", lambda _: None)
    assert reply["dispatch"] == "rejected"
    assert not keys


def test_late_ctrl_guard_cannot_answer_next_request(monkeypatch):
    import io
    import os

    engine = AutomationEngine()
    read, write = os.pipe()
    with os.fdopen(read, "rb") as stdout, os.fdopen(write, "wb", buffering=0) as replies:
        proc = SimpleNamespace(stdout=stdout, stdin=io.BytesIO())
        monkeypatch.setattr(engine, "_atspi_proc", proc)
        monkeypatch.setattr(engine, "_ensure_atspi_worker", lambda *_: pytest.fail("worker probe"))
        monkeypatch.setattr(
            engine, "_teardown_atspi_worker", lambda: pytest.fail("worker teardown")
        )
        end = ax.time.monotonic() + 0.02
        result = engine._run_atspi("paste_guard", retry=False, timeout_s=0.02, deadline=end)
        assert result == {"ok": True, "result": False, "reason": "deadline_expired"}
        sent = proc.stdin.getvalue()
        assert sent
        assert (
            engine._paste_guard_failure("target", "desk", "ref", end + 1) == "window_query_failed"
        )
        assert proc.stdin.getvalue() == sent
        replies.write(b'{"ok":true,"result":true}\n{"ok":true,"result":"resolved"}\n')
        monkeypatch.setattr(engine, "_ensure_atspi_worker", lambda *_: proc)
        assert engine._run_atspi("resolve", retry=False, timeout_s=0.2)["result"] == "resolved"


def test_ctrl_guard_is_bound_to_one_full_check(chrome, monkeypatch):
    from kwin_mcp import geometry

    monkeypatch.setattr(geometry, "paste_snapshot", lambda _: ("desk", "target", chrome.windows))
    chrome.activate()
    ref = worker("paste_focus")["result"]
    assert ref
    assert worker("paste_focus", ref=ref, insert="x")["result"] == ref
    assert worker("paste_guard", ref=ref, deadline=11.6, workspace="desk")["result"]
    assert not worker("paste_guard", ref=ref, deadline=11.6, workspace="desk")["result"]


@pytest.mark.parametrize(
    "case",
    [
        "attached",
        "branched",
        "branched_focus",
        "orphan",
        "reverse_only",
        "web_wrapped",
        "web_proxy",
        "removed",
        "removed_focused",
        "reordered",
        "removed_mapped",
        "foreign_tooltip",
        "controlled",
        "stolen",
        "peer",
        "foreign",
        "foreign_unparented",
        "unlinked_accessible",
        "extra_window",
        "reparented",
        "wrong_owner",
        "unlinked",
        "active",
        "protected",
        "mismatch",
        "inline",
        "wrapper",
        "other_child",
        "late_focus",
    ],
)
def test_omnibox_after_v(chrome, monkeypatch, case):
    field = chrome.field
    field.states.extend(["editable", "supports-autocompletion"])
    combo = Node("", "combo box", children=[field])
    toolbar = Node(
        "",
        "document web" if case.startswith("web_") else "tool bar",
        children=[combo],
        parent=chrome.frame,
    )
    chrome.frame.children[0] = toolbar
    # Chrome retains unmapped, showing frames and reports document-local focus.
    chrome.app.children.append(Node("", "frame", (0, 0, 856, 89), parent=chrome.app))
    chrome.activate()
    # The fresh omnibox exposes Text even before it contains any characters.
    field.text = ""
    monkeypatch.setattr(field, "get_text_iface", lambda: SimpleNamespace(text=field.text))
    monkeypatch.setattr(ax.Atspi.Text, "get_n_selections", lambda _: 0, raising=False)
    monkeypatch.setattr(ax.Atspi.Text, "get_caret_offset", lambda _: 0, raising=False)

    def link(source, kind, target):
        relation = SimpleNamespace(
            get_relation_type=lambda: SimpleNamespace(value_nick=kind),
            get_n_targets=lambda: 1,
            get_target=lambda _: target,
        )
        monkeypatch.setattr(source, "get_relation_set", lambda: [relation], raising=False)

    def disturb(_view):
        field.text = "x" if case != "mismatch" else "abc"
        if case.startswith("removed"):
            chrome.app.children.pop({"removed_focused": -2, "removed_mapped": 0}.get(case, -1))
            return
        if case == "reordered":
            chrome.app.children.reverse()
            return
        if case == "reparented":
            toolbar.children[0] = Node("", "combo box", children=[field], parent=toolbar)
            return
        if case == "extra_window":
            chrome.windows.append(kwin_window(42, "extra", "", [0, 0, 320, 240]))
            return
        if case in {"inline", "wrapper", "other_child", "peer", "web_proxy"}:
            field.states.remove("focused")
            if case in {"wrapper", "web_proxy"}:
                combo.states.append("focused")
            elif case == "peer":
                add_focus(toolbar, "entry", "editable")
            else:
                add_focus(field, "static" if case == "inline" else "entry")
            return
        popup = kwin_window(
            43 if case.startswith("foreign") else 42, "suggestions", "", [0, 0, 856, 218]
        )
        popup.update(popup=True, normal=False, transient=True, transientFor="target")
        chrome.windows.append(popup)
        if case.startswith("foreign"):
            if case == "foreign_tooltip":
                popup["tooltip"] = True
            if case == "foreign_unparented":
                popup["transientFor"] = ""
            return
        row = Node("", "list item")
        options = Node("", "list box", children=[row])
        top = Node("", "frame", (0, 0, 856, 218), [Node("", children=[options])], parent=chrome.app)
        chrome.app.children.append(top)
        if case.startswith("branched") or case == "orphan":
            chrome.windows.pop()
            panel = top.children[0]
            panel.children.insert(0, Node("", "panel", parent=panel))
            if case == "branched_focus":
                panel.children[0].states.append("focused")
            if case == "orphan":
                panel.children.pop()
        if case not in {"unlinked", "unlinked_accessible", "reverse_only"}:
            link(field, "controller-for", options)
        if case == "unlinked_accessible":
            chrome.windows.pop()
        elif case == "controlled":
            link(field, "controller-for", options)
        elif case != "unlinked":
            link(options, "popup-for", chrome.peer_field if case == "wrong_owner" else field)
        if case == "stolen":
            field.states.remove("focused")
            row.states.append("focused")
        if case == "active":
            top.states.append("active")
        if case == "protected":
            field.states.append("protected")
        if case == "late_focus":
            original = ax.Atspi.Text.get_text

            def steal(*args):
                row.states.append("focused")
                return original(*args)

            monkeypatch.setattr(ax.Atspi.Text, "get_text", steal)

    reply, keys = run_paste(chrome, monkeypatch, "v", disturb)
    assert len(keys) == 4
    if case in {"attached", "controlled", "inline", "wrapper", "branched", "removed"}:
        assert reply["dispatch"] == "confirmed"
        assert "final_readback" in reply["timings_ms"]
        if case in {"attached", "controlled", "branched"}:
            assert reply["subreason"] == "post_focus_target_popup_tolerated"
        elif case != "removed":
            assert reply["post_focus_detail"] == "field_ancestry"
    else:
        assert reply["dispatch"] == "uncertain"
        if case in {"mismatch", "protected"}:
            assert reply["subreason"] == (
                "digest_mismatch" if case == "mismatch" else "observed_missing"
            )
            assert reply["post_focus_detail"] == "target_popup_tolerated"
        else:
            assert reply["subreason"] == "post_focus"
            if case == "foreign_tooltip":
                assert reply["post_focus_detail"] == "popup_foreign_tooltip"
            assert reply["post_focus_detail"] in {
                "activation_mismatch",
                "popup_foreign_tooltip",
                "popup_foreign",
                "popup_focused",
                "popup_unlinked",
                "activation_conflict",
                "focus_changed",
                "focus_unmapped",
                "focus_not_reported",
                "frame_changed",
            }
            assert "final_readback" not in reply["timings_ms"]


@pytest.mark.parametrize(
    ("page", "combo", "mode"),
    [
        (True, True, "mirror"),
        (True, False, "mirror"),
        *(
            (page, True, mode)
            for page in (True, False)
            for mode in ("stale_atspi", "honest_focus_then_back")
        ),
    ],
)
def test_removed_top_cannot_hide_a_misdirected_paste(chrome, monkeypatch, page, combo, mode):
    field = chrome.field
    field.states.extend(["editable", "supports-autocompletion"])
    field.text = "ab"
    holder = Node("", "combo box", children=[field]) if combo else field
    other = Node("", "entry", states=["editable"])
    container = Node(
        "",
        "document web" if page else "tool bar",
        children=[holder, other],
        parent=chrome.frame,
    )
    chrome.frame.children[0] = container
    entry = Node("", "entry", states=["editable"])
    removed = Node(
        "",
        "frame",
        (0, 0, 856, 89),
        parent=chrome.app,
        children=[] if mode == "mirror" else [Node("", "panel", children=[entry])],
    )
    chrome.app.children.append(removed)
    chrome.activate()
    monkeypatch.setattr(ax.Atspi.Text, "get_n_selections", lambda _: 0, raising=False)
    monkeypatch.setattr(ax.Atspi.Text, "get_caret_offset", lambda _: 1, raising=False)

    def divert(_view):
        # D targets another page field. E targets the closing top after the held guard.
        destination = other if mode == "mirror" else entry
        if mode == "honest_focus_then_back":
            field.states.remove("focused")
            destination.states.append("focused")
        destination.text = "x"
        field.text = "axb"
        chrome.app.children.remove(removed)
        if mode == "honest_focus_then_back":
            field.states.append("focused")

    reply, keys = run_paste(chrome, monkeypatch, "v", divert)
    assert len(keys) == 4 and field.text == "axb"
    assert reply["dispatch"] == "uncertain"
    assert reply["subreason"] == "post_focus"
    assert reply["post_focus_detail"] == "popup_unlinked"


def test_post_v_editor_veto_survives_until_final_readback(chrome, monkeypatch):
    field = chrome.field
    field.states.extend(["editable", "supports-autocompletion"])
    field.text = "ab"
    top = Node("", "frame", (0, 0, 856, 89), parent=chrome.app)
    chrome.app.children.append(top)
    chrome.activate()
    monkeypatch.setattr(ax.Atspi.Text, "get_n_selections", lambda _: 0, raising=False)
    monkeypatch.setattr(ax.Atspi.Text, "get_caret_offset", lambda _: 1, raising=False)
    presses = 0

    def on_press():
        nonlocal presses
        presses += 1
        if presses == 2:
            top.children.append(Node("", "entry", states=["editable"], parent=top))
            field.text = "axb"

    def remove(_view):
        chrome.app.children.remove(top)

    reply, keys = run_paste(chrome, monkeypatch, "release", remove, on_press=on_press)
    assert len(keys) == 4 and top not in chrome.app.children
    assert reply["dispatch"] == "uncertain"
    assert reply["subreason"] == "final_focus"
    assert reply["post_focus_detail"] == "popup_unlinked"


@pytest.mark.parametrize("change", ["add", "remove"])
@pytest.mark.parametrize(
    "case",
    [
        "alert",
        "live",
        "native",
        "focused",
        "modal",
        "late_control",
        "mismatch",
        "foreign",
        "button",
        "focusable",
        "mapped",
        "editable",
        "duplicate",
    ],
)
def test_page_announcement(chrome, monkeypatch, change, case):
    field = chrome.field
    field.states.append("editable")
    field.text = "ab"
    document = Node("", "document web", children=[field], parent=chrome.frame)
    chrome.frame.children[0] = document
    leaf = Node("", "button" if case == "button" else "static")
    if case in {"focusable", "editable", "focused"}:
        leaf.states.append(case)
    top = Node(
        "",
        "section" if case == "live" else "alert",
        RECT if case == "mapped" else (0, 0, 562, 122),
        children=[leaf],
        parent=chrome.app,
    )
    if case == "modal":
        top.states.append("modal")
    attrs = {"live": "polite"} if case == "live" else {"xml-roles": "alert"}
    monkeypatch.setattr(top, "get_attributes", lambda: attrs, raising=False)
    foreign = Node("", "document web", parent=chrome.peer)
    relation = SimpleNamespace(
        get_relation_type=lambda: SimpleNamespace(value_nick="node-child-of"),
        get_n_targets=lambda: 1,
        get_target=lambda _: foreign if case == "foreign" else document,
    )
    if case != "native":
        monkeypatch.setattr(top, "get_relation_set", lambda: [relation], raising=False)
    copies = [top] * (2 if case == "duplicate" else 1)
    if change == "remove":
        chrome.app.children.extend(copies)
    chrome.activate()
    monkeypatch.setattr(ax.Atspi.Text, "get_n_selections", lambda _: 0, raising=False)
    monkeypatch.setattr(ax.Atspi.Text, "get_caret_offset", lambda _: 1, raising=False)

    def disturb(_view):
        field.text = "abc" if case == "mismatch" else "axb"
        if change == "add":
            chrome.app.children.extend(copies)
        else:
            del chrome.app.children[-len(copies) :]

    if case == "late_control":
        presses = 0

        def on_press():
            nonlocal presses
            presses += 1
            if presses == 2:
                field.text = "axb"
                if change == "add":
                    chrome.app.children.append(top)
                else:
                    leaf.states.append("focusable")

        def release(_view):
            if change == "remove":
                chrome.app.children.remove(top)
            else:
                leaf.states.append("focusable")

        reply, keys = run_paste(chrome, monkeypatch, "release", release, on_press=on_press)
        assert reply["subreason"] == ("final_focus" if change == "remove" else "post_focus")
    else:
        reply, keys = run_paste(chrome, monkeypatch, "v", disturb)
    assert reply["dispatch"] != "confirmed"
    if case in {"alert", "live"}:
        assert len(keys) == 4
        assert reply["post_focus_detail"] == "popup_unlinked"


@pytest.mark.parametrize(
    "detail,reason",
    [
        ("deadline_expired", "deadline_expired"),
        ("window_query_failed", "window_query_failed"),
        ("window_not_focused", "window_not_focused"),
        ("private fixture", None),
    ],
)
def test_worker_guard_reason_allowlist(monkeypatch, detail, reason):
    def refuse(*_):
        raise ax.ActivationRefusedError(detail)

    monkeypatch.setattr(ax._REFS, "paste_guard", ("target", "ref", refuse))
    reply = worker("paste_guard", window_id="target", ref="ref", deadline=12.0, workspace="desk")
    assert reply == {"ok": True, "result": False, **({"reason": reason} if reason else {})}
