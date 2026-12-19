"""Bounded, target-bound AT-SPI text operations for the workstation gateway."""

from __future__ import annotations

import time
from typing import Any

MAX_BYTES = 1024 * 1024
READ_CHARS = 32768
PASTE_WALK_S = 8.0


def paste_focus(request: dict[str, Any]) -> str | None:
    """Bind or recheck the focused accessible in the authorized window without reading text."""
    from kwin_mcp.accessibility import _REFS, _Criteria, _resolve_refs, _walk, _WalkLimits

    window_id = request["window_id"]
    ref = request.get("ref")
    if ref is not None:
        resolved = _resolve_refs([ref], read_text=False, paste_window=window_id)[0]
        info = resolved.info
        if (
            resolved.entry is not None
            and info
            and info.window_id == window_id
            and "focused" in info.states
        ):
            return ref
        return None
    # Scan the whole frame to detect a second focused node. Leave IPC headroom
    # for the stability snapshot and returning a refusal before the caller times out.
    budget = PASTE_WALK_S
    if "deadline" in request:
        budget = min(budget, max(0.0, request["deadline"] - time.monotonic() - 1))
    limits = _WalkLimits(windows=frozenset({window_id}), text_max_chars=None, time_budget_s=budget)
    focused = _walk(_Criteria(states=("focused",)), limits, paste_window=window_id)
    if limits.truncated or len(focused) != 1 or focused[0].info.window_id != window_id:
        return None
    return _REFS.mint(focused[0].entry)


def edit(request: dict[str, Any]) -> dict[str, Any]:
    from kwin_mcp.accessibility import Atspi, _resolve_refs

    mode, text = request.get("mode"), request.get("text", "")
    if (
        not isinstance(text, str)
        or len(text.encode()) > MAX_BYTES
        or mode not in {"inspect", "insert", "replace"}
        or any((ord(char) < 32 and char != "\n") or 127 <= ord(char) < 160 for char in text)
    ):
        return {"dispatch": "rejected"}
    resolved = _resolve_refs([request["ref"]], read_text=False)[0]
    if (
        resolved.entry is None
        or resolved.info is None
        or resolved.info.window_id != request["window_id"]
    ):
        return {"dispatch": "rejected"}
    accessible = resolved.entry.accessible
    info = resolved.info
    states = set(info.states)
    field = info.role.casefold() in {"text", "entry", "password text", "edit bar", "paragraph"}
    if (
        not field
        or "editable" not in states
        or "read-only" in states
        or not states.intersection({"enabled", "sensitive"})
    ):
        return {"dispatch": "rejected"}
    if request.get("focused") and "focused" not in info.states:
        return {"dispatch": "rejected"}
    secret = info.role.casefold() == "password text" or "protected" in info.states
    editable = accessible.get_editable_text_iface()
    reader = accessible.get_text_iface()

    def read() -> str | None:
        if secret or reader is None:
            return None
        count = Atspi.Text.get_character_count(reader)
        if count == 0:
            return ""
        if not 0 < count <= READ_CHARS:
            return None
        content = Atspi.Text.get_text(reader, 0, count)
        return content if isinstance(content, str) and len(content) == count else None

    before = read()
    if mode == "inspect":
        return {"dispatch": "inspected", "native": editable is not None, "observed": before}
    if editable is None:
        return {"dispatch": "unsupported"}
    if mode == "insert" and (reader is None or Atspi.Text.get_n_selections(reader) != 0):
        return {"dispatch": "rejected"}
    position = Atspi.Text.get_caret_offset(reader) if mode == "insert" else 0
    if position < 0 or (before is not None and position > len(before)):
        return {"dispatch": "rejected"}
    if time.monotonic() >= request["deadline"]:
        return {"dispatch": "rejected"}
    expected = (
        text
        if mode == "replace"
        else None
        if before is None
        else before[:position] + text + before[position:]
    )
    try:
        accepted = (
            Atspi.EditableText.set_text_contents(editable, text)
            if mode == "replace"
            else not text
            or Atspi.EditableText.insert_text(editable, position, text, len(text.encode()))
        )
    except Exception:
        return {"dispatch": "unknown"}
    try:
        after = read() if time.monotonic() < request["deadline"] else None
    except Exception:
        after = None
    return {
        "dispatch": "verified"
        if accepted and after is not None and after == expected
        else "dispatched_unverified",
        "observed": after,
    }
