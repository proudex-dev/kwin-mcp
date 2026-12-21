"""Window-bound paste with multiple same-process browser frames."""

from types import SimpleNamespace

import pytest

from kwin_mcp import accessibility
from kwin_mcp import input as inputs
from kwin_mcp.editable_text import paste_focus

from ._atspi_tree import Node, install, kwin_window
from .test_activation_binding import run_paste

RECT = (0, 0, 800, 600)
TARGET = {"window_id": "target"}


@pytest.fixture(params=["duplicate", "sibling"])
def browser(monkeypatch, request):
    field = Node("Field", "entry", states=["focused"])
    name = "Shared" if request.param == "duplicate" else "Unique"
    frame = Node(name, "frame", RECT, [field], states=["active", "showing"])
    other = Node("Shared", "frame", RECT)
    app = Node(
        "Browser", "application", children=[other, frame, Node("Shared", "frame", RECT)], pid=42
    )
    windows = [
        kwin_window(42, "other", "Shared", list(RECT)),
        kwin_window(42, "target", name, list(RECT), active=True),
        kwin_window(42, "third", "Shared", list(RECT)),
    ]
    windows[1]["desktops"] = ["d4"]
    install(monkeypatch, [app], windows)
    if request.param == "duplicate":
        tracker = accessibility.ActivationTracker()
        monkeypatch.setattr(accessibility, "_ACTIVATION", tracker)
        now = accessibility.time.monotonic()
        tracker.arm("target", 42, app, list(app.children))
        tracker.started = now - 0.2
        tracker.confirm("target", now - 0.1)
        tracker.receive(SimpleNamespace(type="window:activate", source=frame))
    return windows, frame, other, field


def test_only_paste_can_bind_and_recheck_the_active_frame(browser):
    ref = paste_focus(TARGET)
    assert ref
    assert paste_focus({**TARGET, "ref": ref}) == ref
    assert paste_focus({"window_id": "other"}) is None
    info = accessibility._resolve_refs([ref])[0].info
    assert info is not None and info.window_id is None
    assert not accessibility._walk(
        accessibility._Criteria(states=("focused",)),
        accessibility._WalkLimits(windows=frozenset({"target"})),
    )


@pytest.mark.parametrize("change", ["field", "frame", "kwin", "stale"])
def test_recheck_never_rebinds_on_focus_loss(browser, change):
    windows, frame, other, field = browser
    ref = paste_focus(TARGET)
    assert ref
    if change == "field":
        field.states.clear()
    elif change == "frame":
        frame.states.clear()
        other.states.append("active")
    elif change == "kwin":
        windows[1]["active"] = False
        windows[0]["active"] = True
    else:
        field.states.append("defunct")
    assert paste_focus({**TARGET, "ref": ref}) is None


@pytest.mark.parametrize(
    "failure", ["inactive", "multiple", "size", "caption", "unnamed", "fields", "kwin", "hidden"]
)
def test_ambiguous_paste_requires_independent_active_and_focus_evidence(browser, failure):
    windows, frame, other, _ = browser
    if failure == "inactive":
        frame.states.clear()
    elif failure == "multiple":
        other.states.append("active")
    elif failure == "size":
        frame.rect = (0, 0, 600, 400)
    elif failure == "caption":
        frame.name = "Unrelated"
    elif failure == "unnamed":
        frame.name = ""
    elif failure == "hidden":
        frame.states.remove("showing")
    elif failure == "fields":
        frame.children.append(Node("Other", "entry", states=["focused"]))
    else:
        windows[0]["active"] = True
    assert paste_focus(TARGET) is None


def test_activation_change_during_walk_invalidates_mapping(browser, monkeypatch):
    windows, *_ = browser
    after = [dict(w, active=w["id"] == "other") for w in windows]
    snapshots = iter((windows, after))
    monkeypatch.setattr(accessibility, "_kwin_windows", lambda: (next(snapshots), ""))
    assert paste_focus(TARGET) is None


def test_frame_change_during_walk_invalidates_mapping(browser, monkeypatch):
    windows, frame, other, _ = browser

    def snapshots():
        yield windows, ""
        frame.states.clear()
        other.states.append("active")
        yield windows, ""

    monkeypatch.setattr(accessibility, "_kwin_windows", iter(snapshots()).__next__)
    assert paste_focus(TARGET) is None


def test_first_active_frame_with_focus_is_insufficient(browser):
    _, frame, _, _ = browser
    # The first active frame matches the target and has the only focused field.
    frame.parent.children[-1].states.append("active")
    assert paste_focus(TARGET) is None


def test_failed_second_frame_read_preserves_refs(browser, monkeypatch):
    windows, frame, *_ = browser
    ref = paste_focus(TARGET)
    assert ref

    def unavailable():
        raise RuntimeError("frame vanished")

    def snapshots():
        yield windows, ""
        patch.setattr(frame, "get_name", unavailable)
        yield windows, ""

    with monkeypatch.context() as patch:
        patch.setattr(accessibility, "_kwin_windows", iter(snapshots()).__next__)
        assert paste_focus({**TARGET, "ref": ref}) is None
    assert paste_focus({**TARGET, "ref": ref}) == ref


@pytest.mark.parametrize("seconds_per_node, expected", [(0.00035, True), (0.0006, False)])
def test_large_tree_keeps_a_finite_full_walk(browser, monkeypatch, seconds_per_node, expected):
    _, frame, _, field = browser
    frame.children = [Node("") for _ in range(18000)] + [field]
    now = accessibility.time.monotonic()
    original = Node.get_state_set

    def delayed(node):
        nonlocal now
        now += seconds_per_node
        return original(node)

    monkeypatch.setattr(Node, "get_state_set", delayed)
    monkeypatch.setattr(accessibility.time, "monotonic", lambda: now)
    ref = paste_focus(TARGET)
    assert bool(ref) is expected
    if ref:
        assert paste_focus({**TARGET, "ref": ref}) == ref
        assert paste_focus({**TARGET, "ref": ref, "deadline": now + 2}) is None


@pytest.mark.parametrize(
    "reason",
    [
        "focus_unmapped",
        "ambiguous_frames",
        "focus_not_reported",
        "multiple_focused",
        "focus_unreadable",
    ],
)
def test_worker_reports_only_a_fixed_reason(browser, reason):
    _, frame, other, field = browser
    if reason == "ambiguous_frames":
        other.states.append("active")
        if frame.name == other.name:
            reason = "activation_conflict"
    elif reason == "focus_unmapped":
        frame.rect = None
        frame.parent.children = [frame]
    elif reason == "focus_not_reported":
        field.states.clear()
    elif reason == "multiple_focused":
        frame.children.append(Node("", "entry", states=["focused"]))
    else:
        frame.children.extend(Node("") for _ in range(20000))
    reply = accessibility._handle_request({"op": "paste_focus", **TARGET})
    assert reply == {"ok": True, "result": None, "reason": reason}


@pytest.mark.parametrize("single", [True, False])
@pytest.mark.parametrize("change", ["dialog", "second", "unreadable", "moved", "inactive"])
def test_ordinary_paste_rechecks_unique_input(monkeypatch, single, change):
    field = Node("", "entry", states=["focused"])
    doc = Node("", "document web", children=[field], states=["focused"])
    frame = Node("A", "frame", RECT, [doc])
    app = Node("", "application", children=[frame], pid=42)
    monkeypatch.setattr(app, "get_toolkit_name", lambda: "Chromium", raising=False)
    windows = [kwin_window(42, "target", "A", list(RECT), active=True)]
    if not single:
        app.children.append(Node("B", "frame", RECT, parent=app))
        windows.append(kwin_window(42, "peer", "B", list(RECT)))
    install(monkeypatch, [app], windows)
    ref = paste_focus(TARGET)
    assert ref and accessibility._REFS.resolve(ref).accessible is field
    assert paste_focus({**TARGET, "ref": ref}) == ref
    if change == "dialog":
        frame.children.append(Node("", "dialog", states=["focused"], parent=frame))
    elif change == "second":
        doc.states.append("editable")
    elif change == "unreadable":
        monkeypatch.setattr(frame, "get_child_at_index", lambda _: None)
    elif change == "inactive":
        windows[0]["active"] = False
    else:
        field.parent = app
    assert paste_focus({**TARGET, "ref": ref}) is None
    assert paste_focus(TARGET) is None


@pytest.mark.parametrize("role", ["button", "document web", "panel", "dialog"])
def test_non_input_cannot_be_a_paste_target(browser, role):
    *_, field = browser
    field.role = role
    assert paste_focus(TARGET) is None


@pytest.fixture
def ordinary(monkeypatch):
    field = Node("", "entry", states=["focused"])
    frame = Node("A", "frame", RECT, [field])
    app = Node("", "application", children=[frame], pid=42)
    windows = [kwin_window(42, "target", "A", list(RECT), active=True)]
    install(monkeypatch, [app], windows)
    return SimpleNamespace(app=app, frame=frame, field=field, windows=windows)


def test_unique_mapping_loses_kwin_activation_during_walk(ordinary, monkeypatch):
    before = ordinary.windows
    after = [dict(before[0], active=False)]
    snapshots = iter((before, after))
    monkeypatch.setattr(accessibility, "_kwin_windows", lambda: (next(snapshots), ""))
    assert paste_focus(TARGET) is None


def test_unique_replacement_cannot_reuse_still_focused_ref(ordinary):
    ref = paste_focus(TARGET)
    assert ref
    # The detached proxy still reports focus. Only the replacement is in the tree.
    replacement = Node("", "entry", states=["focused"], parent=ordinary.frame)
    ordinary.frame.children[:] = [replacement]
    assert paste_focus({**TARGET, "ref": ref}) is None


@pytest.mark.parametrize("toolkit", ["Qt", "GTK", "Gecko", "unknown", None, "Chrome", "Chromium"])
@pytest.mark.parametrize("role", ["document web", "document", "panel", "section"])
def test_only_chromium_web_documents_allow_concurrent_focus(ordinary, monkeypatch, toolkit, role):
    monkeypatch.setattr(ordinary.app, "get_toolkit_name", lambda: toolkit, raising=False)
    ref = paste_focus(TARGET)
    assert ref
    frame = ordinary.frame
    frame.children.append(Node("", role, states=["focused"], parent=frame))
    allowed = toolkit in ("Chrome", "Chromium") and role == "document web"
    assert bool(paste_focus({**TARGET, "ref": ref})) == allowed
    assert bool(paste_focus(TARGET)) == allowed


@pytest.mark.parametrize("role", ["popup-menu", "menu", "dialog", "list", "list box", "alert"])
def test_only_input_focused_below_overlay(ordinary, role):
    ref = paste_focus(TARGET)
    assert ref
    frame = ordinary.frame
    frame.children[:] = [Node("", role, children=[ordinary.field], parent=frame)]
    assert paste_focus({**TARGET, "ref": ref}) is None
    assert paste_focus(TARGET) is None


@pytest.mark.parametrize("role", ["popup", "menu", "dialog", "list-box", "window", "panel"])
@pytest.mark.parametrize("states", [["active"], ["focused"]])
def test_unattributed_top_level_blocks_paste(ordinary, role, states):
    ref = paste_focus(TARGET)
    assert ref
    app = ordinary.app
    app.children.append(Node("", role, parent=app, states=states))
    assert paste_focus({**TARGET, "ref": ref}) is None
    assert paste_focus(TARGET) is None


@pytest.mark.parametrize("change", ["top", "ancestor", "owner", "remap"])
def test_ordinary_mapping_rechecks_overlays_and_top_levels(ordinary, monkeypatch, change):
    app, frame = ordinary.app, ordinary.frame
    wrapper = Node("", "panel", children=[ordinary.field], parent=frame)
    frame.children[:] = [wrapper]
    other = Node("B", "frame", RECT, parent=app)
    app.children.append(other)
    ordinary.windows.append(kwin_window(42, "peer", "B", list(RECT)))
    rect = (0, 0, 200, 100)
    dialog = Node("D", "dialog", rect, states=["showing", "focused"], parent=app)
    app.children.append(dialog)
    bubble = kwin_window(42, "bubble", "D", list(rect))
    bubble.update(dialog=True, transient=True, transientFor="peer")
    ordinary.windows.append(bubble)
    ref = paste_focus(TARGET)
    assert ref and paste_focus({**TARGET, "ref": ref}) == ref

    def snapshots():
        yield ordinary.windows, ""
        if change == "top":
            app.children.remove(other)
        elif change == "remap":
            frame.name, other.name = other.name, frame.name
        elif change == "ancestor":
            wrapper.role = "menu"
        else:
            bubble["transientFor"] = "target"
        yield ordinary.windows, ""

    monkeypatch.setattr(accessibility, "_kwin_windows", iter(snapshots()).__next__)
    assert paste_focus({**TARGET, "ref": ref}) is None


@pytest.mark.parametrize("owner", ["target", None, "missing"])
def test_kwin_popup_without_accessible_fails_closed(ordinary, owner):
    popup = kwin_window(42, "popup", "", [0, 0, 200, 100])
    popup.update(popup=True, transient=True, transientFor=owner)
    ordinary.windows.append(popup)
    assert paste_focus(TARGET) is None


@pytest.mark.parametrize("role", ["dialog", "file chooser", "alert", "frame"])
def test_dialog_target_but_not_its_popup(ordinary, role):
    ordinary.frame.role = role
    ordinary.windows[0].update(
        dialog=True, modal=True, transient=True, transientFor="main", normal=False
    )
    ref = paste_focus(TARGET)
    assert ref and paste_focus({**TARGET, "ref": ref}) == ref
    popup = kwin_window(42, "popup", "", [0, 0, 150, 100])
    popup.update(popup=True, transientFor="target")
    ordinary.windows.append(popup)
    assert paste_focus({**TARGET, "ref": ref}) is None
    assert paste_focus(TARGET) is None


@pytest.mark.parametrize("role", ["popup menu", "list box", "panel"])
def test_unsupported_target_role(ordinary, role):
    # A background transient owner does not make a menu a valid target.
    ordinary.windows.append(kwin_window(42, "main", "B", [0, 0, 900, 700]))
    ordinary.windows[0].update(transient=True, transientFor="main")
    ordinary.frame.role = role
    assert paste_focus(TARGET) is None


@pytest.mark.parametrize("role", ["dialog", "list", "list item", "list box"])
def test_document_ancestors_but_not_native_overlay(ordinary, role):
    frame = ordinary.frame
    inside = Node("", role, children=[ordinary.field])
    doc = Node("", "document web", children=[inside], parent=frame)
    frame.children[:] = [doc]
    ref = paste_focus(TARGET)
    assert ref and paste_focus({**TARGET, "ref": ref}) == ref
    frame.children[:] = [Node("", role, children=[doc], parent=frame)]
    assert paste_focus({**TARGET, "ref": ref}) is None
    assert paste_focus(TARGET) is None


def test_qt_inline_rename(ordinary, monkeypatch):
    monkeypatch.setattr(ordinary.app, "get_toolkit_name", lambda: "Qt", raising=False)
    ordinary.field.role = "text"
    ordinary.field.states.append("editable")
    view = Node(
        "",
        "list",
        children=[Node("", "list item", children=[ordinary.field])],
        parent=ordinary.frame,
    )
    ordinary.frame.children[:] = [view]
    ref = paste_focus(TARGET)
    assert ref and paste_focus({**TARGET, "ref": ref}) == ref
    view.role = "popup menu"
    assert paste_focus({**TARGET, "ref": ref}) is None


@pytest.mark.parametrize("role", ["dialog", "window", "list box"])
@pytest.mark.parametrize("states", [[], ["showing"]])
def test_retained_top_needs_complete_empty_focus_scan(ordinary, role, states):
    app = ordinary.app
    child = Node("", "document web")
    top = Node("", role, (0, 0, 856, 88), [child], states=states, parent=app)
    app.children.append(top)
    ref = paste_focus(TARGET)
    assert ref and paste_focus({**TARGET, "ref": ref}) == ref
    child.states.append("focused")
    assert paste_focus({**TARGET, "ref": ref}) is None
    child.states[:] = ["defunct"]
    assert paste_focus(TARGET) is None


@pytest.mark.parametrize("fault", ["active", "owned", "focused"])
def test_other_top_and_target_focus_conflicts(ordinary, monkeypatch, fault):
    other = Node("B", "frame", RECT, parent=ordinary.app)
    ordinary.app.children.append(other)
    ordinary.windows.append(kwin_window(42, "other", "B", list(RECT)))
    if fault == "owned":
        relation = SimpleNamespace(
            get_relation_type=lambda: SimpleNamespace(value_nick="popup-for"),
            get_n_targets=lambda: 1,
            get_target=lambda _: ordinary.frame,
        )
        monkeypatch.setattr(other, "get_relation_set", lambda: [relation], raising=False)
    elif fault == "active":
        other.states.append("active")
    else:
        ordinary.frame.states.append("focused")
    assert paste_focus(TARGET) is None


def test_inactive_first_snapshot_cannot_be_repaired_by_second(ordinary, monkeypatch):
    snapshots = iter(([dict(ordinary.windows[0], active=False)], ordinary.windows))
    monkeypatch.setattr(accessibility, "_kwin_windows", lambda: (next(snapshots), ""))
    assert paste_focus(TARGET) is None


@pytest.mark.parametrize("pid", [42, 77])
def test_unreadable_application_name_only_counts_inside_scope(ordinary, monkeypatch, pid):
    def unreadable():
        raise RuntimeError

    broken = Node("", "application", pid=pid)
    monkeypatch.setattr(broken, "get_name", unreadable)
    install(monkeypatch, [broken, ordinary.app], ordinary.windows)
    assert bool(paste_focus(TARGET)) == (pid != 42)


def test_kwin_popup_target_refused(ordinary):
    ordinary.windows[0]["popup"] = True
    assert paste_focus(TARGET) is None


def test_ambiguous_non_frame_is_not_an_unmatched_top(ordinary):
    ordinary.frame.states.append("active")
    rect = (0, 0, 400, 300)
    top = Node("B", "panel", rect, parent=ordinary.app)
    ordinary.app.children.append(top)
    ordinary.windows.extend(kwin_window(42, key, "B", list(rect)) for key in ("one", "two"))
    assert paste_focus(TARGET) is None
    top.role = "frame"
    assert paste_focus(TARGET)


@pytest.mark.parametrize("toolkit", ["GTK", "Chrome"])
def test_non_qt_inline_list_editor_refused(ordinary, monkeypatch, toolkit):
    monkeypatch.setattr(ordinary.app, "get_toolkit_name", lambda: toolkit, raising=False)
    ordinary.field.states.append("editable")
    ordinary.frame.children[:] = [
        Node("", "list", children=[ordinary.field], parent=ordinary.frame)
    ]
    assert paste_focus(TARGET) is None


@pytest.mark.parametrize("role", ["document", "document text", "document frame"])
def test_non_web_document_does_not_hide_native_list(ordinary, role):
    view = Node("", "list", children=[ordinary.field])
    ordinary.frame.children[:] = [Node("", role, children=[view], parent=ordinary.frame)]
    assert paste_focus(TARGET) is None


def test_field_focus_read_follows_final_frame_evidence(browser, monkeypatch):
    _, _, _, field = browser
    ref = paste_focus(TARGET)
    assert ref
    original = Node.get_state_set
    reads = []

    def observe(node):
        reads.append(node)
        return original(node)

    monkeypatch.setattr(Node, "get_state_set", observe)
    assert paste_focus({**TARGET, "ref": ref}) == ref
    assert reads[-1] is field


@pytest.mark.parametrize("nodes", [50, 19_900])
def test_ctrl_to_v_excludes_full_walk(ordinary, monkeypatch, nodes):
    clock = SimpleNamespace(now=100.0)
    monkeypatch.setattr(accessibility.time, "monotonic", lambda: clock.now)
    monkeypatch.setattr(accessibility.time, "sleep", lambda s: setattr(clock, "now", clock.now + s))
    ordinary.frame.children.extend(Node("", parent=ordinary.frame) for _ in range(nodes))
    original = Node.get_state_set
    visits = 0

    def slow(node):
        nonlocal visits
        clock.now += 0.0004
        if node is ordinary.frame.children[-1]:
            visits += 1
        return original(node)

    monkeypatch.setattr(Node, "get_state_set", slow)
    stamps = []
    run_paste(
        ordinary,
        monkeypatch,
        "ctrl",
        lambda _: None,
        deadline=130,
        on_press=lambda: stamps.append((clock.now, visits)),
    )
    (down, before), (vee, after) = stamps
    assert before == after == 2
    assert 0 < vee - down < 0.300


@pytest.mark.parametrize("fault", ["slow", "parent", "editable", "top", "active", "window_set"])
def test_ctrl_guard_releases_without_v(ordinary, monkeypatch, fault):
    ordinary.field.role = "section"
    ordinary.field.states.append("editable")
    clock = SimpleNamespace(now=10.0)
    monkeypatch.setattr(accessibility.time, "monotonic", lambda: clock.now)

    def disturb(_view):
        if fault == "slow":
            clock.now += 0.301
        elif fault == "parent":
            ordinary.field.parent = ordinary.app
        elif fault == "editable":
            ordinary.field.states.remove("editable")
        elif fault == "top":
            ordinary.app.children.append(Node("", "panel", parent=ordinary.app))
        elif fault == "active":
            ordinary.windows[0]["active"] = False
        else:
            ordinary.windows.append(kwin_window(42, "another", "", [0, 0, 400, 300]))

    reply, keys = run_paste(ordinary, monkeypatch, "ctrl", disturb)
    ctrl, _ = inputs.chord_keycodes("ctrl+v")
    assert reply["dispatch"] == "rejected"
    assert keys == [(ctrl, 1), (ctrl, 0)]


@pytest.mark.parametrize("toolkit", ["Chromium", "Gecko", "Qt", "GTK", "unknown", None])
@pytest.mark.parametrize("kind", ["entry", "section", "iframe", "document web", "text"])
def test_ctrl_guard_rejects_focus_move(ordinary, monkeypatch, toolkit, kind):
    monkeypatch.setattr(accessibility.time, "monotonic", lambda: 10.0)
    monkeypatch.setattr(ordinary.app, "get_toolkit_name", lambda: toolkit, raising=False)
    other = Node("", "entry" if kind == "iframe" else kind, states=["editable"])
    holder = Node("", "internal frame", children=[other]) if kind == "iframe" else other
    holder.parent = ordinary.frame
    ordinary.frame.children.append(holder)

    def move(_view):
        ordinary.field.states.clear()
        other.states.append("focused")

    reply, keys = run_paste(ordinary, monkeypatch, "ctrl", move)
    ctrl, _ = inputs.chord_keycodes("ctrl+v")
    assert reply["dispatch"] == "rejected"
    assert keys == [(ctrl, 1), (ctrl, 0)]


def test_ctrl_guard_does_not_walk_retained_top(ordinary, monkeypatch):
    monkeypatch.setattr(accessibility.time, "monotonic", lambda: 10.0)
    top = Node("", "panel", children=[Node("")], parent=ordinary.app)
    ordinary.app.children.append(top)
    ref = paste_focus(TARGET)
    assert ref and paste_focus({**TARGET, "ref": ref, "insert": "x"}) == ref
    from kwin_mcp import geometry

    monkeypatch.setattr(geometry, "paste_snapshot", lambda _: ("desk", "target", ordinary.windows))
    monkeypatch.setattr(top, "get_child_at_index", lambda _: pytest.fail("walked retained tree"))
    reply = accessibility._handle_request(
        dict(op="paste_guard", window_id="target", ref=ref, deadline=10.3, workspace="desk")
    )
    assert reply["result"] is True


@pytest.mark.parametrize(
    "fault", ["role", "editable", "pids", "ref", "window_id", "workspace", "bool"]
)
def test_guard_rejects_independent_binding_changes(ordinary, monkeypatch, fault):
    from kwin_mcp import geometry

    monkeypatch.setattr(accessibility.time, "monotonic", lambda: 0.875)
    ordinary.field.states.append("editable")
    ref = paste_focus(TARGET)
    assert ref and paste_focus({**TARGET, "ref": ref, "insert": "x"}) == ref
    request = dict(op="paste_guard", window_id="target", ref=ref, deadline=1, workspace="desk")
    if fault == "role":
        ordinary.field.role = "text"
    elif fault == "editable":
        ordinary.field.states.remove("editable")
    elif fault == "pids":
        monkeypatch.setattr(accessibility, "_window_pids", lambda *_: frozenset({42, 43}))
    elif fault == "bool":
        request["deadline"] = True
    else:
        request[fault] = "different"
    monkeypatch.setattr(geometry, "paste_snapshot", lambda _: ("desk", "target", ordinary.windows))
    assert accessibility._handle_request(request)["result"] is False


@pytest.mark.parametrize("deadline", [101, 101.0])
def test_single_worker_snapshot_under_ctrl(ordinary, monkeypatch, deadline):
    clock = SimpleNamespace(now=99.0)
    monkeypatch.setattr(accessibility.time, "monotonic", lambda: clock.now)
    monkeypatch.setattr(accessibility.time, "sleep", lambda s: setattr(clock, "now", clock.now + s))
    held, snapshots = [], []

    def snapshot(end):
        snapshots.append((len(held), end, clock.now))
        return "desk", "target", ordinary.windows

    def heavy_walk():
        clock.now = 100.875

    reply, keys = run_paste(
        ordinary,
        monkeypatch,
        "ctrl",
        lambda _: None,
        deadline=deadline,
        before_ctrl=heavy_walk,
        snapshot=snapshot,
        on_press=lambda: held.append(clock.now),
    )
    assert held, reply
    assert snapshots == [(1, deadline, 100.885)]
    assert len(keys) == 4


@pytest.mark.parametrize(
    "failure,reason",
    [
        ("late", "deadline_expired"),
        ("timeout", "deadline_expired"),
        ("window_query_failed", "window_query_failed"),
        ("window_not_focused", "window_not_focused"),
        ("focus_changed", "focus_changed"),
    ],
)
def test_ctrl_snapshot_refusal_is_specific(ordinary, monkeypatch, failure, reason):
    clock = SimpleNamespace(now=10.0)
    monkeypatch.setattr(accessibility.time, "monotonic", lambda: clock.now)

    def snapshot(end):
        if failure == "late":
            clock.now = end
        if failure == "timeout":
            raise TimeoutError("private")
        if failure == "window_query_failed":
            raise RuntimeError("private")
        if failure == "focus_changed":
            ordinary.field.states.clear()
        return "desk", "other" if failure == "window_not_focused" else "target", ordinary.windows

    reply, keys = run_paste(ordinary, monkeypatch, "ctrl", lambda _: None, snapshot=snapshot)
    assert reply["dispatch"] == "rejected" and reply["reason"] == reason
    ctrl, _ = inputs.chord_keycodes("ctrl+v")
    assert keys == [(ctrl, 1), (ctrl, 0)]
