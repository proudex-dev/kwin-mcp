"""Bounded, observational evidence for a failed paste. Never used to authorize input."""

from __future__ import annotations

import json
import time
from collections import deque
from itertools import islice
from typing import Any

from kwin_mcp.paste_structure import MAX_BYTES, RELATIONS, ROLES, validated


def number(value: int) -> int:
    return max(0, min(65535, value)) if type(value) is int else 0


def window_state(w: Any, target: str, pids: frozenset[int]) -> dict[str, Any]:
    return {
        "same_app": w["pid"] in pids,
        "popup": w["popup"],
        "tooltip": w.get("tooltip", False),
        "transient": w["transient"],
        "transient_for_target": w["transientFor"] == target,
        "active": w["active"],
        "normal": w["normal"],
        "width": number(w["client"][2]),
        "height": number(w["client"][3]),
    }


def window_baseline(windows: list[Any], target: str, pids: frozenset[int]) -> dict:
    return {
        (w["pid"], w["id"]): window_state(w, target, pids)
        for w in windows[:256]
        if not w["deleted"]
    }


def capture(request: dict[str, Any], scan: Any = None) -> dict[str, Any]:
    """Reuse the failing scan. A missing worker, expiry or broken tree cannot change the verdict."""
    from kwin_mcp import accessibility as ax

    try:
        end = min(request["deadline"] - 0.05, time.monotonic() + 0.35)
        entry = ax._REFS.resolve(request["ref"])
        prior = ax._REFS.paste_baseline
        if time.monotonic() >= end:
            return {"unavailable": True}
        if prior is not None and prior.node != entry.accessible:
            prior = None
        if scan is not None and scan.post_view is not None:
            tops, windows, pids = scan.post_view
        else:
            windows, error = ax._kwin_windows(min(0.15, end - time.monotonic()))
            if error:
                return {"unavailable": True}
            pids = ax._window_pids(entry.application.get_process_id(), windows)
            tops = ax._toplevels(entry.application, ax._WalkLimits(deadline=end, max_nodes=256))
        evidence = _collect(
            entry.accessible, prior, tops, windows, pids, request["window_id"], end, scan
        )
        return validated(evidence) or {"unavailable": True}
    except Exception:
        return {"unavailable": True}


def _collect(
    field: Any,
    prior: Any,
    tops: list,
    windows: list,
    pids: frozenset[int],
    target: str,
    end: float,
    scan: Any,
) -> dict[str, Any]:
    from kwin_mcp import accessibility as ax

    old = prior.tops[:256] if prior else []
    previous = prior.window_state if prior else {}
    incomplete = not prior or max(len(tops), len(windows), len(prior.tops)) > 256
    tops, windows = tops[:256], windows[:256]
    new = [i for i, top in enumerate(tops) if top not in old]
    retained = [i for i, top in enumerate(tops) if top in old]
    removed = [i for i, top in enumerate(old) if top not in tops]
    order = [old.index(tops[i]) for i in retained]
    data: dict[str, Any] = {
        "truncated": incomplete or len(tops) > 24 or len(removed) > 24,
        "added": len(new),
        "removed": removed[:24],
        "reordered": order != sorted(order),
        "tops": [],
        "windows": [],
        "focus": [],
        "nodes": [],
    }
    current = window_baseline(windows, target, pids)
    changes = []
    for i, (key, flags) in enumerate(current.items()):
        changes.append(
            dict(
                flags,
                ordinal=i,
                added=key not in previous,
                removed=False,
                changed=key in previous and flags != previous[key],
            )
        )
    for i, (key, flags) in enumerate(previous.items()):
        if key not in current:
            changes.append(dict(flags, ordinal=i, added=False, removed=True, changed=False))
    changes.sort(
        key=lambda w: (not (w["added"] or w["changed"] or w["removed"]), not w["same_app"])
    )
    data["windows"] = changes[:48]
    data["truncated"] |= len(changes) > 48
    controlled = []
    seen_focus = []

    def check() -> None:
        if time.monotonic() >= end:
            raise TimeoutError

    def links(node: Any) -> list:
        result = []
        for rel in islice(getattr(node, "get_relation_set", lambda: [])(), 5):
            check()
            kind = rel.get_relation_type().value_nick
            count = rel.get_n_targets()
            for index in range(min(5, count)):
                if len(result) == 4:
                    data["truncated"] = True
                    return result
                dest = rel.get_target(index)
                if node == field and kind == "controller-for":
                    controlled.append(dest)
                result.append(
                    {"kind": kind if kind in RELATIONS else "other", "field": dest == field}
                )
        return result

    def role(node: Any) -> str:
        raw = node.get_role_name().casefold().replace("-", " ").replace("_", " ").strip()
        return raw if raw in ROLES else "other"

    def focus(node: Any, ordinal: int, states: list[str], web: bool) -> None:
        if "focused" not in states or node in seen_focus:
            return
        if len(seen_focus) >= 16:
            data["truncated"] = True
            return
        relation = "other"
        if node == field:
            relation = "self"
        elif node.get_parent() == field:
            relation = "child"
        elif field.get_parent() == node:
            relation = "parent"
        data["focus"].append(
            dict(
                top=ordinal,
                role=role(node),
                editable="editable" in states,
                web=web,
                relation=relation,
            )
        )
        seen_focus.append(node)

    flags: dict[str, Any] = dict(
        focused=False,
        editable=False,
        autocomplete=False,
        same_ancestors=False,
        controls_new=False,
        relations=[],
    )
    data["field"] = flags
    try:
        check()
        states = ax._fresh_states(field)
        flags.update(
            focused="focused" in states,
            editable="editable" in states,
            autocomplete="supports-autocompletion" in states,
        )
        flags["relations"] = links(field)
        if prior:
            node = field
            for ancestor in reversed(prior.ancestors):
                check()
                node = node.get_parent()
                if node != ancestor:
                    break
            else:
                flags["same_ancestors"] = True
        for node in controlled:
            for _ in range(16):
                check()
                if node is None or node in tops:
                    flags["controls_new"] |= node in tops and tops.index(node) in new
                    break
                node = node.get_parent()
    except Exception:
        data["truncated"] = True

    # Preserve focused nodes from the actual guard walk, even below the chain limit.
    for top, node, states, path in getattr(scan, "post_focus", ()):
        try:
            check()
            inside = False
            for ancestor in path:
                check()
                if role(ancestor) == "document web":
                    inside = True
                    break
            focus(node, tops.index(top), states, inside)
        except Exception:
            data["truncated"] = True

    # Collect top-level facts before spending the remaining budget on branches.
    roots = []
    for ordinal in (new + retained)[:24]:
        top = tops[ordinal]
        try:
            check()
            states = ax._fresh_states(top)
            rect = ax._window_rect(top)
            size = rect[2:] if rect else (0, 0)
            claims = (
                sum(
                    w["pid"] in pids
                    and ax._eligible(w)
                    and size in (tuple(w["client"][2:]), tuple(w["buffer"][2:]))
                    for w in windows
                )
                if rect
                else 0
            )
            count = number(top.get_child_count())
            data["tops"].append(
                dict(
                    ordinal=ordinal,
                    previous=old.index(top) if top in old else 0,
                    new=ordinal in new,
                    role=role(top),
                    children=count,
                    width=number(size[0]),
                    height=number(size[1]),
                    showing="showing" in states,
                    visible="visible" in states,
                    active="active" in states,
                    focused="focused" in states,
                    claims=claims,
                    relations=links(top),
                )
            )
            roots.append((ordinal, top, count))
        except Exception:
            data["truncated"] = True
    for ordinal, top, count in roots:
        try:
            pending = deque([(top, count, 0, 1, False)])
            visited = 0
            while pending:
                parent, children, parent_id, depth, web = pending.popleft()
                for index in range(children):
                    check()
                    if visited >= 24 or len(data["nodes"]) >= 96:
                        data["truncated"] = True
                        pending.clear()
                        break
                    node = parent.get_child_at_index(index)
                    kind = role(node)
                    count = number(node.get_child_count())
                    data["nodes"].append(
                        dict(
                            top=ordinal,
                            parent=parent_id,
                            depth=depth,
                            role=kind,
                            children=count,
                            relations=links(node),
                        )
                    )
                    visited += 1
                    inside = web or kind == "document web"
                    focus(node, ordinal, ax._fresh_states(node), inside)
                    if depth < 8:
                        pending.append((node, count, len(data["nodes"]), depth + 1, inside))
                    elif count:
                        data["truncated"] = True
        except Exception:
            data["truncated"] = True
    while len(json.dumps(data)) > MAX_BYTES and data["nodes"]:
        data["truncated"] = True
        del data["nodes"][-8:]
    return data
