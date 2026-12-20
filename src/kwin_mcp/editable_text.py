"""Bounded, target-bound AT-SPI text operations for the workstation gateway."""

from __future__ import annotations

import hashlib
import time
from dataclasses import dataclass
from typing import Any

from kwin_mcp.deadline import valid_deadline
from kwin_mcp.paste_activation import ActivationRefusedError

MAX_BYTES = 1024 * 1024
READ_CHARS = 32768
PASTE_WALK_S = 8.0
TEXT_INPUT_ROLES = frozenset({"text", "entry", "password text", "edit bar", "paragraph"})
FOCUS_REASONS = frozenset(
    {
        "focus_ref_stale",
        "focus_unmapped",
        "focus_changed",
        "window_query_failed",
        "walk_truncated",
        "frame_changed",
        "ambiguous_frames",
        "activation_switch_required",
        "activation_missing",
        "activation_expired",
        "activation_conflict",
        "activation_mismatch",
        "focus_unreadable",
        "focus_not_reported",
        "multiple_focused",
        "popup_foreign",
        "popup_foreign_tooltip",
        "popup_unlinked",
        "popup_focused",
    }
)


@dataclass
class FocusDiagnostics:
    reason: str = ""
    visited: int = 0
    truncated: str = ""
    focused: int = 0
    unreadable: int = 0
    text_digest: str | None = None
    post_detail: str = ""
    scan: Any = None


def _paste_digest(node: Any, role: str, insert: str | None, *, proxy: bool = False) -> str | None:
    """Fingerprint the expected edit before dispatch or the actual field after it."""
    from kwin_mcp.accessibility import Atspi, _fresh_states

    try:
        states = _fresh_states(node)
        if (
            role.casefold() == "password text"
            or "protected" in states
            or (not proxy and "focused" not in states)
        ):
            return None
        reader = node.get_text_iface()
        if reader is None:
            return None
        count = Atspi.Text.get_character_count(reader)
        if not 0 <= count <= READ_CHARS:
            return None
        value = Atspi.Text.get_text(reader, 0, count) if count else ""
        if not isinstance(value, str) or len(value) != count:
            return None
        if insert is not None:
            selections = Atspi.Text.get_n_selections(reader)
            if selections == 0:
                start = end = Atspi.Text.get_caret_offset(reader)
            elif selections == 1:
                selection = Atspi.Text.get_selection(reader, 0)
                start, end = selection.start_offset, selection.end_offset
            else:
                return None
            if not 0 <= start <= end <= count or value[start:end] == insert:
                return None
            value = value[:start] + insert + value[end:]
        return hashlib.sha256(value.encode()).hexdigest()
    except Exception:
        # Unsupported, stale or unreadable Text never proves a paste.
        return None


def paste_focus(request: dict[str, Any], diagnostics: FocusDiagnostics | None = None) -> str | None:
    """Bind or recheck the focused field with optional private readback."""
    report = diagnostics or FocusDiagnostics()
    try:
        return _paste_focus(request, report)
    except ActivationRefusedError as exc:
        report.reason = str(exc)
        return None


def _paste_focus(request: dict[str, Any], report: FocusDiagnostics) -> str | None:
    from kwin_mcp.accessibility import (
        _REFS,
        _Criteria,
        _resolve_refs,
        _ScopeUnavailableError,
        _walk,
        _WalkLimits,
    )

    window_id = request["window_id"]
    ref = request.get("ref")
    # Scan all candidate frames for competing inputs. Leave IPC headroom
    # for the stability snapshot and returning a refusal before the caller times out.
    budget = PASTE_WALK_S
    if "deadline" in request:
        if not valid_deadline(request["deadline"]):
            return None
        budget = min(budget, max(0.0, request["deadline"] - time.monotonic() - 1))
    limits = _WalkLimits(windows=frozenset({window_id}), text_max_chars=None, time_budget_s=budget)
    if ref is not None:
        limits.start()
        after = request.get("after_paste", False)
        if after:
            report.scan = limits
        limits.arm_paste = not after and "insert" in request

        def observe(node: Any, role: str) -> None:
            if after or "insert" in request:
                report.text_digest = _paste_digest(
                    node,
                    role,
                    request.get("insert"),
                    proxy=after and limits.field_focus_proxy is not None,
                )

        resolved = _resolve_refs(
            [ref],
            read_text=False,
            paste_window=window_id,
            limits=limits,
            after_paste=after,
            observe_paste=observe,
        )[0]
        info = resolved.info
        if resolved.entry is None or not info:
            report.reason = "focus_ref_stale"
        elif info.window_id != window_id:
            report.reason = "focus_unmapped"
        elif "focused" not in info.states and limits.field_focus_proxy is None:
            report.reason = "focus_changed"
        else:
            report.post_detail = limits.post_detail
            if limits.paste_guard is not None:
                _REFS.paste_guard = (window_id, ref, limits.paste_guard)
            return ref
        return None
    try:
        focused = _walk(_Criteria(states=("focused",)), limits, paste_window=window_id)
    except _ScopeUnavailableError:
        report.reason = "window_query_failed"
        return None
    report.visited, report.truncated = limits.visited, limits.truncated
    report.focused, report.unreadable = len(focused), limits.unreadable
    if limits.truncated or limits.unreadable:
        report.reason = "focus_unreadable"
    elif limits.paste_mapping_error:
        report.reason = limits.paste_mapping_error
    elif not focused:
        report.reason = "focus_not_reported"
    elif len(focused) > 1:
        report.reason = "multiple_focused"
    elif focused[0].info.window_id != window_id:
        report.reason = "focus_unmapped"
    else:
        return _REFS.mint(focused[0].entry)
    return None


def edit(request: dict[str, Any]) -> dict[str, Any]:
    from kwin_mcp.accessibility import Atspi, _resolve_refs

    mode, text = request.get("mode"), request.get("text", "")
    if (
        ("deadline" in request and not valid_deadline(request["deadline"]))
        or not isinstance(text, str)
        or len(text.encode()) > MAX_BYTES
        or mode not in {"inspect", "insert", "replace"}
        or any((ord(char) < 32 and char != "\n") or 127 <= ord(char) < 160 for char in text)
    ):
        return {"dispatch": "rejected", "reason": "invalid_edit_request"}
    resolved = _resolve_refs([request["ref"]], read_text=False)[0]
    if (
        resolved.entry is None
        or resolved.info is None
        or resolved.info.window_id != request["window_id"]
    ):
        return {"dispatch": "rejected", "reason": "element_unmapped"}
    accessible = resolved.entry.accessible
    info = resolved.info
    states = set(info.states)
    field = info.role.casefold() in TEXT_INPUT_ROLES
    if (
        not field
        or "editable" not in states
        or "read-only" in states
        or not states.intersection({"enabled", "sensitive"})
    ):
        return {"dispatch": "rejected", "reason": "element_not_editable"}
    if request.get("focused") and "focused" not in info.states:
        return {"dispatch": "rejected", "reason": "element_not_focused"}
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
        return {"dispatch": "unsupported", "reason": "native_unavailable"}
    if mode == "insert" and (reader is None or Atspi.Text.get_n_selections(reader) != 0):
        return {"dispatch": "rejected", "reason": "selection_unavailable"}
    position = Atspi.Text.get_caret_offset(reader) if mode == "insert" else 0
    if position < 0 or (before is not None and position > len(before)):
        return {"dispatch": "rejected", "reason": "caret_unavailable"}
    if time.monotonic() >= request["deadline"]:
        return {"dispatch": "rejected", "reason": "deadline_expired"}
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
