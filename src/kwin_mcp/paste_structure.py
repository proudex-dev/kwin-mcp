"""Closed wire schema for post-dispatch paste evidence. No free-form strings."""

from __future__ import annotations

import json
from typing import Any

MAX_BYTES = 49152
ROLES = frozenset(
    [
        "frame",
        "window",
        "popup",
        "dialog",
        "alert",
        "panel",
        "filler",
        "tool bar",
        "label",
        "static",
        "entry",
        "text",
        "password text",
        "combo box",
        "list",
        "list box",
        "listbox",
        "list item",
        "document web",
        "section",
        "paragraph",
        "push button",
        "button",
        "menu",
        "menu item",
        "popup menu",
        "scroll pane",
        "table",
        "table row",
        "table cell",
        "tree",
        "tree item",
        "page tab",
        "page tab list",
        "grouping",
        "image",
        "link",
        "separator",
        "status bar",
        "other",
    ]
)
RELATIONS = frozenset(
    [
        "controller-for",
        "controlled-by",
        "popup-for",
        "subwindow-of",
        "parent-window-of",
        "label-for",
        "labelled-by",
        "member-of",
        "node-child-of",
        "node-parent-of",
        "flows-to",
        "flows-from",
        "embeds",
        "embedded-by",
        "description-for",
        "described-by",
        "details",
        "details-for",
        "error-message",
        "error-for",
        "other",
    ]
)

_LINKS = (4, {"kind": RELATIONS, "field": bool})
_NODE = {"role": ROLES, "children": int, "relations": _LINKS}
_SIZE = {"width": int, "height": int}
_TOP = {
    **_NODE,
    **_SIZE,
    "ordinal": int,
    "previous": int,
    "new": bool,
    "claims": int,
    "showing": bool,
    "visible": bool,
    "active": bool,
    "focused": bool,
}
_WINDOW = {
    **_SIZE,
    "ordinal": int,
    "same_app": bool,
    "added": bool,
    "removed": bool,
    "changed": bool,
    "popup": bool,
    "tooltip": bool,
    "transient": bool,
    "transient_for_target": bool,
    "active": bool,
    "normal": bool,
}
STATES = frozenset(
    [
        "active",
        "showing",
        "visible",
        "focused",
        "focusable",
        "editable",
        "enabled",
        "sensitive",
        "modal",
        "selected",
        "selectable",
        "expanded",
        "expandable",
        "transient",
        "has-popup",
        "supports-autocompletion",
        "busy",
        "read-only",
        "manages-descendants",
        "multi-line",
        "single-line",
        "selectable-text",
        "checked",
        "checkable",
    ]
)
_VANISHED = {
    "ordinal": int,
    "role": ROLES,
    "states": (len(STATES), STATES),
    "source": frozenset({"app", "tracker"}),
    "matched": bool,
    "target_document": bool,
    "child_kinds": {"button": int, "text": int, "list": int, "document": int, "other": int},
    "truncated": bool,
}
_SCHEMA = {
    "truncated": bool,
    "reordered": bool,
    "added": int,
    "removed": (24, int),
    "field": {
        "focused": bool,
        "editable": bool,
        "autocomplete": bool,
        "controls_new": bool,
        "same_ancestors": bool,
        "relations": _LINKS,
    },
    "tops": (24, _TOP),
    "nodes": (96, {**_NODE, "top": int, "depth": range(1, 9), "parent": int}),
    "windows": (48, _WINDOW),
    "focus": (
        16,
        {
            "top": int,
            "role": ROLES,
            "editable": bool,
            "web": bool,
            "relation": frozenset({"self", "child", "parent", "other"}),
        },
    ),
}


def _valid(value: Any, rule: Any) -> bool:
    if isinstance(rule, dict):
        return (
            type(value) is dict
            and value.keys() == rule.keys()
            and all(_valid(value[k], spec) for k, spec in rule.items())
        )
    if isinstance(rule, tuple):
        limit, item = rule
        return type(value) is list and len(value) <= limit and all(_valid(v, item) for v in value)
    if isinstance(rule, frozenset):
        return type(value) is str and value in rule
    if isinstance(rule, range):
        return type(value) is int and value in rule
    return type(value) is rule and (rule is bool or 0 <= value <= 65535)


def validated(value: Any) -> dict[str, Any] | None:
    if type(value) is dict and value.keys() == {"unavailable"} and value["unavailable"] is True:
        return {"unavailable": True}
    schema = _SCHEMA
    if type(value) is dict and "vanished" in value:
        schema = {**_SCHEMA, "vanished": (24, _VANISHED)}
    if _valid(value, schema) and len(json.dumps(value)) <= MAX_BYTES:
        return value
    return None


def summary(data: dict[str, Any]) -> dict[str, Any]:
    if data.get("unavailable"):
        return {"unavailable": True}
    return {
        "added": data["added"],
        "removed": len(data["removed"]),
        "reordered": data["reordered"],
        "truncated": data["truncated"],
        "focused": len(data["focus"]),
        "field_focused": data["field"]["focused"],
        "controls_new": data["field"]["controls_new"],
        "same_ancestors": data["field"]["same_ancestors"],
        "claims": [top["claims"] for top in data["tops"] if top["new"]],
        "new_popups": sum(w["added"] and w["popup"] for w in data["windows"]),
    }
