"""Sanitized N1444 snapshot projections, using only fake desktop objects."""

from itertools import combinations

import pytest

from kwin_mcp import accessibility as ax

from ._atspi_tree import Node
from .test_activation_binding import RECT, chrome, run_paste, twins  # noqa: F401
from .test_post_snapshot import relate

VETOES = (
    "editable",
    "focused",
    "active",
    "claim",
    "new",
    "foreign",
    "truncated",
    "blur",
    "plain",
    "web",
    "editor",
    "other",
    "unknown",
    "missing_rect",
)


def replay(browser, monkeypatch, changes=(), *, textarea=False):
    field = browser.field
    field.states.append("editable")
    if not textarea and "plain" not in changes:
        field.states.append("supports-autocompletion")
    body = Node(
        "",
        "document web" if textarea or "web" in changes else "tool bar",
        children=[field],
        parent=browser.frame,
    )
    browser.frame.children[0] = body
    # Snapshot 4 has a focused web entry and no competing focus in top 17.
    top = Node(
        "retained",
        "frame",
        (0, 0, 1607, 458 if textarea else 178),
        parent=browser.app,
        states=["visible", "showing"],
    )
    if "new" not in changes:
        browser.app.children.append(top)
    browser.activate()
    field.text = "ab"
    monkeypatch.setattr(ax.Atspi.Text, "get_n_selections", lambda _: 0, raising=False)
    monkeypatch.setattr(ax.Atspi.Text, "get_caret_offset", lambda _: 1, raising=False)

    def transfer(_view):
        field.text = "axb"
        if textarea:
            return
        # Snapshot 1 stops at the document. Fill unobserved child slots
        # with inert nodes unless explicitly testing an incomplete walk.
        doc = Node("", "document web", children=[Node("")], states=["focused"])
        sibling = Node("")
        branch = Node("", children=[Node("", children=[doc]), sibling])
        top.children = [Node("", children=[branch], parent=top)]
        relate(doc, "embedded-by", top)
        relate(top, "embeds", doc)
        if "editable" in changes:
            sibling.states.append("editable")
        if "editor" in changes:
            doc.states.append("editable")
        if "other" in changes:
            doc.role = "button"
        for state in ("active", "focused"):
            if state in changes:
                top.states.append(state)
        if "claim" in changes:
            top.rect = RECT
        if "new" in changes:
            browser.app.children.append(top)
        if "foreign" in changes:
            top.parent = Node("", "application", pid=81)
        if "unknown" in changes:
            top.parent = None
        if "missing_rect" in changes:
            top.rect = None
        if "truncated" in changes:
            monkeypatch.setattr(doc, "get_child_count", lambda: 100000)
        if "blur" in changes:
            field.states.remove("focused")

    reply, keys = run_paste(browser, monkeypatch, "v", transfer)
    assert len(keys) == 4
    return reply["dispatch"]


@pytest.mark.parametrize("textarea", [False, True])
def test_snapshot_confirmation(chrome, monkeypatch, textarea):  # noqa: F811
    assert replay(chrome, monkeypatch, textarea=textarea) == "confirmed"


@pytest.mark.parametrize("changes", [c for n in (1, 2) for c in combinations(VETOES, n)])
def test_each_veto_survives_mutation(chrome, monkeypatch, changes):  # noqa: F811
    assert replay(chrome, monkeypatch, changes) == "uncertain"
