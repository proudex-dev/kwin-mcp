"""Post-dispatch evidence with fake AT-SPI and KWin only."""

import json
from types import SimpleNamespace

import pytest

from kwin_mcp import accessibility as ax

from ._atspi_tree import Node, kwin_window
from .test_activation_binding import chrome, run_paste, twins  # noqa: F401

HOSTILE = "private-marker\nhttps://invalid.invalid/"


def relate(source, kind, target):
    source.get_relation_set = lambda: [
        SimpleNamespace(
            get_relation_type=lambda: SimpleNamespace(value_nick=kind),
            get_n_targets=lambda: 1,
            get_target=lambda _: target,
        )
    ]
    return source.get_relation_set


@pytest.mark.parametrize("failure", ["popup", "digest", "final", "lost_window", "oversize"])
def test_only_sanitized_evidence_leaves_the_worker(chrome, monkeypatch, failure):  # noqa: F811
    field = chrome.field
    field.states.extend(["editable", "supports-autocompletion"])
    field.text = "ab"
    field.name = HOSTILE
    chrome.app.children.append(Node(HOSTILE, "frame", (0, 0, 122, 77), parent=chrome.app))
    chrome.activate()
    monkeypatch.setattr(ax.Atspi.Text, "get_n_selections", lambda _: 0, raising=False)
    monkeypatch.setattr(ax.Atspi.Text, "get_caret_offset", lambda _: 1, raising=False)

    def disturb(view):
        field.text = HOSTILE if failure == "digest" else "axb"
        if failure == "digest":
            return
        if failure == "lost_window":
            view["active"] = "other"
        chrome.app.children.pop()
        option = Node(HOSTILE, "list box")
        relate(field, "controller-for", option)
        relate(option, "popup-for", field)
        focused = Node(HOSTILE, "entry", states=["focused", "editable"], text=HOSTILE)
        sibling = Node(HOSTILE, "document web", children=[focused])
        relate(sibling, HOSTILE, field)
        body = Node(HOSTILE, HOSTILE, children=[sibling, option])
        for _ in range(5):
            body = Node(HOSTILE, "panel", children=[body])
        top = Node(HOSTILE, "frame", (0, 0, 333, 99), [body], parent=chrome.app)
        chrome.app.children.append(top)
        popup = kwin_window(42, HOSTILE, HOSTILE, [10, 20, 333, 99])
        popup.update(popup=True, normal=False, transient=True, transientFor="target")
        chrome.windows.append(popup)
        foreign = kwin_window(987654321, HOSTILE, HOSTILE, [10, 20, 555, 77])
        chrome.windows.append(foreign)
        if failure == "oversize":
            chrome.app.children.extend(
                Node(HOSTILE, "frame", parent=chrome.app) for _ in range(100)
            )

    reply, keys = run_paste(chrome, monkeypatch, "release" if failure == "final" else "v", disturb)
    assert reply["dispatch"] == "uncertain" and len(keys) == 4
    assert reply["subreason"] == {"digest": "digest_mismatch", "final": "final_focus"}.get(
        failure, "post_focus"
    )
    full = reply["post_structure"]
    compact = reply["post_snapshot"]
    assert len(json.dumps(full)) <= 49152 and len(json.dumps(compact)) <= 512
    assert "private-marker" not in json.dumps(reply) and "987654321" not in json.dumps(reply)
    assert full["field"]["same_ancestors"] and full["field"]["focused"]
    if failure == "digest":
        assert compact["added"] == compact["removed"] == 0
        return
    assert compact["added"] and compact["removed"] == 1
    assert full["field"]["controls_new"]
    assert full["removed"] == [3]
    assert full["tops"][0]["ordinal"] == 3 and full["tops"][0]["claims"] == 1
    assert any(w["added"] and w["transient_for_target"] and w["popup"] for w in full["windows"])
    assert any(w["added"] and not w["same_app"] for w in full["windows"])
    assert any(n["depth"] == 8 for n in full["nodes"])
    assert any(n["role"] == "other" for n in full["nodes"])
    assert any(
        r == {"kind": "popup-for", "field": True} for n in full["nodes"] for r in n["relations"]
    )
    assert any(f["web"] and f["editable"] and f["relation"] == "other" for f in full["focus"])
    if failure == "oversize":
        assert full["truncated"]


def test_reorder_reuse_and_window_deltas(chrome, monkeypatch):  # noqa: F811
    from kwin_mcp import paste_structure

    chrome.field.text = "ab"
    monkeypatch.setattr(ax.Atspi.Text, "get_n_selections", lambda _: 0, raising=False)
    monkeypatch.setattr(ax.Atspi.Text, "get_caret_offset", lambda _: 1, raising=False)
    chrome.windows.append(kwin_window(777777, HOSTILE, HOSTILE, [0, 0, 17, 42]))
    chrome.activate()

    def disturb(_):
        chrome.field.text = "axb"
        chrome.windows.pop()
        chrome.windows[0]["transient"] = True
        chrome.app.children.reverse()

    reply, _ = run_paste(chrome, monkeypatch, "v", disturb)
    evidence = reply["post_structure"]
    assert evidence["reordered"] and not evidence["added"] and not evidence["removed"]
    assert all(not t["new"] for t in evidence["tops"])
    assert any(w["changed"] for w in evidence["windows"])
    assert any(w["removed"] and not w["same_app"] for w in evidence["windows"])
    assert paste_structure.validated(evidence) is not None
    for key, value in (("role", HOSTILE), ("children", True), ("pid", 1), ("width", 999999)):
        top = dict(evidence["tops"][0])
        top[key] = value
        assert paste_structure.validated({**evidence, "tops": [top]}) is None
    assert paste_structure.validated({**evidence, "removed": [1] * 25}) is None


@pytest.mark.parametrize("mode", ["default", "on-failure", "always", "timeout", "mismatch"])
def test_success_control_and_wide_focus_path(chrome, monkeypatch, mode):  # noqa: F811
    from kwin_mcp import paste_structure, post_snapshot, server

    args = (
        []
        if mode in {"default", "mismatch"}
        else ["--paste-snapshot=" + ("always" if mode == "timeout" else mode)]
    )
    engine = server.build_server(args).engine
    field = chrome.field
    field.name = HOSTILE
    field.text = "ab"
    field.states.append("editable")
    branch = field
    for _ in range(7):
        branch = Node(HOSTILE, "panel", children=[branch])
    branch.parent = chrome.frame
    chrome.frame.children[:1] = [Node(HOSTILE, "label", parent=chrome.frame) for _ in range(32)] + [
        branch
    ]
    chrome.activate()
    monkeypatch.setattr(ax.Atspi.Text, "get_n_selections", lambda _: 0, raising=False)
    monkeypatch.setattr(ax.Atspi.Text, "get_caret_offset", lambda _: 1, raising=False)
    released = False
    captures = []
    capture = post_snapshot.capture

    def after_release(_):
        nonlocal released
        released = True
        field.text = "abc" if mode == "mismatch" else "axb"

    def observe(request, scan=None):
        captures.append(released)
        if mode == "timeout":
            raise TimeoutError
        return capture(request, scan)

    monkeypatch.setattr(post_snapshot, "capture", observe)
    reply, keys = run_paste(chrome, monkeypatch, "release", after_release, engine=engine)
    assert len(keys) == 4
    assert reply["dispatch"] == ("uncertain" if mode == "mismatch" else "confirmed")
    if mode in {"default", "on-failure"}:
        assert not captures and "post_structure" not in reply and "post_snapshot" not in reply
        return
    assert captures == [True]
    full = reply["post_structure"]
    assert reply["post_snapshot"] == paste_structure.summary(full)
    if mode == "timeout":
        assert full == {"unavailable": True}
        return
    assert paste_structure.validated(full) and full["truncated"]
    assert HOSTILE not in json.dumps(reply)
    nodes = full["nodes"]
    entry = next(n for n in nodes if n["role"] == "entry")
    assert sum(n["top"] == entry["top"] for n in nodes) <= 24
    for depth in range(8, 0, -1):
        assert entry["depth"] == depth
        if depth == 1:
            assert entry["parent"] == 0
        else:
            entry = nodes[entry["parent"] - 1]
            assert entry["role"] == "panel" and entry["children"] == 1


@pytest.mark.parametrize("tracked", [False, True])
@pytest.mark.parametrize("stale", [False, True])
def test_vanished_top(chrome, monkeypatch, tracked, stale):  # noqa: F811
    from kwin_mcp import paste_structure

    field = chrome.field
    field.states.append("editable")
    field.text = "ab"
    document = Node(HOSTILE, "document web", children=[field], parent=chrome.frame)
    chrome.frame.children[0] = document
    children = chrome.app.children
    children.insert(0, Node(HOSTILE, "alert", (0, 0, 562, 122), parent=chrome.app))
    while len(children) < 18:
        children.append(Node(HOSTILE, "frame", parent=chrome.app))
    top = Node(
        HOSTILE,
        HOSTILE if tracked else "alert",
        (0, 0, 123, 45),
        [Node(HOSTILE, "button"), Node(HOSTILE, HOSTILE, text=HOSTILE)],
        states=["showing", HOSTILE],
        parent=chrome.app,
    )
    relations = relate(top, "node-child-of", document)
    extras = []
    monkeypatch.setattr(ax._POPUPS, "extra", lambda *_: extras)
    source = extras if tracked else children
    source.append(top)
    chrome.activate()
    monkeypatch.setattr(ax.Atspi.Text, "get_n_selections", lambda _: 0, raising=False)
    monkeypatch.setattr(ax.Atspi.Text, "get_caret_offset", lambda _: 1, raising=False)

    phases = []

    def observe():
        phases.append("relation")
        return relations()

    monkeypatch.setattr(top, "get_relation_set", observe)

    def disturb(_view):
        field.text = "axb"
        source.pop()
        if stale:

            def unavailable():
                raise RuntimeError(HOSTILE)

            monkeypatch.setattr(top, "get_child_count", unavailable)
        top.role = "dialog"

    reply, keys = run_paste(
        chrome, monkeypatch, "v", disturb, on_press=lambda: phases.append("key")
    )
    # Main reads four relations before Ctrl and one while held. Only the last is diagnostic.
    assert phases == ["relation"] * 4 + ["key", "relation", "key", "relation"]
    assert len(keys) == 4 and reply["dispatch"] == "uncertain"
    assert reply["post_focus_detail"] == "popup_unlinked"
    data = reply["post_structure"]
    assert data["removed"] == [18] and len(data["tops"]) == 18
    assert "private-marker" not in json.dumps(data)
    assert data["vanished"] == [
        dict(
            ordinal=18,
            role="other" if tracked else "alert",
            states=["showing"],
            source="tracker" if tracked else "app",
            matched=False,
            target_document=True,
            child_kinds=dict(
                button=int(not stale), other=int(not stale), text=0, list=0, document=0
            ),
            truncated=stale,
        )
    ]
    for key, value in (
        ("states", [HOSTILE]),
        ("role", HOSTILE),
        ("name", HOSTILE),
        ("source", HOSTILE),
    ):
        assert (
            paste_structure.validated(dict(data, vanished=[{**data["vanished"][0], key: value}]))
            is None
        )


def test_bounded_baseline_keeps_only_structural_facts():
    import time

    from kwin_mcp import post_snapshot

    top = Node(HOSTILE, "frame", children=[Node(HOSTILE, "label") for _ in range(33)])
    observations = [("frame", ["active", HOSTILE], True)]
    (item,) = post_snapshot.top_baseline(observations, 1)
    post_snapshot.sample_vanished([item], [top], [], time.monotonic() + 1)
    assert item["truncated"] and item["child_kinds"]["text"] == 32
    assert item["matched"] and not item["target_document"]
    assert item["states"] == ["active"] and "private-marker" not in json.dumps(item)
    (expired,) = post_snapshot.top_baseline(observations, 1)
    post_snapshot.sample_vanished([expired], [top], [], 0)
    assert expired["truncated"] and expired["child_kinds"]["text"] == 0
