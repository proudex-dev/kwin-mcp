"""AT-SPI2 accessibility worker.

Runs via ``python -m kwin_mcp.accessibility_worker --serve --generation <N>`` on the
session's D-Bus: it answers newline-delimited JSON requests on stdin until
stdin closes, one response line per request. The automation engine keeps one
worker per session bus and bumps ``N`` on every (re)spawn.

Operations (``op``):

- ``query``: one filtered pre-order walk (``locator``, ``max_depth``,
  ``max_nodes``, ``text_max_chars``), bounded by node count and time and
  optionally scoped to the top-levels of some KWin windows (``window_ids``).
- ``wait``: ``query`` polled until the matches are present or absent.
- ``resolve``: live element data for refs minted by ``query``/``wait``.
- ``action``: invoke one AT-SPI action on a ref, or on the single
  (element, action) candidate a strict, fail-closed search finds.

Every element a response returns carries a ref ``e<generation>.<n>`` that
names its ``Atspi.Accessible`` in this worker's LRU ref table.
"""

from __future__ import annotations

import difflib
import json
import os
import re
import sys
import time
from collections import OrderedDict
from dataclasses import asdict, dataclass, field, replace
from pathlib import Path
from typing import TYPE_CHECKING, Any, Protocol

import gi

from kwin_mcp import post_snapshot
from kwin_mcp.deadline import valid_deadline
from kwin_mcp.editable_text import TEXT_INPUT_ROLES
from kwin_mcp.models import (
    DEFAULT_MAX_NODES,
    DEFAULT_TEXT_MAX_CHARS,
    SCROLL_INTO_VIEW,
    Locator,
    MatchMode,
)
from kwin_mcp.paste_activation import ActivationRefusedError, ActivationTracker, Evidence
from kwin_mcp.spoken_name import SpokenNameKey, normalize_spoken_name, spoken_name_matches

if TYPE_CHECKING:
    from collections.abc import Callable, Sequence

    from kwin_mcp.geometry import KWinWindow

gi.require_version("Atspi", "2.0")
from gi.repository import Atspi, GLib  # noqa: E402

_MAX_TEXT_CHARS = DEFAULT_TEXT_MAX_CHARS


@dataclass
class ElementInfo:
    """Information about a single UI element.

    ``x``/``y``/``width``/``height`` are global screen coordinates when
    ``mapped`` is true. When ``mapped`` is false the rectangle could not be
    placed on the screen with certainty; ``unavailable`` carries the reason
    and the coordinates must not be used for input. ``ref`` names the element
    in the worker's ref table, ``app`` is its application's name and
    ``window_id`` the KWin id of the window its top-level matched (None for
    application nodes and unmapped top-levels).
    """

    role: str
    name: str
    description: str
    states: list[str]
    x: int
    y: int
    width: int
    height: int
    actions: list[str]
    text: str
    value: float | None
    value_max: float | None
    children_count: int
    depth: int
    has_extents: bool
    mapped: bool
    unavailable: str
    ref: str = ""
    app: str = ""
    window_id: str | None = None


@dataclass
class _WindowMapping:
    """How one AT-SPI top-level maps to a KWin window.

    ``window`` is the matched KWin window dict; ``anchor`` is the screen
    position of the KWin rectangle the AT-SPI window-local coordinates start
    from; ``offset`` is the translation from AT-SPI window-local coordinates
    to screen coordinates. ``reason`` is set whenever the mapping failed.
    """

    window: KWinWindow | None
    reason: str
    rect: tuple[int, int, int, int] | None = None
    offset: tuple[int, int] | None = None
    anchor: tuple[int, int] | None = None
    verify_active: Callable[[list[KWinWindow]], bool] | None = None
    verify_frame: Callable[[list[Any]], bool] | None = None
    completion: KWinWindow | None = None
    evidence: Evidence | None = None
    focused: tuple[Any, int] | None = None


# Shared mapping for elements that are not windows at all (the application
# root node, or AT-SPI children that vanished mid-walk).
_UNMAPPED = _WindowMapping(None, "not-a-window")

# Acting on an element found by an incomplete discovery could trigger the
# wrong control, so any unreadable node in the searched scope — even a
# non-candidate — fails the strict search closed instead of being skipped.
# The depth limit exists for the same reason: no match may hide below it.
_ACTION_SEARCH_MAX_DEPTH = 64
# An alias link is looked for among this many children of a parent; past it the child is kept.
_ALIAS_MAX_SIBLINGS = 512
# Longest sleep between checks for bus events while a request waits.
_IDLE_SLICE_S = 0.02
_IDLE_MIN_EVENTS = 64

# How long a wait for present elements re-polls matches whose window mapping
# failed because KWin's window list changed during the walk.
_WINDOWS_CHANGED_SETTLE_S = 1.0

# Entries of the ref table; the least recently used ref is evicted beyond it.
REF_TABLE_CAPACITY = 4096
# Bound additional peer state reads independently of page size.
_MAX_PASTE_PEERS = 8
_MAX_POST_FOCUS = 16

_REF_PATTERN = re.compile(r"e(\d+)\.(\d+)")


# ── Locator matching ─────────────────────────────────────────────────────


@dataclass(frozen=True)
class _Criteria:
    """A Locator prepared for matching.

    ``app``, ``query`` and ``role`` are lowercased (case-insensitive);
    ``states`` are AT-SPI state nicks compared exactly. Empty values match
    everything, so ``Locator()`` selects every element.
    """

    app: str = ""
    query: str = ""
    role: str = ""
    states: tuple[str, ...] = ()
    match: MatchMode = "substring"
    spoken: SpokenNameKey | None = None

    @classmethod
    def from_locator(cls, locator: Locator) -> _Criteria:
        return cls(
            app=(locator.app or "").lower(),
            query=(
                " ".join((locator.query or "").casefold().split())
                if locator.match == "exact"
                else (locator.query or "").lower()
            ),
            role=(locator.role or "").lower(),
            states=tuple(locator.states or ()),
            match=locator.match,
            spoken=normalize_spoken_name(locator.query or "")
            if locator.match == "spoken"
            else None,
        )

    def matches_app(self, app_name: str) -> bool:
        """Application-name substring, case-insensitive."""
        return self.app in app_name.lower()

    def matches_text(self, name: str, role: str, description: str) -> bool:
        """Role is exact; query is substring text or an exact/spoken accessible name."""
        if self.role and role.lower() != self.role:
            return False
        if not self.query:
            return True
        if self.match == "exact":
            return " ".join(name.casefold().split()) == self.query
        if self.match == "spoken" and self.spoken is not None:
            return spoken_name_matches(self.spoken, normalize_spoken_name(name))
        return (
            self.query in name.lower()
            or self.query in role.lower()
            or self.query in description.lower()
        )

    def matches_states(self, states: list[str]) -> bool:
        """Every required state nick is present, compared case-sensitively."""
        return all(state in states for state in self.states)

    def matches(self, info: ElementInfo) -> bool:
        """Role, query and states; the app is checked once per application."""
        return self.matches_text(info.name, info.role, info.description) and self.matches_states(
            info.states
        )


# ── Ref table ────────────────────────────────────────────────────────────


@dataclass(frozen=True)
class _RefEntry:
    """What a ref names: the element and what is needed to re-read it in place.

    ``role`` is the role at mint time (a changed role makes the ref stale);
    ``application`` is the element's application node and ``toplevel`` its
    depth-1 ancestor (itself at depth 1, None for an application node), from
    which the live window mapping is recomputed. ``scale`` is the device-pixel
    scale of the web document the element sits in (1.0 elsewhere), see
    :func:`_device_pixel_scale`.
    """

    accessible: Atspi.Accessible
    role: str
    app: str
    depth: int
    application: Atspi.Accessible
    toplevel: Atspi.Accessible | None
    scale: float = 1.0
    evidence: Evidence | None = None


class _StaleRefError(Exception):
    """A ref that cannot be resolved; the message is the caller-facing text."""


@dataclass(frozen=True)
class _PasteBaseline:
    """Identities from the last guard, without captions, text or coordinates."""

    node: Any
    ancestors: list[Any]
    tops: list[Any]
    removable: list[Any]
    browser_ui: bool
    announcements: list[Any]
    window_state: dict
    windows: set[tuple[int, str]]
    popups: set[tuple[int, str]]


class _RefTable:
    """LRU map from ``e<generation>.<n>`` refs to the elements they name.

    ``n`` increases monotonically for the life of the worker, so minting the
    same element again yields a new ref. Resolving a ref makes it the most
    recently used; beyond ``capacity`` the least recently used ref is evicted.
    """

    def __init__(self, generation: int = 1, capacity: int = REF_TABLE_CAPACITY) -> None:
        self.generation = generation
        self.capacity = capacity
        self._entries: OrderedDict[str, _RefEntry] = OrderedDict()
        self._counter = 0
        self.paste_baseline: _PasteBaseline | None = None
        self.paste_scan: tuple[str, str, _WalkLimits] | None = None
        self.paste_guard: tuple[str, str, Callable[[float, str], bool]] | None = None

    def __len__(self) -> int:
        return len(self._entries)

    def mint(self, entry: _RefEntry) -> str:
        self._counter += 1
        ref = f"e{self.generation}.{self._counter}"
        self._entries[ref] = entry
        while len(self._entries) > self.capacity:
            self._entries.popitem(last=False)
        return ref

    def resolve(self, ref: str) -> _RefEntry:
        """The entry ``ref`` names, now most recently used; ``_StaleRefError`` otherwise."""
        match = _REF_PATTERN.fullmatch(ref)
        if match is None:
            msg = (
                f"Malformed ref {ref!r}: refs look like e<generation>.<n>, as element_query "
                "returns them.\nRe-run element_query and copy a ref."
            )
            raise _StaleRefError(msg)
        if int(match.group(1)) != self.generation:
            msg = f"Stale ref {ref} (AT-SPI worker restarted); re-run element_query."
            raise _StaleRefError(msg)
        entry = self._entries.get(ref)
        if entry is None:
            msg = (
                f"Stale ref {ref} (evicted from the ref table or never issued); "
                "re-run element_query."
            )
            raise _StaleRefError(msg)
        self._entries.move_to_end(ref)
        return entry


# The worker's ref table; ``_serve`` replaces it with one for its generation.
_REFS = _RefTable()


# ── query / wait: the lenient filtered walk ──────────────────────────────


@dataclass
class _Found:
    """One element a walk selected, with its mapping and the entry a ref will name."""

    info: ElementInfo
    mapping: _WindowMapping
    entry: _RefEntry


# A walk stops (and reports itself truncated) after this long, well inside the
# engine's 30 s request timeout, so a slow application yields a partial
# result instead of a killed worker.
_WALK_TIME_BUDGET_S = 20.0


@dataclass
class _WalkLimits:
    """The bounds and scope of one walk, and what it visited.

    ``max_depth`` None visits every depth; ``<= 0`` visits application nodes
    only. ``max_nodes <= 0`` lifts the node cap. ``text_max_chars`` caps each
    element's Text content (``<= 0``: no cap). ``windows``, when set, keeps
    the walk inside the AT-SPI top-levels mapped to those KWin window ids
    (and their applications' nodes). ``visited`` counts the nodes read;
    ``truncated`` is ``"max_nodes"`` or ``"time"`` when a bound stopped the
    walk before every node in its scope was read, else empty.
    """

    max_depth: int | None = None
    max_nodes: int = DEFAULT_MAX_NODES
    time_budget_s: float = _WALK_TIME_BUDGET_S
    text_max_chars: int | None = _MAX_TEXT_CHARS
    windows: frozenset[str] | None = None
    visited: int = 0
    truncated: str = ""
    deadline: float = 0.0
    # Lowercased roles of the nodes read, and how many nodes or child lists
    # could not be read, for role suggestions.
    roles: set[str] = field(default_factory=set)
    unreadable: int = 0
    paste_mapping_error: str = ""
    post_paste_field: Any | None = None
    post_detail: str = ""
    post_view: tuple[list[Any], list[KWinWindow], frozenset[int]] | None = None
    post_focus: list[tuple[Any, Any, list[str], list[Any]]] = field(default_factory=list)
    field_focus_proxy: Any | None = None
    arm_paste: bool = False
    paste_guard: Callable[[float, str], bool] | None = None
    removable: list[Any] = field(default_factory=list)
    editable_tops: list[Any] = field(default_factory=list)
    announcements: list[tuple[Any, Any]] = field(default_factory=list)
    idle_editors: list[Any] = field(default_factory=list)

    def __post_init__(self) -> None:
        if not valid_deadline(self.deadline) or not valid_deadline(self.time_budget_s):
            raise ValueError("Invalid walk deadline")

    def start(self) -> None:
        """Reset the counters and start the clock for a new walk."""
        self.visited, self.truncated = 0, ""
        self.paste_mapping_error = ""
        self.roles, self.unreadable = set(), 0
        self.deadline = time.monotonic() + self.time_budget_s

    def allows_depth(self, depth: int) -> bool:
        return self.max_depth is None or depth <= self.max_depth

    def admit(self) -> bool:
        """Count one more node, or stop the walk when a bound is reached."""
        if self.truncated:
            return False
        if 0 < self.max_nodes <= self.visited:
            self.truncated = "max_nodes"
            return False
        if time.monotonic() >= self.deadline:
            self.truncated = "time"
            return False
        self.visited += 1
        return True

    def report(self, criteria: _Criteria | None = None, found: int = 1) -> dict[str, Any]:
        """``visited`` and ``truncated``; ``role_suggestions`` when no node had the role.

        A complete walk (every depth, not truncated, every node readable) that
        found nothing for a ``role`` no node in scope has gets
        ``role_suggestions``: the roles seen that contain it or are close to it.
        """
        report: dict[str, Any] = {"visited": self.visited, "truncated": self.truncated}
        role = "" if criteria is None else criteria.role
        complete = not self.truncated and self.max_depth is None and not self.unreadable
        if role and not found and complete and role not in self.roles:
            report["role_suggestions"] = _close_roles(role, self.roles)
        return report


def _close_roles(role: str, seen: set[str]) -> list[str]:
    """Up to five roles in ``seen`` that contain ``role`` or are spelled like it."""
    containing = [r for r in sorted(seen) if role in r or r in role]
    close = difflib.get_close_matches(role, sorted(seen), n=5, cutoff=0.6)
    return list(dict.fromkeys(containing + close))[:5]


class _ScopeUnavailableError(Exception):
    """A window-scoped walk cannot tell which top-levels belong to the window."""


def _owns_window(app: Atspi.Accessible, kwin: list[KWinWindow], pids: frozenset[int]) -> bool:
    """Whether the application ``app`` may own a KWin window of one of ``pids``."""
    try:
        pid = int(app.get_process_id())
    except Exception:
        return False
    return pid > 0 and not _window_pids(pid, kwin).isdisjoint(pids)


def _walk(
    criteria: _Criteria, limits: _WalkLimits, *, paste_window: str | None = None
) -> list[_Found]:
    """One filtered pre-order walk from the application nodes (depth 0).

    Elements deeper than ``limits.max_depth`` are not visited, and the walk
    stops at ``limits.max_nodes`` nodes or its time budget (``limits`` then
    records why). Non-matching elements are hidden but their children are
    still searched. A node that cannot be read is skipped with its subtree;
    applications without children are included. A window-scoped walk
    (``limits.windows``) skips applications that own none of those windows
    and top-levels not mapped to one of them; it raises
    ``_ScopeUnavailableError`` when KWin's window list cannot be read.
    """
    limits.start()
    kwin_before, kwin_error = _kwin_windows()
    scoped = limits.windows is not None
    target_pids: frozenset[int] = frozenset()
    if limits.windows is not None:
        if kwin_error:
            msg = f"Cannot scope the walk to a window: KWin window list unavailable ({kwin_error})"
            raise _ScopeUnavailableError(msg)
        target_pids = frozenset(w["pid"] for w in kwin_before if w["id"] in limits.windows)
    found: list[_Found] = []
    mappings_by_app: dict[frozenset[int], list[_WindowMapping]] = {}
    scales = _OutputScales()
    desktop = Atspi.get_desktop(0)
    for app in _children(desktop, limits=limits):
        if scoped and not _owns_window(app, kwin_before, target_pids):
            continue
        try:
            app_name = app.get_name() or ""
        except Exception:
            limits.unreadable += 1
            continue
        if not criteria.matches_app(app_name):
            continue
        if not limits.admit():
            break
        try:
            app_info = _extract_info(app, 0, limits.text_max_chars)
        except Exception:
            limits.unreadable += 1
            continue
        selected: list[tuple[Atspi.Accessible, _WindowMapping]] = []
        if scoped or limits.allows_depth(1):
            try:
                pids, mappings, toplevels = _resolve_app(
                    app, kwin_before, kwin_error, paste_window=paste_window, limits=limits
                )
            except ActivationRefusedError:
                raise
            except Exception:
                # Unscoped, the application node is still listed without its windows.
                limits.unreadable += 1
                pids, mappings, toplevels = frozenset(), [], []
            mappings_by_app.setdefault(pids, []).extend(mappings)
            # A top-level that vanished mid-walk may have held the elements sought.
            limits.unreadable += sum(1 for toplevel in toplevels if toplevel is None)
            selected = [
                (toplevel, mapping)
                for toplevel, mapping in zip(toplevels, mappings, strict=True)
                if toplevel is not None and _in_scope(mapping, limits.windows)
            ]
            if scoped and not selected:
                continue
        limits.roles.add(app_info.role.lower())
        if criteria.matches(app_info):
            entry = _RefEntry(app, app_info.role, app_name, 0, app, None)
            found.append(_Found(app_info, _UNMAPPED, entry))
        if not limits.allows_depth(1):
            continue
        for toplevel, mapping in selected:
            if mapping.focused is not None:
                # Paste mapping has already scanned every matching subtree.
                node, depth = mapping.focused
                try:
                    info = _extract_info(node, depth, None)
                except Exception:
                    raise ActivationRefusedError("focus_unreadable") from None
                if "focused" not in info.states or _focus_kind(info.role, info.states) != "input":
                    raise ActivationRefusedError("focus_changed")
                entry = _RefEntry(
                    node, info.role, app_name, depth, app, toplevel, evidence=mapping.evidence
                )
                found.append(_Found(info, mapping, entry))
                continue
            scope = _Scope(app, app_name, toplevel, mapping, scales)
            _collect(toplevel, scope, limits, criteria, found)

    _apply_stability(mappings_by_app, kwin_before, kwin_error)
    if paste_window is not None:
        frames = [frame for mappings in mappings_by_app.values() for frame in mappings]
        if not any(m.window and m.window["id"] == paste_window for m in frames):
            if any(m.reason == "windows-changed" for m in frames):
                limits.paste_mapping_error = "frame_changed"
            elif any(m.reason in {"ambiguous", "ambiguous-window-match"} for m in frames):
                limits.paste_mapping_error = "ambiguous_frames"
            else:
                limits.paste_mapping_error = "focus_unmapped"
    for item in found:
        _finalize(item.info, item.mapping)
    return found


def _in_scope(mapping: _WindowMapping, windows: frozenset[str] | None) -> bool:
    """Whether a top-level with ``mapping`` lies in a walk scoped to ``windows``."""
    return windows is None or (mapping.window is not None and mapping.window["id"] in windows)


@dataclass(frozen=True)
class _Scope:
    """The application and top-level a subtree belongs to."""

    application: Atspi.Accessible
    app: str
    toplevel: Atspi.Accessible
    mapping: _WindowMapping
    scales: _OutputScales


def _collect(
    toplevel: Atspi.Accessible,
    scope: _Scope,
    limits: _WalkLimits,
    criteria: _Criteria,
    found: list[_Found],
) -> None:
    """Add the matching elements of ``toplevel``'s subtree (depth 1) to ``found``.

    Iterative pre-order, so neither a very deep tree nor an application whose
    tree loops back on itself can exhaust the interpreter stack: the node
    budget ends a loop. Each pending node carries the device-pixel scale
    inherited from an enclosing web document and its parent's window-local
    logical rectangle.
    """
    pending: list[tuple[Atspi.Accessible, int, float, tuple[int, int, int, int] | None]] = [
        (toplevel, 1, 1.0, None)
    ]
    while pending:
        element, depth, scale, parent_rect = pending.pop()
        if not limits.allows_depth(depth):
            continue
        if not limits.admit():
            return
        try:
            info = _extract_info(element, depth, limits.text_max_chars)
        except Exception:
            limits.unreadable += 1
            continue
        if scale == 1.0 and info.role == _WEB_DOCUMENT_ROLE and info.has_extents:
            rect = (info.x, info.y, info.width, info.height)
            scale = _device_pixel_scale(rect, parent_rect, scope.scales)
        _to_logical(info, scale)
        limits.roles.add(info.role.lower())
        if criteria.matches(info):
            entry = _RefEntry(
                element, info.role, scope.app, depth, scope.application, scope.toplevel, scale
            )
            found.append(_Found(info, scope.mapping, entry))
        if not limits.allows_depth(depth + 1):
            continue
        own_rect = (info.x, info.y, info.width, info.height) if info.has_extents else None
        children = _children(element, info.children_count, limits)
        pending.extend((child, depth + 1, scale, own_rect) for child in reversed(children))


def _children(
    element: Atspi.Accessible, count: int | None = None, limits: _WalkLimits | None = None
) -> list[Atspi.Accessible]:
    """The readable children of ``element``; unreadable ones are left out (and
    counted in ``limits.unreadable``)."""
    if count is None:
        try:
            count = element.get_child_count()
        except Exception:
            if limits is not None:
                limits.unreadable += 1
            return []
    children: list[Atspi.Accessible] = []
    for index in range(count):
        try:
            child = element.get_child_at_index(index)
        except Exception:
            if limits is not None:
                limits.unreadable += 1
            continue
        if child is not None:
            children.append(child)
        elif limits is not None:
            limits.unreadable += 1
    return children


def _mint(item: _Found) -> dict[str, Any]:
    """Give a found element a new ref and serialize it."""
    item.info.ref = _REFS.mint(item.entry)
    item.info.app = item.entry.app
    return asdict(item.info)


def query_elements(
    locator: Locator, limits: _WalkLimits | None = None
) -> tuple[list[dict[str, Any]], dict[str, Any]]:
    """Every element matching ``locator`` within ``limits``, in pre-order, with refs.

    Returns the elements and the walk report (``visited``, ``truncated``, and
    ``role_suggestions`` when no node in scope had the requested role).
    """
    limits = limits or _WalkLimits()
    criteria = _Criteria.from_locator(locator)
    elements = [_mint(item) for item in _walk(criteria, limits)]
    return elements, limits.report(criteria, len(elements))


def wait_elements(
    locator: Locator,
    limits: _WalkLimits | None = None,
    until: str = "present",
    timeout_ms: int = 5000,
    poll_interval_ms: int = 200,
) -> dict[str, Any]:
    """Poll the ``locator`` walk until its matches are present (``>= 1``) or absent (none).

    ``timeout_ms <= 0`` polls exactly once; negative values of both
    ``timeout_ms`` and ``poll_interval_ms`` count as 0. A truncated walk (see
    :class:`_WalkLimits`) cannot prove absence, so it never satisfies
    ``until="absent"``; the last walk's report is returned under ``walk``. Present matches whose
    window mapping failed only because KWin's window list changed during the
    walk are re-polled for up to ``_WINDOWS_CHANGED_SETTLE_S`` (bounded by the
    timeout) and then returned as they are. A timeout is data:
    ``satisfied=False`` with the matches of the last poll.
    """
    criteria = _Criteria.from_locator(locator)
    limits = limits or _WalkLimits()
    interval = max(poll_interval_ms, 0) / 1000.0
    start = time.monotonic()
    deadline = start + max(timeout_ms, 0) / 1000.0
    settle_deadline: float | None = None
    while True:
        found = _walk(criteria, limits)
        now = time.monotonic()
        if until == "absent":
            satisfied = not found and not limits.truncated
        else:
            satisfied = bool(found)
            if satisfied and any(item.info.unavailable == "windows-changed" for item in found):
                # KWin's window list changed during the walk (typically a
                # window still opening): re-poll briefly so the caller gets
                # coordinates, then return what is there.
                if settle_deadline is None:
                    settle_deadline = min(deadline, now + _WINDOWS_CHANGED_SETTLE_S)
                if now < settle_deadline:
                    _idle(min(interval, settle_deadline - now))
                    continue
        if satisfied or now >= deadline:
            return {
                "elements": [_mint(item) for item in found],
                "satisfied": satisfied,
                "elapsed_ms": round((now - start) * 1000),
                "walk": limits.report(criteria, len(found)),
            }
        _idle(min(interval, deadline - now))


def _idle(seconds: float) -> None:
    """Wait ``seconds`` while dispatching the bus events queued on the main context.

    A request is answered inside the main loop's stdin callback, so events
    that arrive meanwhile (a popup announcing itself while a wait polls for
    its items) would otherwise wait for the reply. GLib does not re-enter the
    stdin watch that is being dispatched, so no second request starts here.
    """
    end = time.monotonic() + max(seconds, 0.0)
    context = GLib.MainContext.default()
    # Even a zero wait dispatches a few queued events, so polling never starves them.
    budget = _IDLE_MIN_EVENTS
    while True:
        while context.pending() and (budget > 0 or time.monotonic() < end):
            context.iteration(False)
            budget -= 1
        left = end - time.monotonic()
        if left <= 0:
            return
        time.sleep(min(left, _IDLE_SLICE_S))


# ── resolve: live data for minted refs ───────────────────────────────────


@dataclass
class _Resolved:
    """A ref resolved against the live tree: its entry and info, or the error text."""

    ref: str
    entry: _RefEntry | None = None
    info: ElementInfo | None = None
    error: str = ""


def _resolve_refs(
    refs: list[str],
    *,
    read_text: bool = True,
    paste_window: str | None = None,
    limits: _WalkLimits | None = None,
    after_paste: bool = False,
    observe_paste: Callable[[Any, str], None] | None = None,
) -> list[_Resolved]:
    """Re-read every ref's element with its live rect and window mapping.

    A ref is stale when it is malformed, of another generation, unknown or
    evicted, when its element is defunct or unreadable, or when its role
    changed (a changed name is tolerated). Every application involved is
    mapped once against one KWin window snapshot, with the same stability
    check as a walk.
    """
    kwin_before, kwin_error = _kwin_windows()
    apps: list[tuple[Atspi.Accessible, list[Atspi.Accessible | None], list[_WindowMapping]]] = []
    mappings_by_app: dict[frozenset[int], list[_WindowMapping]] = {}
    results: list[_Resolved] = []
    pending: list[tuple[ElementInfo, _WindowMapping]] = []

    def toplevel_mapping(entry: _RefEntry) -> _WindowMapping:
        if entry.toplevel is None:
            return _UNMAPPED
        record = next((item for item in apps if item[0] is entry.application), None)
        if record is None:
            try:
                pids, mappings, toplevels = _resolve_app(
                    entry.application,
                    kwin_before,
                    kwin_error,
                    paste_window=paste_window,
                    limits=limits,
                )
            except ActivationRefusedError:
                raise
            except Exception:
                pids, mappings, toplevels = frozenset(), [], []
            mappings_by_app.setdefault(pids, []).extend(mappings)
            record = (entry.application, list(toplevels), mappings)
            apps.append(record)
        for toplevel, mapping in zip(record[1], record[2], strict=True):
            if toplevel is not None and toplevel == entry.toplevel:
                return mapping
        # The top-level is no longer one of its application's children.
        return _WindowMapping(None, "window-set-mismatch")

    for ref in refs:
        try:
            entry = _REFS.resolve(ref)
        except _StaleRefError as exc:
            results.append(_Resolved(ref, error=str(exc)))
            continue
        try:
            info = _extract_info(
                entry.accessible, entry.depth, _MAX_TEXT_CHARS if read_text else None
            )
            _to_logical(info, entry.scale)
        except Exception:
            info = None
        if info is None or "defunct" in info.states:
            error = f"Stale ref {ref} (element no longer exists); re-run element_query."
            results.append(_Resolved(ref, entry, error=error))
            continue
        if info.role != entry.role:
            error = (
                f"Stale ref {ref} (role changed from '{entry.role}' to '{info.role}'); "
                "re-run element_query."
            )
            results.append(_Resolved(ref, entry, error=error))
            continue
        info.ref, info.app = ref, entry.app
        if after_paste and limits is not None:
            limits.post_paste_field = entry.accessible
        mapping = toplevel_mapping(entry)
        if paste_window is not None and (
            entry.evidence != mapping.evidence
            or (mapping.focused is not None and mapping.focused[0] != entry.accessible)
        ):
            raise ActivationRefusedError("focus_changed")
        if observe_paste is not None and mapping.focused is not None:
            # Text calls may block or change focus. Keep them inside the
            # two snapshots, before final activation and ancestry checks.
            observe_paste(entry.accessible, info.role)
        pending.append((info, mapping))
        results.append(_Resolved(ref, entry, info))

    _apply_stability(mappings_by_app, kwin_before, kwin_error)
    for info, mapping in pending:
        _finalize(info, mapping)
    return results


def resolve_refs(refs: list[str]) -> list[dict[str, Any]]:
    """``{ref, ok: true, element}`` or ``{ref, ok: false, error}`` per ref, in order."""
    out: list[dict[str, Any]] = []
    for resolved in _resolve_refs(refs):
        if resolved.info is None:
            out.append({"ref": resolved.ref, "ok": False, "error": resolved.error})
        else:
            out.append({"ref": resolved.ref, "ok": True, "element": asdict(resolved.info)})
    return out


# ── action: invoke by ref or by strict locator ───────────────────────────


class _IncompleteDiscoveryError(Exception):
    """A read needed to evaluate every element in scope failed.

    ``application`` names the application whose subtree could not be read
    completely; it is empty when the failure precedes any application.
    """

    def __init__(self, reason: str) -> None:
        super().__init__(reason)
        self.application = ""


class _ActionRefusedError(Exception):
    """No action was invoked; the message is the caller-facing text."""


def _incomplete_discovery_message(exc: _IncompleteDiscoveryError, app_filter: str) -> str:
    """Refusal text naming the incompletely read application and how to get around it."""
    if not exc.application:
        return f"Incomplete discovery: {exc}"
    message = f"Incomplete discovery in application '{exc.application}': {exc}."
    if app_filter:
        # Already scoped: only a ref, which skips the search, gets past it.
        return message + "\nFind the element with element_query, then act on its ref."
    return message + f"\nSet app='{exc.application}' to scope the search."


def _exposed(actions: list[str]) -> str:
    return ", ".join(actions) if actions else "(none)"


@dataclass
class _Candidate:
    """One (element, action) pair a strict search found."""

    entry: _RefEntry
    name: str
    action: str


def _strict_candidates(
    criteria: _Criteria, wanted: str | Sequence[str], *, component: bool = False
) -> tuple[list[_Candidate], list[str]]:
    """One preferred matching action per element, with fail-closed discovery.

    With ``component`` every matching element that has a Component interface
    (a position) is a candidate for ``scroll_into_view`` instead.
    """
    priorities = [wanted.lower()] if isinstance(wanted, str) else [a.lower() for a in wanted]
    candidates: list[_Candidate] = []
    exposed: list[str] = []
    scales = _OutputScales()

    def visit(
        element: Atspi.Accessible,
        application: Atspi.Accessible,
        app_name: str,
        toplevel: Atspi.Accessible | None,
        depth: int,
        scale: float = 1.0,
        parent: Atspi.Accessible | None = None,
    ) -> None:
        if depth > _ACTION_SEARCH_MAX_DEPTH:
            msg = f"accessibility subtree deeper than {_ACTION_SEARCH_MAX_DEPTH} levels"
            raise _IncompleteDiscoveryError(msg)
        try:
            name = element.get_name() or ""
        except Exception as exc:
            raise _IncompleteDiscoveryError(f"could not read element name: {exc}") from exc
        try:
            role = element.get_role_name() or "unknown"
        except Exception as exc:
            raise _IncompleteDiscoveryError(f"could not read element role: {exc}") from exc
        try:
            description = element.get_description() or ""
        except Exception as exc:
            raise _IncompleteDiscoveryError(f"could not read element description: {exc}") from exc
        if scale == 1.0 and role == _WEB_DOCUMENT_ROLE and parent is not None:
            own_rect = _window_rect(element)
            if own_rect is not None:
                scale = _device_pixel_scale(own_rect, _window_rect(parent), scales)

        matched = criteria.matches_text(name, role, description)
        if matched and criteria.states:
            try:
                states = _state_nicks(element)
            except Exception as exc:
                raise _IncompleteDiscoveryError(f"could not read element states: {exc}") from exc
            matched = criteria.matches_states(states)

        if matched and component:
            try:
                has_component = element.get_component_iface() is not None
            except Exception as exc:
                msg = f"could not read component interface: {exc}"
                raise _IncompleteDiscoveryError(msg) from exc
            if has_component:
                entry = _RefEntry(element, role, app_name, depth, application, toplevel, scale)
                candidates.append(_Candidate(entry, name, SCROLL_INTO_VIEW))
        elif matched:
            # An element without an Action interface is not a candidate;
            # every other failure to enumerate its actions is a read fault.
            try:
                action_iface = element.get_action_iface()
            except Exception as exc:
                raise _IncompleteDiscoveryError(f"could not read action interface: {exc}") from exc
            if action_iface is not None:
                try:
                    action_count = action_iface.get_n_actions()
                except Exception as exc:
                    raise _IncompleteDiscoveryError(f"could not read action count: {exc}") from exc
                matched_actions: dict[str, str] = {}
                for index in range(action_count):
                    try:
                        available = action_iface.get_action_name(index) or ""
                    except Exception as exc:
                        msg = f"could not read action name: {exc}"
                        raise _IncompleteDiscoveryError(msg) from exc
                    if available and available not in exposed:
                        exposed.append(available)
                    key = available.lower()
                    if key in priorities:
                        matched_actions.setdefault(key, available)
                chosen = next(
                    (matched_actions[a] for a in priorities if a in matched_actions), None
                )
                if chosen is not None:
                    entry = _RefEntry(element, role, app_name, depth, application, toplevel, scale)
                    candidates.append(_Candidate(entry, name, chosen))

        if depth == 0:
            # The application's real top-levels, without aliases (see _toplevels).
            try:
                children = _toplevels(element)
            except Exception as exc:
                raise _IncompleteDiscoveryError(f"could not read top-levels: {exc}") from exc
        else:
            try:
                child_count = element.get_child_count()
            except Exception as exc:
                raise _IncompleteDiscoveryError(f"could not read child count: {exc}") from exc
            children = []
            for index in range(child_count):
                try:
                    children.append(element.get_child_at_index(index))
                except Exception as exc:
                    raise _IncompleteDiscoveryError(f"could not read child: {exc}") from exc
        for child in children:
            if child is not None:
                child_toplevel = child if depth == 0 else toplevel
                visit(child, application, app_name, child_toplevel, depth + 1, scale, element)

    desktop = Atspi.get_desktop(0)
    try:
        app_count = desktop.get_child_count()
    except Exception as exc:
        raise _IncompleteDiscoveryError(f"could not read desktop child count: {exc}") from exc
    for index in range(app_count):
        try:
            app = desktop.get_child_at_index(index)
        except Exception as exc:
            raise _IncompleteDiscoveryError(f"could not read desktop child: {exc}") from exc
        if app is None:
            continue
        # The app filter decides scope, so the name of every application is
        # needed even when a filter would later exclude it.
        try:
            app_name = app.get_name() or ""
        except Exception as exc:
            raise _IncompleteDiscoveryError(f"could not read application name: {exc}") from exc
        if not criteria.matches_app(app_name):
            continue
        try:
            visit(app, app, app_name, None, 0)
        except _IncompleteDiscoveryError as exc:
            # An application that stopped answering (e.g. a stopped process) can
            # report an empty name instead of failing; name it by its process so
            # the remedy can still say which app= to scope to.
            exc.application = app_name or _process_name(app)
            raise
    return candidates, exposed


def _process_name(app: _AccessibleApp) -> str:
    """The process name (``/proc/<pid>/comm``) behind an AT-SPI application, or ""."""
    try:
        pid = int(app.get_process_id())
        return Path(f"/proc/{pid}/comm").read_text(encoding="utf-8").strip()
    except Exception:
        return ""


def _action_by_ref(
    ref: str, action_name: str | Sequence[str]
) -> tuple[_RefEntry, ElementInfo, object, int, str]:
    """The live element and first available action in the caller's priority order."""
    resolved = _resolve_refs([ref])[0]
    if resolved.entry is None or resolved.info is None:
        raise _ActionRefusedError(resolved.error)
    entry, info = resolved.entry, resolved.info
    try:
        action_iface = entry.accessible.get_action_iface()
        names: list[str] = []
        if action_iface is not None:
            names = [
                action_iface.get_action_name(index) or ""
                for index in range(action_iface.get_n_actions())
            ]
    except Exception as exc:
        msg = f"Stale ref {ref} (element no longer exists); re-run element_query."
        raise _ActionRefusedError(msg) from exc
    requested = [action_name] if isinstance(action_name, str) else list(action_name)
    for wanted in requested:
        indexes = [index for index, name in enumerate(names) if name.lower() == wanted.lower()]
        if action_iface is not None and indexes:
            index = next((i for i in indexes if names[i] == wanted), indexes[0])
            return entry, info, action_iface, index, names[index]
    action_desc = (
        f"no AT-SPI action {requested[0]!r}"
        if len(requested) == 1
        else f"none of AT-SPI actions {requested!r}"
    )
    exposed = [n for n in names if n]
    # Without any action there is no name to pick: point at the input tools instead.
    remedy = (
        "Use one of those action names."
        if exposed
        else "Use pointer_click(target={ref}) or keyboard input instead."
    )
    msg = (
        f'Element {ref} [{info.role}] "{info.name}" has {action_desc}; '
        f"it exposes: {_exposed(exposed)}.\n{remedy}"
    )
    raise _ActionRefusedError(msg)


def _action_by_locator(
    locator: Locator, action_name: str | Sequence[str]
) -> tuple[_RefEntry, ElementInfo, object, int, str]:
    """The single (element, action) candidate of a strict search; refuse anything else."""
    ref, action = _strict_ref(locator, action_name)
    return _action_by_ref(ref, action)


def _strict_ref(
    locator: Locator, action_name: str | Sequence[str], *, component: bool = False
) -> tuple[str, str]:
    """The ref and action of the single strict-search candidate; refuse anything else."""
    criteria = _Criteria.from_locator(locator)
    try:
        candidates, exposed = _strict_candidates(criteria, action_name, component=component)
    except _IncompleteDiscoveryError as exc:
        raise _ActionRefusedError(_incomplete_discovery_message(exc, criteria.app)) from exc
    desc = locator.describe()
    requested = [action_name] if isinstance(action_name, str) else list(action_name)
    if not candidates and component:
        msg = (
            f"No element matching {desc} has a position to scroll into view.\n"
            "Check the locator with element_query."
        )
        raise _ActionRefusedError(msg)
    if not candidates:
        target_desc = (
            f"AT-SPI action {requested[0]!r}"
            if len(requested) == 1
            else f"any AT-SPI action in {requested!r}"
        )
        msg = (
            f"No element matching {desc} exposes {target_desc}. "
            f"Matching elements expose: {_exposed(exposed)}.\n"
            "Use one of those action names, or check the locator with element_query."
        )
        raise _ActionRefusedError(msg)
    refs = [_REFS.mint(candidate.entry) for candidate in candidates]
    if len(candidates) > 1:
        listed = "; ".join(
            f'[{candidate.entry.role}] "{candidate.name}" in {candidate.entry.app} ({ref})'
            for candidate, ref in zip(candidates, refs, strict=True)
        )
        expose_desc = f"{requested[0]!r}" if len(requested) == 1 else f"an action in {requested!r}"
        msg = (
            f"Refused ambiguous AT-SPI action: {len(candidates)} elements matching {desc} "
            f"expose {expose_desc}: {listed}\n"
            "Narrow the locator (role, states, app) or act on one ref."
        )
        raise _ActionRefusedError(msg)
    return refs[0], candidates[0].action


_SCROLL_REMEDY = (
    "Scroll its container with pointer_scroll or keyboard_press (e.g. Page_Down), "
    "then re-run element_query."
)
# How long scroll_into_view waits for the element's extents to settle (smooth
# scrolling, asynchronous layout) and how often it reads them meanwhile.
_SCROLL_SETTLE_S = 1.5
_SCROLL_POLL_S = 0.05
# Unchanged extents count as settled only after this long: a toolkit can
# report the old position for a moment after scroll_to returns.
_SCROLL_MIN_WAIT_S = 0.3


def scroll_into_view(address: dict[str, Any]) -> dict[str, Any]:
    """Scroll ``{ref}`` or the strict ``{strict: locator}`` match into view.

    Calls ``Component.scroll_to(ANYWHERE)``, then re-reads the element until
    its extents settle, and returns it with its new position. A missing
    Component interface or a toolkit that does not scroll is a refusal.
    """
    if "ref" in address:
        ref = str(address["ref"])
    else:
        locator = Locator.model_validate(address.get("strict") or {})
        ref, _action = _strict_ref(locator, SCROLL_INTO_VIEW, component=True)
    resolved = _resolve_refs([ref])[0]
    if resolved.entry is None or resolved.info is None:
        raise _ActionRefusedError(resolved.error)
    entry, info = resolved.entry, resolved.info
    label = f'{ref} [{info.role}] "{info.name}"'
    try:
        component = entry.accessible.get_component_iface()
    except Exception as exc:
        msg = f"Stale ref {ref} (element no longer exists); re-run element_query."
        raise _ActionRefusedError(msg) from exc
    if component is None:
        msg = (
            f"Element {label} has no AT-SPI Component interface, so it has no "
            f"position to scroll into view.\n{_SCROLL_REMEDY}"
        )
        raise _ActionRefusedError(msg)
    try:
        scrolled = bool(Atspi.Component.scroll_to(component, Atspi.ScrollType.ANYWHERE))
    except Exception as exc:
        reason = f"Component.scroll_to failed: {exc}"
    else:
        reason = "" if scrolled else "Component.scroll_to returned false"
    if reason:
        msg = f"{entry.app} could not scroll {label} into view ({reason}).\n{_SCROLL_REMEDY}"
        raise _ActionRefusedError(msg)
    settled = _settled(ref, info)
    return {
        "matches": 1,
        "app": entry.app,
        "role": settled.role,
        "name": settled.name,
        "action": SCROLL_INTO_VIEW,
        "invoked": True,
        "element": asdict(settled),
    }


def _settled(ref: str, before: ElementInfo) -> ElementInfo:
    """``ref`` re-read until two reads agree on its rect (after a short minimum wait)."""
    start = time.monotonic()
    last = before
    while True:
        _idle(_SCROLL_POLL_S)
        resolved = _resolve_refs([ref])[0]
        if resolved.info is None:
            return last
        current = resolved.info
        elapsed = time.monotonic() - start
        same = _rect_of(current) == _rect_of(last)
        moved = _rect_of(current) != _rect_of(before)
        if (same and (moved or elapsed >= _SCROLL_MIN_WAIT_S)) or elapsed >= _SCROLL_SETTLE_S:
            return current
        last = current


def _rect_of(info: ElementInfo) -> tuple[object, ...]:
    return (info.x, info.y, info.width, info.height, info.mapped)


def invoke_action(address: dict[str, Any], action_name: str | Sequence[str]) -> dict[str, Any]:
    """Invoke one AT-SPI action on ``{ref}`` or on the strict ``{strict: locator}`` match.

    The ref path skips the search: the element must still be alive with its
    role unchanged and expose the action (case-insensitive). The strict path
    counts (element, action) candidates over a fail-closed walk; anything
    but exactly one raises :class:`_ActionRefusedError` and nothing is invoked.

    If the dispatch itself raises, the result carries ``invoked: None`` and
    the exception text in ``error``: the request was sent and the action may
    have run.
    """
    requested = [action_name] if isinstance(action_name, str) else list(action_name)
    if [name.lower() for name in requested] == [SCROLL_INTO_VIEW]:
        return scroll_into_view(address)
    if "ref" in address:
        entry, info, action_iface, index, actual = _action_by_ref(str(address["ref"]), action_name)
    else:
        locator = Locator.model_validate(address.get("strict") or {})
        entry, info, action_iface, index, actual = _action_by_locator(locator, action_name)
    result: dict[str, Any] = {
        "matches": 1,
        "app": entry.app,
        "role": info.role,
        "name": info.name,
        "action": actual,
        "element": asdict(info),
    }
    try:
        result["invoked"] = bool(Atspi.Action.do_action(action_iface, index))
    except Exception as exc:
        # The request was sent but no reply arrived (e.g. a D-Bus timeout
        # because the action opened a modal dialog): it may still have run.
        result["invoked"] = None
        result["error"] = str(exc)
    return result


def _finalize(info: ElementInfo, mapping: _WindowMapping) -> ElementInfo:
    """Turn window-local extents into screen coordinates, or mark unavailable.

    Element-level problems (no extents at all, empty rectangle) win over
    mapping problems: an element without a rectangle has no position to
    translate regardless of whether its window was identified. ``window_id``
    is the matched KWin window either way.
    """
    info.window_id = None if mapping.window is None else mapping.window["id"]
    if not info.has_extents:
        info.mapped = False
        info.unavailable = "no-extents"
    elif info.width <= 0 or info.height <= 0:
        info.mapped = False
        info.unavailable = "empty-extents"
    elif mapping.offset is not None:
        info.x += mapping.offset[0]
        info.y += mapping.offset[1]
        info.mapped = True
        info.unavailable = ""
    else:
        info.mapped = False
        info.unavailable = mapping.reason or "unmapped"
    return info


def _state_nicks(element: Atspi.Accessible) -> list[str]:
    """The element's active AT-SPI state nicks.

    ``get_states()`` returns only the active members, which is both cheaper
    than probing every enum value and portable: GI enum types are not
    iterable in newer PyGObject releases.
    """
    return [state.value_nick for state in element.get_state_set().get_states() if state.value_nick]


# ── AT-SPI top-level → KWin window mapping ───────────────────────────────
#
# AT-SPI reports window-local coordinates (CoordType.WINDOW); a Wayland
# client cannot know where the compositor placed it. KWin does know, so each
# AT-SPI top-level is matched to exactly one KWin window and the whole
# subtree is translated by the origin of the KWin rectangle it matched.
# Any uncertainty — the KWin query failing, no candidate, several
# candidates, a window set that changed mid-walk — fails closed: elements
# report "unavailable" with a reason instead of coordinates that would
# click the wrong place.
#
# AT-SPI's window-local origin is the client's surface origin. For most
# windows that is KWin's client geometry; a client-side decorated window
# (Chromium) draws its shadow inside the surface, so its top-level matches
# KWin's buffer geometry instead.

_PROC = Path("/proc")
# Flatpak runs each app instance in its own systemd scope.
_FLATPAK_SCOPE = re.compile(r"app-flatpak-.+-\d+\.scope")


def _kwin_windows(timeout: float | None = None) -> tuple[list[KWinWindow], str]:
    """Snapshot every KWin window. Returns (windows, error)."""
    try:
        from kwin_mcp import geometry

        return (
            geometry.collect_windows() if timeout is None else geometry.collect_windows(timeout)
        ), ""
    except Exception as exc:
        return [], f"{type(exc).__name__}: {exc}"


def _window_key(window: KWinWindow) -> tuple[object, ...]:
    """Identity + geometry of a KWin window for before/after comparison."""
    return (
        window["id"],
        window["pid"],
        window["caption"],
        *window["client"],
        *window["buffer"],
    )


def _apply_stability(
    mappings_by_app: dict[frozenset[int], list[_WindowMapping]],
    kwin_before: list[KWinWindow],
    kwin_error: str,
) -> None:
    """Unmap every top-level of an app whose KWin window set changed mid-walk.

    The AT-SPI traversal takes ~200ms; a window opening, closing or moving
    during it would otherwise translate elements against stale geometry.
    ``mappings_by_app`` is keyed by the app's window pids; a Flatpak instance
    can gain a window owner mid-walk, so they are resolved again against the
    second snapshot.
    """
    if kwin_error:
        return
    kwin_after, after_error = _kwin_windows()
    if after_error:
        # Cannot prove the snapshot was stable; fail closed for everything.
        for mappings in mappings_by_app.values():
            for mapping in mappings:
                if mapping.offset is not None:
                    mapping.window, mapping.offset, mapping.reason = (
                        None,
                        None,
                        "windows-changed",
                    )
        return
    for pids, mappings in mappings_by_app.items():
        owners = pids.union(*(_window_pids(pid, kwin_after) for pid in pids))
        before = {_window_key(window) for window in kwin_before if window["pid"] in owners}
        after = {_window_key(window) for window in kwin_after if window["pid"] in owners}
        for mapping in mappings:
            valid = mapping.verify_active is None or mapping.verify_active(kwin_after)
            # Only a post-transfer field check may identify a newly opened
            # completion. No other addition, removal or geometry change passes.
            expected = before
            if mapping.completion is not None:
                expected = before | {_window_key(mapping.completion)}
            if not valid or expected != after:
                mapping.window, mapping.offset, mapping.reason = None, None, "windows-changed"


def _cgroup(pid: int) -> str | None:
    """The cgroup v2 path of ``pid``, or None when unreadable."""
    try:
        lines = (_PROC / str(pid) / "cgroup").read_text(encoding="utf-8").splitlines()
    except OSError:
        return None
    for line in lines:
        if line.startswith("0::"):
            return line[3:]
    return None


def _window_pids(pid: int, kwin: list[KWinWindow]) -> frozenset[int]:
    """KWin window pids that belong to the AT-SPI application ``pid``.

    Normally the same pid. A Flatpak app reaches the accessibility bus through
    its sandbox's ``xdg-dbus-proxy``, so AT-SPI reports the proxy's pid while
    KWin reports the app's. Both run in the instance's own
    ``app-flatpak-<app-id>-<n>.scope`` cgroup, which identifies the windows of
    that instance and no other.
    """
    if any(window["pid"] == pid for window in kwin):
        return frozenset({pid})
    try:
        comm = (_PROC / str(pid) / "comm").read_text(encoding="utf-8").strip()
    except OSError:
        return frozenset({pid})
    scope = _cgroup(pid)
    if comm != "xdg-dbus-proxy" or scope is None:
        return frozenset({pid})
    if _FLATPAK_SCOPE.fullmatch(scope.rsplit("/", 1)[-1]) is None:
        return frozenset({pid})
    owners = {window["pid"] for window in kwin if _cgroup(window["pid"]) == scope}
    return frozenset({pid} | owners)


class _ExtentsRect(Protocol):
    """The rectangle members the matcher reads off an AT-SPI extents struct."""

    x: int
    y: int
    width: int
    height: int


class _ComponentShape(Protocol):
    """The AT-SPI Component interface surface the matcher calls."""

    def get_extents(self, coord_type: object, /) -> _ExtentsRect: ...


class _AccessibleTopLevel(Protocol):
    """The AT-SPI top-level surface the matcher calls.

    ``gi.repository.Atspi`` cannot be resolved statically, so the matcher is
    typed against the methods it actually uses; a real ``Atspi.Accessible``
    satisfies this protocol structurally, and so can test doubles.
    """

    def get_name(self) -> str | None: ...

    def get_component_iface(self) -> _ComponentShape | None: ...


class _AccessibleApp(Protocol):
    """The AT-SPI application-root surface the matcher calls."""

    def get_process_id(self) -> int: ...

    def get_child_count(self) -> int: ...

    def get_child_at_index(self, index: int) -> _AccessibleTopLevel | None: ...


_ACTIVATION = ActivationTracker()


def _fresh_states(node: Any) -> list[str]:
    clear = getattr(node, "clear_cache", None)
    if clear is not None:
        clear()
    states = _state_nicks(node)
    if "defunct" in states:
        raise ActivationRefusedError("focus_unreadable")
    return states


def _collection_focus(frame: Any) -> list[Any] | None:
    """Request at most two matches. Unsupported Collection falls back to the walk."""
    try:
        collection = frame.get_collection_iface()
        if collection is None:
            return None
        match = Atspi.CollectionMatchType
        rule = Atspi.MatchRule.new(
            Atspi.StateSet.new([Atspi.StateType.FOCUSED]),
            match.ALL,
            None,
            match.INVALID,
            None,
            match.INVALID,
            None,
            match.INVALID,
            False,
        )
        return Atspi.Collection.get_matches(
            collection, rule, Atspi.CollectionSortOrder.CANONICAL, 2, True
        )
    except Exception:
        return None


def _chromium(app: _AccessibleApp) -> bool:
    toolkit = getattr(app, "get_toolkit_name", lambda: "")() or ""
    return toolkit.casefold() in {"chrome", "chromium"}


def _normalized_role(role: str) -> str:
    role = role.casefold().replace("-", " ").replace("_", " ").strip()
    if not role or role in {"unknown", "invalid"}:
        raise ActivationRefusedError("focus_unreadable")
    return role


def _check_paste_role(role: str) -> str:
    role = _normalized_role(role)
    if {"dialog", "alert", "popup", "menu", "list", "listbox"}.intersection(
        role.split()
    ) or role == "pop up":
        raise ActivationRefusedError("activation_conflict")
    return role


def _focus_kind(role: str, states: list[str], chromium: bool = False) -> str:
    """Only Chromium's non-editable web documents have proven local focus."""
    role = _check_paste_role(role)
    if "editable" in states or role in TEXT_INPUT_ROLES:
        return "input"
    if chromium and role == "document web":
        return "local"
    # Even a single non-input focus excludes a frame during preparation.
    return "other"


def _focus_hints(frame: Any, limits: _WalkLimits, chromium: bool) -> list[tuple[Any, int, str]]:
    """Verified positives can veto a paste early, never prove uniqueness."""
    matches = _collection_focus(frame) or []
    if time.monotonic() >= limits.deadline or len(matches) > 2:
        raise ActivationRefusedError("focus_unreadable")
    if len(matches) == 2 and matches[0] == matches[1]:
        raise ActivationRefusedError("multiple_focused")
    hints = []
    for match in matches:
        if match == frame or not limits.admit():
            raise ActivationRefusedError("focus_unreadable")
        states = _fresh_states(match)
        if "focused" not in states:
            raise ActivationRefusedError("focus_unreadable")
        kind = _focus_kind(match.get_role_name(), states, chromium)
        if kind != "local" and any(other != "local" for _, _, other in hints):
            raise ActivationRefusedError("multiple_focused")
        node, depth = match, 1
        while node != frame:
            if depth >= 256 or not limits.admit():
                raise ActivationRefusedError("focus_unreadable")
            node = node.get_parent()
            if node is None:
                raise ActivationRefusedError("focus_unreadable")
            depth += 1
        hints.append((match, depth, kind))
    return hints


def _check_native_ancestors(
    ancestors: Sequence[Any], field_node: Any, states: list[str], qt: bool, deadline: float
) -> None:
    """Check from just below the target down to the web content boundary."""
    if not valid_deadline(deadline):
        raise ActivationRefusedError("focus_unreadable")
    inline = qt and "editable" in states and field_node.get_role_name() in {"text", "entry"}
    for ancestor in ancestors:
        if time.monotonic() >= deadline:
            raise ActivationRefusedError("focus_unreadable")
        role = _normalized_role(ancestor.get_role_name())
        if role == "document web":
            break
        if inline and role in {"list", "list item"}:
            continue
        _check_paste_role(role)


def _focused_descendants(
    frame: Any, limits: _WalkLimits, chromium: bool, qt: bool = False
) -> list[tuple[Any, int]]:
    """Count competing focus even when it cannot itself receive paste."""
    if not limits.admit() or "focused" in _fresh_states(frame):
        raise ActivationRefusedError("focus_unreadable")

    # Chrome can return no matches even for a focused entry. A partial
    # response must not hide another input or a focused dialog either.
    hints = _focus_hints(frame, limits, chromium)
    path: list[Any] = []
    pending = [(frame, 1)]
    found = []
    while pending:
        node, depth = pending.pop()
        del path[depth - 1 :]
        path.append(node)
        if depth > 1:
            if not limits.admit():
                raise ActivationRefusedError("focus_unreadable")
            states = _fresh_states(node)
            # Removal eligibility must not depend on the bounded peer sample.
            if "editable" in states and frame not in limits.editable_tops:
                limits.editable_tops.append(frame)
            # Retain a constant-size veto for conflicting editable peers even
            # when Collection is empty. Never enumerate descendants under Ctrl.
            if (
                limits.arm_paste
                and "editable" in states
                and "focused" not in states
                and len(limits.idle_editors) < _MAX_PASTE_PEERS
            ):
                limits.idle_editors.append(node)
            if "focused" in states:
                if limits.post_paste_field is not None and len(limits.post_focus) < _MAX_POST_FOCUS:
                    # Keep the root and first eight levels even for very deep trees.
                    chain = path[:] if depth <= 256 else path[:9] + path[-247:]
                    limits.post_focus.append((frame, node, states, chain))
                kind = _focus_kind(node.get_role_name(), states, chromium)
                hint = (node, depth, kind)
                if hint in hints:
                    hints.remove(hint)
                if kind == "input":
                    # A popup can leave focus solely on its child. Check the
                    # enumerated path here and the live parent chain at commit.
                    _check_native_ancestors(path[1:-1], node, states, qt, limits.deadline)
                if kind != "local":
                    found.append((node, depth))
                    if len(found) > 1:
                        raise ActivationRefusedError("multiple_focused")
        count = node.get_child_count()
        if count < 0 or count + len(pending) + limits.visited > limits.max_nodes:
            raise ActivationRefusedError("focus_unreadable")
        for index in range(count):
            if time.monotonic() >= limits.deadline:
                raise ActivationRefusedError("focus_unreadable")
            child = node.get_child_at_index(index)
            if child is None:
                raise ActivationRefusedError("focus_unreadable")
            pending.append((child, depth + 1))
    if hints or time.monotonic() >= limits.deadline:
        raise ActivationRefusedError("focus_unreadable")
    return found


def _candidates(
    frames: list[Any], pids: frozenset[int], window: KWinWindow, limits: _WalkLimits | None = None
) -> list[Any]:
    matches = []
    for frame in frames:
        if limits is not None and not limits.admit():
            raise ActivationRefusedError("walk_truncated")
        if (
            frame is not None
            and (rect := _window_rect(frame)) is not None
            and _match_toplevel(pids, frame.get_name() or "", rect, [window])[0] is not None
        ):
            matches.append(frame)
    return matches


def _drain_activation_events() -> None:
    # Let finite bursts drain, but never authorize a frame across a busy barrier.
    context = GLib.MainContext.default()
    end = time.monotonic() + 0.05
    for _ in range(2048):
        if not context.pending():
            return
        if time.monotonic() >= end:
            break
        context.iteration(False)
    if context.pending():
        raise ActivationRefusedError("activation_conflict")


def _uses_active_state(app: _AccessibleApp) -> bool:
    toolkit = getattr(app, "get_toolkit_name", lambda: "")() or ""
    return toolkit.casefold() in {"qt", "gtk", "gtk+"}


def _prepare_activation(
    target: str, deadline: float | None = None, expected: list[str | None] | None = None
) -> bool:
    """Budget discovery and the fallback walk together, inside the IPC deadline."""
    try:
        limits = _WalkLimits(time_budget_s=1.0)
        limits.start()
        if deadline is not None:
            if not valid_deadline(deadline):
                return False
            limits.deadline = min(limits.deadline, deadline)
        remaining = limits.deadline - time.monotonic()
        if remaining <= 0:
            return False
        windows, error = _kwin_windows(remaining)
        window = next(w for w in windows if w["id"] == target)
        if (
            not error
            and window["active"]
            and target in (_ACTIVATION.target, _ACTIVATION.switch_required_for)
        ):
            # A no-op cannot mint a fresh timestamp, or erase an existing one.
            return False
        _ACTIVATION.reset()
        if error or window["active"] or window["pid"] <= 0:
            return False
        if expected is not None:
            active = [w["id"] for w in windows if w["active"]]
            if active != ([] if expected[1] is None else [expected[1]]):
                return False
        if not any(w["pid"] == window["pid"] and w["id"] != target for w in windows):
            return False
        if not limits.admit():
            return False
        desktop = Atspi.get_desktop(0)
        apps = []
        for index in range(desktop.get_child_count()):
            if not limits.admit():
                return False
            app = desktop.get_child_at_index(index)
            if _owns_window(app, windows, frozenset({window["pid"]})):
                apps.append(app)
        if len(apps) != 1:
            return False
        app = apps[0]
        pids = _window_pids(app.get_process_id(), windows)
        frames = _toplevels(app, limits)
        if None in frames:
            return False
        matching = _candidates(frames, pids, window, limits)
        if len(matching) < 2 or not _ACTIVATION.subscribe(Atspi):
            return False
        from_peer = any(w["active"] and _candidates(matching, pids, w, limits) for w in windows)
        # A delayed switch between twins can look exactly like the reverse
        # transition. Keep only a diagnostic for this target, never an epoch.
        event_only = not _uses_active_state(app)
        if event_only and from_peer:
            _ACTIVATION.switch_required_for = target
            return False
        chromium = _chromium(app)
        candidates = [
            frame
            for frame in matching
            if "active" not in _fresh_states(frame)
            and not _focused_descendants(frame, limits, chromium)
        ]
        if event_only and len(candidates) != len(matching):
            _ACTIVATION.switch_required_for = target
            return False
        if candidates:
            _drain_activation_events()
            if time.monotonic() >= limits.deadline:
                return False
            _ACTIVATION.arm(
                target, window["pid"], app, candidates, matching=matching, from_peer=from_peer
            )
            return True
    except Exception:
        _ACTIVATION.reset()
    return False


def _identical_paste_mapping(
    app: _AccessibleApp,
    pids: frozenset[int],
    children: list[Any],
    window: KWinWindow,
    candidates: list[Any],
) -> tuple[int, _WindowMapping]:
    target = window["id"]

    def current_evidence() -> Evidence:
        # Only native toolkits known to publish active frame state can use
        # this signal. A stale active bit must never bypass the browser barrier.
        if _uses_active_state(app):
            active = [top for top in children if "active" in _fresh_states(top)]
            if len(active) == 1:
                return Evidence(0, 0, active[0], tuple(candidates))
            if active:
                raise ActivationRefusedError("activation_conflict")
        _drain_activation_events()
        return _ACTIVATION.evidence(target, window["pid"], app, candidates)

    evidence = current_evidence()
    frame = evidence.frame
    if frame not in candidates or len(candidates) < 2:
        raise ActivationRefusedError("activation_mismatch")
    name, rect = frame.get_name(), _window_rect(frame)
    if rect is None or not name or not name.strip() or not window["caption"].strip():
        raise ActivationRefusedError("activation_mismatch")
    _, _, anchor = _match_toplevel(pids, name, rect, [window])

    def check_frames(current: list[Any]) -> None:
        if _candidates(current, pids, window) != candidates:
            raise ActivationRefusedError("frame_changed")
        for top in current:
            states = _fresh_states(top)
            if top != frame and "active" in states:
                raise ActivationRefusedError("activation_conflict")
            if top == frame and ("showing" not in states or top.get_parent() != app):
                raise ActivationRefusedError("frame_changed")
        if frame.get_name() != name or _window_rect(frame) != rect:
            raise ActivationRefusedError("frame_changed")

    check_frames(children)

    def verify(current: list[Any]) -> bool:
        try:
            check_frames(current)
            return current_evidence() == evidence
        except Exception:
            return False

    binding = _WindowMapping(
        window,
        "",
        rect,
        anchor=anchor,
        verify_frame=verify,
        evidence=evidence,
    )
    return children.index(frame), binding


def _active_paste_mapping(
    app: _AccessibleApp,
    pids: frozenset[int],
    children: list[_AccessibleTopLevel | None],
    kwin: list[KWinWindow],
    target: str,
) -> tuple[int, _WindowMapping] | None:
    """Disambiguate only a paste into the independently active frame on both buses.

    Two browser frames can have identical captions and geometry across desktops.
    Never pick by order, workspace alone or a focused descendant alone. Recheck
    both active identities with the second snapshot before exposing a binding.
    """

    def active_index(frames: list[_AccessibleTopLevel | None]) -> int | None:
        active = []
        for index, frame in enumerate(frames):
            if frame is None:
                return None
            states = _state_nicks(frame)
            if "active" in states:
                if "defunct" in states or "showing" not in states:
                    return None
                active.append(index)
        return active[0] if len(active) == 1 else None

    active = [w for w in kwin if w["active"]]
    if len(active) != 1 or active[0]["id"] != target:
        return None
    candidates = _candidates(children, pids, active[0])
    # Recheck uniqueness and focus ancestry on both identical-frame paths.
    if len(candidates) > 1 or any(
        (rect := _window_rect(f)) is not None
        and _match_toplevel(pids, f.get_name() or "", rect, kwin)[1] == "ambiguous"
        for f in candidates
    ):
        try:
            return _identical_paste_mapping(app, pids, children, active[0], candidates)
        except ActivationRefusedError:
            raise
        except Exception:
            raise ActivationRefusedError("focus_unreadable") from None
    index = active_index(children)
    if index is None:
        return None
    frame = children[index]
    assert frame is not None
    rect = _window_rect(frame)
    name = frame.get_name()
    if rect is None or not name or not name.strip() or not active[0]["caption"].strip():
        return None
    window, _, anchor = _match_toplevel(pids, name, rect, active)
    if window is None or anchor is None:
        return None

    def verify(current: list[Any]) -> bool:
        try:
            selected = active_index(current)
            return (
                selected is not None
                and current[selected] == frame
                and frame.get_name() == name
                and _window_rect(frame) == rect
            )
        except Exception:
            # A disappearing frame invalidates this binding, not the worker generation.
            return False

    return index, _WindowMapping(window, "", rect, anchor=anchor, verify_frame=verify)


def _popup_owner(top: Any) -> Any | None:
    """Accept only an explicit, single accessible owner."""
    owner = None
    for relation in getattr(top, "get_relation_set", lambda: [])():
        if relation.get_relation_type().value_nick not in {"popup-for", "subwindow-of"}:
            continue
        if relation.get_n_targets() != 1 or owner is not None:
            raise ActivationRefusedError("activation_conflict")
        owner = relation.get_target(0)
        if owner is None:
            raise ActivationRefusedError("focus_unreadable")
    return owner


def _browser_field(field_node: Any) -> bool:
    baseline = _REFS.paste_baseline
    return bool(
        baseline
        and baseline.browser_ui
        and baseline.node == field_node
        and all(
            _normalized_role(node.get_role_name()) != "document web" for node in baseline.ancestors
        )
    )


def _completion_list(top: Any, field_node: Any, limits: _WalkLimits) -> bool:
    """Follow the unique controlled list back to the top, checking both directions."""
    if "supports-autocompletion" not in _fresh_states(field_node) or not _browser_field(field_node):
        return False
    links = [
        rel
        for rel in getattr(field_node, "get_relation_set", lambda: [])()
        if rel.get_relation_type().value_nick == "controller-for"
    ]
    if len(links) != 1 or links[0].get_n_targets() != 1:
        return False
    node = links[0].get_target(0)
    if node is None or _normalized_role(node.get_role_name()) not in {
        "list",
        "list box",
        "listbox",
    }:
        return False
    for depth in range(8):
        if not limits.admit():
            raise ActivationRefusedError("focus_unreadable")
        if _popup_owner(node) not in (None, field_node):
            return False
        if depth and _normalized_role(node.get_role_name()) not in {
            "frame",
            "window",
            "popup",
            "panel",
            "filler",
        }:
            return False
        if node == top:
            return True
        parent = node.get_parent()
        if parent is None or not _enumerates(parent, node):
            return False
        node = parent
    return False


def _announcement_document(top: Any, role: str, states: list[str]) -> Any | None:
    """Require explicit web semantics and a logical parent, never size or app alone."""
    unsafe = {"active", "focused", "focusable", "editable", "modal", "selectable", "has-popup"}
    if unsafe.intersection(states):
        return None
    attrs = getattr(top, "get_attributes", dict)()
    if not (
        (role == "alert" and attrs.get("xml-roles") == "alert")
        or (
            role in {"alert", "section", "status bar"}
            and attrs.get("live") in {"polite", "assertive"}
        )
    ):
        return None
    links = getattr(top, "get_relation_set", list)()
    if len(links) != 1:
        return None
    link = links[0]
    if link.get_relation_type().value_nick != "node-child-of" or link.get_n_targets() != 1:
        return None
    document = link.get_target(0)
    if document is None or _normalized_role(document.get_role_name()) != "document web":
        return None
    # Only a leaf or one static text child. No general subtree walk under Ctrl.
    count = top.get_child_count()
    if count == 1:
        child = top.get_child_at_index(0)
        if (
            child is None
            or child.get_parent() != top
            or child.get_role_name() != "static"
            or child.get_child_count() != 0
            or unsafe.intersection(_fresh_states(child))
        ):
            return None
    elif count != 0:
        return None
    return document


def _valid_top_change(
    before: list[Any],
    after: list[Any],
    removable: list[Any],
    extra: Any,
    field_node: Any,
    prior: list[Any],
    current: list[tuple[Any, Any]],
) -> bool:
    """Survivors retain identity, multiplicity and order. Permit one proven change."""
    if before == after:
        return True
    baseline = _REFS.paste_baseline
    if (
        baseline
        and baseline.node == field_node
        and extra is None
        and abs(len(before) - len(after)) == 1
    ):
        if any(before.count(t) == 1 and [x for x in before if x != t] == after for t in prior):
            return True
        if any(
            doc in baseline.ancestors
            and after.count(t) == 1
            and [x for x in after if x != t] == before
            for t, doc in current
        ):
            return True
    survivors = [top for top in before if top not in removable or top in after]
    if len(survivors) != len(before) and not _browser_field(field_node):
        return False
    if extra is not None and extra not in before and after.count(extra) == 1:
        return survivors == [top for top in after if top != extra]
    return survivors == after


def _check_paste_toplevels(
    children: list[Any],
    frame: Any,
    windows: list[KWinWindow],
    pids: frozenset[int],
    target: str,
    limits: _WalkLimits,
    *,
    held: bool = False,
) -> tuple[KWinWindow | None, Any | None]:
    """Check native overlays and identify any post-transfer completion."""
    limits.removable.clear()
    limits.announcements.clear()
    deadline = limits.deadline
    live = [w for w in windows if w["pid"] in pids and not w["deleted"]]

    def transient(w: KWinWindow) -> bool:
        return bool(w["popup"] or w["dialog"] or w["modal"] or w["transient"] or w["transientFor"])

    background = {
        w["id"]
        for w in live
        if w["id"] != target and w["normal"] and _eligible(w) and not transient(w)
    }
    # Only the post-transfer checks can recognize a new completion popup.
    field_node = limits.post_paste_field
    if field_node is not None:
        baseline = _REFS.paste_baseline
        if baseline is None or baseline.node != field_node:
            raise ActivationRefusedError("focus_changed")
        known = baseline.popups
        for w in windows:
            if (
                w["pid"] not in pids
                and w["popup"]
                and not w["deleted"]
                and (w["transientFor"] == target or (w["pid"], w["id"]) not in known)
            ):
                raise ActivationRefusedError(
                    "popup_foreign_tooltip" if w.get("tooltip") else "popup_foreign"
                )
    dropdown = None
    for w in live:
        if w["id"] == target:
            if w["popup"]:
                raise ActivationRefusedError("activation_conflict")
            continue
        if transient(w) and w["transientFor"] not in background:
            if (
                field_node is None
                or dropdown is not None
                or not w["popup"]
                or w["active"]
                or w["dialog"]
                or w["modal"]
                or w["transientFor"] != target
            ):
                raise ActivationRefusedError("activation_conflict")
            dropdown = w

    completion_top = None
    frames = []
    overlays = []
    for top in children:
        if time.monotonic() >= deadline:
            raise ActivationRefusedError("focus_unreadable")
        states = _fresh_states(top)
        role = _normalized_role(top.get_role_name())
        owner = _popup_owner(top)
        if top != frame and "active" in states:
            raise ActivationRefusedError("activation_conflict")
        rect = _window_rect(top)
        window, reason, _ = (
            _match_toplevel(pids, top.get_name() or "", rect, live)
            if rect is not None
            else (None, "", None)
        )
        wrapped = (
            field_node is not None
            and top != frame
            and role in {"frame", "window", "popup", "list", "list box", "listbox"}
            and window is dropdown
            and _chromium(frame.get_parent())
            and _completion_list(top, field_node, limits)
        )
        if (
            field_node is not None
            and top != frame
            and (wrapped or owner == field_node or (window is not None and window is dropdown))
        ):
            if (
                completion_top is not None
                or top.get_parent() != frame.get_parent()
                or (
                    not wrapped
                    and (
                        owner != field_node
                        or role not in {"list", "list box", "listbox", "window", "popup"}
                    )
                )
                or reason == "ambiguous"
                or window is not dropdown
            ):
                raise ActivationRefusedError("popup_unlinked")
            if "focused" in states or _focused_descendants(top, limits, chromium=False):
                raise ActivationRefusedError("popup_focused")
            completion_top = top
            continue
        if (
            role in {"frame", "window"}
            and owner is None
            and (window is not None or reason == "ambiguous")
        ):
            if top != frame:
                frames.append(top)
            continue
        if top == frame and role in {"dialog", "file chooser", "alert"}:
            continue
        if top != frame and owner is None and window is None and reason != "ambiguous":
            if "focused" in states:
                raise ActivationRefusedError("activation_conflict")
            unclaimed = rect is None or _match_toplevel(pids, "", rect, live)[1] == "no-kwin-window"
            # The descendant walk records editors below the top-level only.
            if "editable" in states and top not in limits.editable_tops:
                limits.editable_tops.append(top)
            # A retained, windowless frame can have local document focus
            # when the bound field is an omnibox entry with no KWin dropdown.
            # The full walk must also rule out editors.
            # A full post_focus sample cannot tell us whether this walk
            # ignored local focus. Fall back to the strict walk in that case.
            before = len(limits.post_focus)
            omnibox = (
                not held
                and field_node is not None
                and dropdown is None
                and role == "frame"
                and rect is not None
                and unclaimed
                and before < _MAX_POST_FOCUS
                and top in baseline.tops
                and (app := frame.get_parent()) is not None
                and top.get_parent() == app
                and _chromium(app)
                and _browser_field(field_node)
                and field_node.get_role_name() == "entry"
                and {"editable", "focused", "supports-autocompletion"}.issubset(
                    _fresh_states(field_node)
                )
            )
            if not held and (
                _focused_descendants(top, limits, chromium=omnibox)
                or (omnibox and len(limits.post_focus) > before and top in limits.editable_tops)
            ):
                raise ActivationRefusedError("activation_conflict")
            # The held check inherits every editable veto from the full scans.
            if top not in limits.editable_tops and unclaimed:
                limits.removable.append(top)
                if (
                    (held or limits.arm_paste or field_node is not None)
                    and role in {"alert", "section", "status bar"}
                    and rect is not None
                    and min(rect[2:]) > 0
                    and top.get_parent() == frame.get_parent()
                    and _chromium(frame.get_parent())
                    and (doc := _announcement_document(top, role, states)) is not None
                ):
                    limits.announcements.append((top, doc))
            continue
        if top == frame:
            raise ActivationRefusedError("activation_conflict")
        overlays.append((owner, window))

    # Some completion surfaces have no accessible peer. Require the
    # field's autocomplete state as well as the KWin parent and readback.
    if (
        dropdown is not None
        and completion_top is None
        and "supports-autocompletion" not in _fresh_states(field_node)
    ):
        raise ActivationRefusedError("activation_conflict")

    for owner, window in overlays:
        if owner is not None:
            if owner not in frames:
                raise ActivationRefusedError("activation_conflict")
        elif window is None or window["transientFor"] not in background:
            raise ActivationRefusedError("activation_conflict")
    if field_node is not None:
        # A change between V and the first snapshot is invisible to the
        # ordinary before/after stability check within each individual scan.
        baseline = _REFS.paste_baseline
        assert baseline is not None
        # A retained surface can gain an editor after V and disappear
        # before release. Later checks may only narrow the held allowance.
        if any(top in limits.editable_tops for top in baseline.removable):
            baseline = replace(
                baseline,
                removable=[top for top in baseline.removable if top not in limits.editable_tops],
            )
            _REFS.paste_baseline = baseline
        # Once an announcement gains controls it may no longer disappear.
        if baseline.announcements:
            baseline = replace(
                baseline,
                announcements=[
                    t
                    for t in baseline.announcements
                    if t not in children
                    or any(
                        t == node and doc in baseline.ancestors
                        for node, doc in limits.announcements
                    )
                ],
            )
            _REFS.paste_baseline = baseline
        expected = baseline.windows
        if dropdown is not None:
            expected = expected | {(dropdown["pid"], dropdown["id"])}
        if {(w["pid"], w["id"]) for w in live} != expected:
            raise ActivationRefusedError("frame_changed")
        if not _valid_top_change(
            baseline.tops,
            children,
            baseline.removable,
            completion_top,
            field_node,
            baseline.announcements,
            limits.announcements,
        ):
            raise ActivationRefusedError("popup_unlinked")
    if dropdown is not None or completion_top is not None:
        limits.post_detail = "target_popup_tolerated"
    return dropdown, completion_top


def _field_proxy(field_node: Any, proxy: Any) -> int:
    """Depth adjustment for an omnibox view, never a sibling or another editor."""
    states = _fresh_states(field_node)
    focus = _fresh_states(proxy)
    if (
        "supports-autocompletion" not in states
        or "editable" not in states
        or "focused" in states
        or "focused" not in focus
        or "editable" in focus
        or field_node.get_role_name() != "entry"
        or not _browser_field(field_node)
    ):
        return 0
    role = _normalized_role(proxy.get_role_name())
    if (
        role in {"static", "label"}
        and proxy.get_parent() == field_node
        and field_node.get_child_count() == 1
        and field_node.get_child_at_index(0) == proxy
    ):
        return -1
    if (
        role == "combo box"
        and field_node.get_parent() == proxy
        and proxy.get_child_count() == 1
        and proxy.get_child_at_index(0) == field_node
    ):
        return 1
    return 0


def _bind_paste_focus(
    app: _AccessibleApp,
    mapping: _WindowMapping,
    frame: Any,
    limits: _WalkLimits,
    children: list[Any],
    kwin: list[KWinWindow],
    pids: frozenset[int],
) -> None:
    """Only select a field after independent window mapping, also on ref rechecks."""
    assert mapping.window is not None
    window = mapping.window
    target = window["id"]
    _check_paste_toplevels(children, frame, kwin, pids, target, limits)
    idle_tops = list(limits.removable)
    announcements = list(limits.announcements)
    qt = (getattr(app, "get_toolkit_name", lambda: "")() or "").casefold() == "qt"
    chromium = _chromium(app)
    candidates = mapping.evidence.candidates if mapping.evidence else (frame,)
    focused = [
        (top, node, depth)
        for top in candidates
        for node, depth in _focused_descendants(top, limits, chromium, qt)
    ]
    if not focused:
        raise ActivationRefusedError("focus_not_reported")
    if len(focused) != 1:
        raise ActivationRefusedError("multiple_focused")
    owner, field_node, depth = focused[0]
    if owner != frame:
        raise ActivationRefusedError("activation_conflict")

    adjustment = 0
    if chromium and limits.post_paste_field is not None and field_node != limits.post_paste_field:
        adjustment = _field_proxy(limits.post_paste_field, field_node)
        if not adjustment:
            raise ActivationRefusedError("focus_changed")
        limits.field_focus_proxy = field_node
        field_node = limits.post_paste_field
        depth += adjustment
        limits.post_detail = "field_ancestry"

    verify_frame = mapping.verify_frame
    if limits.arm_paste:
        counts = [top.get_child_count() for top in children]
        original_role = field_node.get_role_name()
        editable = "editable" in _fresh_states(field_node)

    def verify(
        after: list[KWinWindow], budget: _WalkLimits = limits, *, held: bool = False
    ) -> bool:
        try:
            if budget.post_paste_field is not None:
                budget.post_view = children, after, pids
            if [w["id"] for w in after if w["active"]] != [target]:
                return False
            node = field_node
            ancestors = []
            for _ in range(depth - 1):
                if time.monotonic() >= budget.deadline:
                    return False
                node = node.get_parent()
                ancestors.append(node)
            if node != frame:
                return False
            current = _toplevels(app, budget)
            if budget.post_paste_field is not None:
                budget.post_view = current, after, pids
            if frame.get_parent() != app:
                return False
            if held:
                if current != children or [top.get_child_count() for top in children] != counts:
                    return False
                if any("focused" in _fresh_states(peer) for peer in limits.idle_editors):
                    return False
            mapping.completion, extra = _check_paste_toplevels(
                current, frame, after, pids, target, budget, held=held
            )
            if not _valid_top_change(
                children,
                current,
                idle_tops if budget.post_paste_field is not None else [],
                extra,
                field_node,
                [
                    t
                    for t, doc in announcements
                    if doc in ancestors and budget.post_paste_field is not None
                ],
                budget.announcements if budget.post_paste_field is not None else [],
            ):
                return False
            # Ordinary mappings have no separate frame verifier. Even a
            # stable list of proxies can change which one matches the target.
            if verify_frame is None and _candidates(current, pids, window, budget) != [frame]:
                return False
            if verify_frame is not None and not verify_frame(current):
                return False
            ancestors.reverse()
            if held:
                _REFS.paste_baseline = _PasteBaseline(
                    field_node,
                    ancestors,
                    children,
                    [top for top in idle_tops if top in budget.removable],
                    chromium
                    and all(
                        _normalized_role(a.get_role_name()) != "document web" for a in ancestors
                    ),
                    [
                        t
                        for t, doc in announcements
                        if doc in ancestors and (t, doc) in budget.announcements
                    ],
                    post_snapshot.window_baseline(after, target, pids),
                    {(w["pid"], w["id"]) for w in after if w["pid"] in pids and not w["deleted"]},
                    {(w["pid"], w["id"]) for w in after if w["popup"] and not w["deleted"]},
                )
            elif budget.post_paste_field is not None:
                prior = _REFS.paste_baseline
                if prior is None or ancestors != prior.ancestors:
                    return False
            states = _fresh_states(field_node) if qt else []
            _check_native_ancestors(ancestors[1:], field_node, states, qt, budget.deadline)
            role = field_node.get_role_name()
            final = _fresh_states(field_node)
            return (
                (
                    _field_proxy(field_node, limits.field_focus_proxy) == adjustment
                    if adjustment
                    else "focused" in final
                )
                and (not held or role == original_role)
                and (not held or not editable or "editable" in final)
                and ("editable" not in states or "editable" in final)
                and _focus_kind(role, final, chromium) == "input"
                and time.monotonic() < budget.deadline
            )
        except ActivationRefusedError as exc:
            if str(exc) == "popup_foreign_tooltip":
                raise
            return False
        except Exception:
            return False

    if limits.arm_paste:
        baseline = {_window_key(w) for w in kwin if w["pid"] in pids}

        def guard(deadline: float, workspace: str) -> bool:
            from kwin_mcp.geometry import paste_snapshot

            if not valid_deadline(deadline) or not workspace or time.monotonic() >= deadline:
                return False
            try:
                current, active, after = paste_snapshot(deadline)
            except TimeoutError:
                raise ActivationRefusedError("deadline_expired") from None
            except Exception:
                raise ActivationRefusedError("window_query_failed") from None
            if time.monotonic() >= deadline:
                raise ActivationRefusedError("deadline_expired")
            if (current, active) != (workspace, target):
                raise ActivationRefusedError("window_not_focused")
            if _window_pids(app.get_process_id(), after) != pids:
                return False
            if {_window_key(w) for w in after if w["pid"] in pids} != baseline:
                return False
            held_limits = _WalkLimits(deadline=deadline, editable_tops=limits.editable_tops)
            valid = verify(after, held_limits, held=True)
            if not valid:
                _REFS.paste_baseline = None
            return valid

        limits.paste_guard = guard

    mapping.focused = field_node, depth
    mapping.verify_active = verify


def _resolve_app(
    app: _AccessibleApp,
    kwin: list[KWinWindow],
    kwin_error: str,
    *,
    paste_window: str | None = None,
    limits: _WalkLimits | None = None,
) -> tuple[frozenset[int], list[_WindowMapping], list[_AccessibleTopLevel | None]]:
    """Match every AT-SPI top-level of one application to a KWin window.

    Returns (KWin window pids of the app, mappings aligned with children,
    children). A child that vanished mid-walk, a top-level with several
    candidate windows, two top-levels claiming the same KWin window, or a
    top-level only the caption check tells apart from a same-size sibling
    unmaps the whole application — a partial mapping could silently click
    the wrong window. A top-level that no KWin window matches is unmapped
    alone: it cannot take a window from a sibling, and Chromium keeps
    hidden omnibox popups as AT-SPI top-levels that report themselves
    showing. Only a private paste focus check may disambiguate a frame
    using corroborated activation on both buses (see _active_paste_mapping).
    """
    try:
        pid: int | None = int(app.get_process_id())
    except Exception:
        pid = None

    children = _toplevels(app)

    def _unmapped(reason: str) -> list[_WindowMapping]:
        return [_WindowMapping(None, reason) for _ in children]

    if pid is None or pid <= 0:
        return frozenset(), _unmapped("pid-unavailable"), children
    if kwin_error:
        return frozenset({pid}), _unmapped("kwin-query-failed"), children
    if any(child is None for child in children):
        return frozenset({pid}), _unmapped("window-set-mismatch"), children

    pids = _window_pids(pid, kwin)
    if limits is not None and limits.post_paste_field is not None:
        limits.post_view = children, kwin, pids
    mappings: list[_WindowMapping] = []
    poisoned = False
    for child in children:
        assert child is not None
        name = child.get_name() or ""
        rect = _window_rect(child)
        if rect is None:
            # No extents at all: nothing to translate, and nothing to match.
            mappings.append(_WindowMapping(None, "no-extents"))
            continue
        window, reason, anchor = _match_toplevel(pids, name, rect, kwin)
        # A caption-only miss does not prove a top-level owns no window:
        # an unnamed sibling of the same size could still claim that window.
        if reason == "ambiguous" or (
            reason == "no-kwin-window"
            and _match_toplevel(pids, "", rect, kwin)[1] != "no-kwin-window"
        ):
            poisoned = True
        mappings.append(_WindowMapping(window, reason, rect, anchor=anchor))

    claimed: dict[str, int] = {}
    for mapping in mappings:
        if mapping.window is not None:
            claimed[mapping.window["id"]] = claimed.get(mapping.window["id"], 0) + 1
    if poisoned or any(count > 1 for count in claimed.values()):
        for mapping in mappings:
            if mapping.window is not None:
                mapping.window, mapping.reason = None, "ambiguous-window-match"
        # A missing caption match or duplicate claim alone is not a tie to break.
        if paste_window is None or not any(m.reason == "ambiguous" for m in mappings):
            return pids, mappings, children
        binding = _active_paste_mapping(app, pids, children, kwin, paste_window)
        if binding is None:
            return pids, mappings, children
        index, active_mapping = binding
        mappings[index] = active_mapping

    if paste_window is not None:
        for frame, mapping in zip(children, mappings, strict=True):
            if mapping.window is None or mapping.window["id"] != paste_window:
                continue
            if [w["id"] for w in kwin if w["active"]] != [paste_window]:
                raise ActivationRefusedError("activation_conflict")
            try:
                assert limits is not None
                _bind_paste_focus(app, mapping, frame, limits, children, kwin, pids)
            except ActivationRefusedError:
                raise
            except Exception:
                raise ActivationRefusedError("focus_unreadable") from None

    for mapping in mappings:
        if mapping.window is not None and mapping.rect is not None and mapping.anchor:
            mapping.offset = (
                mapping.anchor[0] - mapping.rect[0],
                mapping.anchor[1] - mapping.rect[1],
            )
    return pids, mappings, children


# The D-Bus object path of every AT-SPI application node.
_APPLICATION_PATH = "/org/a11y/atspi/accessible/root"
# Popup top-levels the tracker remembers at most; the oldest is forgotten first.
_POPUP_TRACK_LIMIT = 64


def _toplevels(
    app: _AccessibleApp, limits: _WalkLimits | None = None
) -> list[_AccessibleTopLevel | None]:
    """The application's real top-levels: the nodes whose parent is ``app``.

    Qt lists every top-level QWindow as a child of its application, including
    the offscreen QQuickWindow of a QQuickWidget, whose content is also part of
    the widget's own subtree (System Settings, Info Center): that child's parent
    is a node inside another top-level, so it is an alias and left out, and its
    content is walked once, under the window that shows it. Qt also leaves its
    popups (context menus, combo box lists) out of the children although their
    parent is the application; the :class:`_PopupTracker` saw them appear and
    adds the ones still showing. A child that vanished stays as None, for the
    caller's window-set check.
    """
    listed = []
    for j in range(app.get_child_count()):
        if limits is not None and not limits.admit():
            raise ActivationRefusedError("walk_truncated")
        listed.append(app.get_child_at_index(j))
    toplevels = [child for child in listed if child is None or not _is_alias(child, app, listed)]
    return toplevels + _POPUPS.extra(app, toplevels)


def _is_alias(
    child: _AccessibleTopLevel, app: _AccessibleApp, listed: Sequence[object | None]
) -> bool:
    """Whether ``child``'s parent chain reaches ``app`` through another listed child.

    Every link must also hold from above: each parent must enumerate the node
    below it, so the child is proven reachable through that other top-level.
    Unreadable or broken chains keep the child: leaving out a real top-level
    would hide its elements, while keeping an alias only shows them twice.
    """
    node: Any = child
    for _ in range(_ACTION_SEARCH_MAX_DEPTH):
        try:
            parent = node.get_parent()
        except Exception:
            return False
        if parent is None:
            return False
        if parent != app and not _enumerates(parent, node):
            return False
        if parent == app:
            return node is not child and any(
                sibling is not None and sibling is not child and sibling == node
                for sibling in listed
            )
        node = parent
    return False


def _enumerates(parent: Any, node: object) -> bool:
    """Whether ``parent`` lists ``node`` among its first ``_ALIAS_MAX_SIBLINGS`` children."""
    try:
        count = min(parent.get_child_count(), _ALIAS_MAX_SIBLINGS)
        return any(parent.get_child_at_index(i) == node for i in range(count))
    except Exception:
        return False


class _PopupTracker:
    """Top-levels an application leaves out of its children, seen as they appear.

    Qt's application node omits ``Qt::Popup`` windows (QMenu context menus,
    combo box lists) from its children, so no walk from the desktop reaches
    them, but a popup reports its parent as the application and announces
    itself with ``object:state-changed:showing`` when it opens. The worker
    feeds those events to :meth:`note`; :meth:`extra` returns the remembered
    popups of an application that still show and are not already listed.
    Popups opened before the worker subscribed are never seen.
    """

    def __init__(self) -> None:
        self._seen: list[Any] = []

    def note(self, source: Any) -> None:
        """Remember ``source`` when it is a direct child of its application."""
        try:
            parent = source.get_parent()
        except Exception:
            return
        if parent is None or not _is_application(parent):
            return
        if any(seen == source for seen in self._seen):
            return
        self._seen.append(source)
        del self._seen[:-_POPUP_TRACK_LIMIT]

    def extra(self, app: object, listed: Sequence[object | None]) -> list[Any]:
        """``app``'s remembered popups that still show and are not in ``listed``.

        Popups that no longer exist are forgotten.
        """
        if not self._seen:
            return []
        alive: list[Any] = []
        extra: list[Any] = []
        for popup in self._seen:
            try:
                states = _state_nicks(popup)
                parent = popup.get_parent()
            except Exception:
                continue
            if "defunct" in states:
                continue
            alive.append(popup)
            if (
                parent == app
                and "showing" in states
                and not any(item is not None and item == popup for item in listed)
            ):
                extra.append(popup)
        self._seen = alive
        return extra


_POPUPS = _PopupTracker()


def _is_application(node: Any) -> bool:
    """Whether ``node`` is an application node, by its object path when it has one."""
    path = getattr(node, "path", None)
    if isinstance(path, str):
        return path == _APPLICATION_PATH
    try:
        return node.get_role_name() == "application"
    except Exception:
        return False


def _on_showing(event: Any) -> None:
    """``object:state-changed:showing`` handler: track popups as they open."""
    try:
        if event.detail1:
            _POPUPS.note(event.source)
    except Exception:
        return


def _match_toplevel(
    pids: frozenset[int],
    name: str,
    rect: tuple[int, int, int, int],
    kwin: list[KWinWindow],
) -> tuple[KWinWindow | None, str, tuple[int, int] | None]:
    """Match one AT-SPI top-level to exactly one KWin window.

    Returns the window, the failure reason, and the screen origin of the KWin
    rectangle the top-level's window-local coordinates start from. No
    singleton shortcut: every candidate must survive the caption and size
    checks even when it is the only window of the process. The size is
    compared with both the client geometry and the buffer geometry, whose
    shadow margin a client-side decorated window includes in its own
    coordinates; exactly one window may match through either. When that
    window matches through both, the client origin is used.
    """
    candidates = [w for w in kwin if w["pid"] in pids and _eligible(w)]
    candidates = [w for w in candidates if _caption_consistent(w["caption"], name)]
    size = (rect[2], rect[3])
    # Client rects first, so a window that matches through both keeps its client origin.
    matches = [(w, w["client"]) for w in candidates] + [(w, w["buffer"]) for w in candidates]
    matches = [(w, r) for w, r in matches if (r[2], r[3]) == size]
    if not matches:
        return None, "no-kwin-window", None
    if len({w["id"] for w, _ in matches}) > 1:
        return None, "ambiguous", None
    window, matched = matches[0]
    return window, "", (matched[0], matched[1])


def _eligible(window: KWinWindow) -> bool:
    """KWin windows that can own an AT-SPI top-level.

    Popups stay eligible: GTK3 menus are separate AT-SPI top-levels backed by
    KWin popup windows, and excluding them would leave a wrong singleton
    match. They still must pass the caption and size checks.
    """
    return bool(
        window["managed"]
        and not window["deleted"]
        and not window["desktop"]
        and not window["dock"]
        and not window["notification"]
    )


def _caption_consistent(caption: str, name: str) -> bool:
    """Caption check applies only when both sides are non-empty.

    Both sides are compared with whitespace runs collapsed to one space, the
    same way KWin simplifies a client title into its caption: KWrite 26.08
    names its AT-SPI frame 'file.txt  — KWrite' (two spaces) while KWin shows
    'file.txt — KWrite'.

    Accepts exact equality, the KDE " — App" suffix KWin shows for KDE apps
    (AT-SPI 'Open File' vs KWin 'Open File — KWrite'), or the status segments
    Chromium adds to its accessible window name (see
    :func:`_segments_inserted`). A plain prefix is never accepted: 'Document'
    must not match 'Document 2 — KWrite'.
    """
    n, c = " ".join(name.split()), " ".join(caption.split())
    if not n or not c:
        return True
    return c == n or c.startswith(n + " — ") or _segments_inserted(c, n)


# Chromium joins its window-title parts with " - ".
_TITLE_SEPARATOR = " - "
# Profile name, crash or network-error marker, audio indicator: the most status
# segments Chromium was seen to add to an accessible window name at once is two.
_MAX_INSERTED_SEGMENTS = 3


def _segments_inserted(caption: str, name: str) -> bool:
    """Whether ``name`` is ``caption`` with a few " - "-separated segments added.

    Chromium names its AT-SPI frame after the window title plus status
    segments KWin's caption does not carry: the profile name when several
    profiles exist ('Inbox - Google Chrome - Work' for KWin's 'Inbox - Google
    Chrome') and a crash or error marker before the browser name ('Inbox -
    Crashed - Google Chrome - Work'). The caption's segments must appear in the
    name in order, the first (page title) segment must be the same, and at
    most ``_MAX_INSERTED_SEGMENTS`` segments may be added. The size check and
    the uniqueness checks of :func:`_match_toplevel` still apply on top.
    """
    caption_parts = caption.split(_TITLE_SEPARATOR)
    name_parts = name.split(_TITLE_SEPARATOR)
    added = len(name_parts) - len(caption_parts)
    if not 0 < added <= _MAX_INSERTED_SEGMENTS or name_parts[0] != caption_parts[0]:
        return False
    remaining = iter(name_parts[1:])
    return all(part in remaining for part in caption_parts[1:])


def _window_rect(element: _AccessibleTopLevel) -> tuple[int, int, int, int] | None:
    """Window-local extents of an AT-SPI element, or None when unavailable."""
    try:
        component = element.get_component_iface()
        if component is None:
            return None
        rect = component.get_extents(Atspi.CoordType.WINDOW)
        return rect.x, rect.y, rect.width, rect.height
    except Exception:
        return None


# ── Device-pixel web content ─────────────────────────────────────────────
#
# Chromium on Wayland with a fractional output scale reports the extents of
# web content (a "document web" node and everything inside it) in device
# pixels while its own browser UI reports logical pixels: at scale 1.6 the
# page's document is 1.6 times the size of the logical panel that holds it.
# Such a document is recognised by that ratio, which must equal one of KWin's
# output scales in both dimensions, and its subtree is divided by the scale.

_WEB_DOCUMENT_ROLE = "document web"
# Rounding of the parent's logical size and of the document's device size
# leaves up to about 1.5 px of error at scale 2; a coincidental size ratio is
# far less precise than that.
_DEVICE_PIXEL_SLACK = 2


class _OutputScales:
    """KWin's output scales, read at most once per walk and only when needed."""

    def __init__(self) -> None:
        self._scales: tuple[float, ...] | None = None

    def __call__(self) -> tuple[float, ...]:
        if self._scales is None:
            self._scales = _read_output_scales()
        return self._scales


def _read_output_scales() -> tuple[float, ...]:
    """The scale of every KWin output; empty when KWin cannot be asked."""
    try:
        from kwin_mcp import geometry

        screens = geometry.outputs()["screens"]
        if not isinstance(screens, list):
            return ()
        return tuple(float(screen["scale"]) for screen in screens)
    except Exception:
        return ()


def _device_pixel_scale(
    rect: tuple[int, int, int, int],
    parent_rect: tuple[int, int, int, int] | None,
    scales: Callable[[], tuple[float, ...]],
) -> float:
    """The output scale a web document's extents are in, or 1.0 for logical px.

    ``rect`` is the document's window-local rectangle and ``parent_rect`` its
    parent's, in logical px. A document the size of its parent times an output
    scale other than 1 (within ``_DEVICE_PIXEL_SLACK`` px per dimension) is in
    device pixels; KWin is only asked for its scales when the sizes differ.
    """
    if parent_rect is None:
        return 1.0
    width, height = rect[2], rect[3]
    parent_width, parent_height = parent_rect[2], parent_rect[3]
    if min(width, height, parent_width, parent_height) <= 0:
        return 1.0
    if abs(width - parent_width) <= _DEVICE_PIXEL_SLACK:
        return 1.0
    for scale in scales():
        if scale <= 0 or scale == 1.0:
            continue
        if (
            abs(width - parent_width * scale) <= _DEVICE_PIXEL_SLACK
            and abs(height - parent_height * scale) <= _DEVICE_PIXEL_SLACK
        ):
            return scale
    return 1.0


def _to_logical(info: ElementInfo, scale: float) -> None:
    """Divide device-pixel extents by ``scale`` in place (no-op at 1.0)."""
    if scale == 1.0 or not info.has_extents:
        return
    info.x = round(info.x / scale)
    info.y = round(info.y / scale)
    info.width = round(info.width / scale)
    info.height = round(info.height / scale)


def _extract_info(
    element: Atspi.Accessible, depth: int, text_max_chars: int | None = _MAX_TEXT_CHARS
) -> ElementInfo:
    """Extract information from an AT-SPI accessible element.

    The Text content is cut at ``text_max_chars`` characters (marked with an
    ellipsis); ``<= 0`` reads it whole.
    """
    role = element.get_role_name() or "unknown"
    name = element.get_name() or ""
    description = element.get_description() or ""

    states = _state_nicks(element)

    # Get position and size. WINDOW extents are window-local and reliable for
    # both Qt and GTK; SCREEN extents are (0,0) on GTK4 and already include the
    # output origin for Qt on a second output, so they cannot be used here.
    # _finalize() adds the origin of the matched KWin rectangle.
    x, y, width, height = 0, 0, 0, 0
    has_extents = False
    try:
        component = element.get_component_iface()
        if component is not None:
            rect = component.get_extents(Atspi.CoordType.WINDOW)
            x, y, width, height = rect.x, rect.y, rect.width, rect.height
            has_extents = True
    except Exception:
        pass

    # Get available actions
    actions: list[str] = []
    try:
        action_iface = element.get_action_iface()
        if action_iface is not None:
            for i in range(action_iface.get_n_actions()):
                action_name = action_iface.get_action_name(i)
                if action_name:
                    actions.append(action_name)
    except Exception:
        pass

    # Editors and entries carry their content in the Text interface rather than
    # in the name, so without this their contents are invisible to callers. The
    # cap keeps a whole document out of a tree dump that walks every element.
    text = ""
    try:
        text_iface = element.get_text_iface() if text_max_chars is not None else None
        if text_iface is not None and text_max_chars is not None:
            # Call through the interface class: the bound method on the
            # accessible returns an empty string on this PyGObject version.
            count = Atspi.Text.get_character_count(text_iface)
            if count:
                end = count if text_max_chars <= 0 else min(count, text_max_chars)
                text = Atspi.Text.get_text(text_iface, 0, end)
                if end < count:
                    text += "…"
    except Exception:
        pass

    # Scrollbars and sliders keep their position in the Value interface; without
    # it a caller can see that a scrollbar exists but not where it sits.
    value: float | None = None
    value_max: float | None = None
    try:
        value_iface = element.get_value_iface()
        if value_iface is not None:
            value = float(Atspi.Value.get_current_value(value_iface))
            value_max = float(Atspi.Value.get_maximum_value(value_iface))
    except Exception:
        pass
    return ElementInfo(
        role=role,
        name=name,
        description=description,
        states=states,
        x=x,
        y=y,
        width=width,
        height=height,
        actions=actions,
        text=text,
        value=value,
        value_max=value_max,
        children_count=element.get_child_count(),
        depth=depth,
        has_extents=has_extents,
        mapped=False,
        unavailable="",
    )


# ── Worker entrypoint ────────────────────────────────────────────────────


def _locator(request: dict[str, Any]) -> Locator:
    return Locator.model_validate(request.get("locator") or {})


def _limits(request: dict[str, Any]) -> _WalkLimits:
    """Walk bounds and scope of a query/wait request.

    A missing or null ``max_depth`` is unlimited; a missing or null
    ``window_ids`` leaves the walk unscoped.
    """
    max_depth = request.get("max_depth")
    window_ids = request.get("window_ids")
    return _WalkLimits(
        max_depth=None if max_depth is None else int(max_depth),
        max_nodes=int(request.get("max_nodes", DEFAULT_MAX_NODES)),
        text_max_chars=int(request.get("text_max_chars", _MAX_TEXT_CHARS)),
        windows=None if window_ids is None else frozenset(str(i) for i in window_ids),
    )


def _handle_request(request: dict[str, Any]) -> dict[str, Any]:
    """Dispatch one JSON request to its operation.

    Refusals (stale refs, missing actions, ambiguous or incomplete strict
    searches) are answered ``{"ok": false, "error": <text>}``: the worker is
    fine and the text is meant for the caller as it is.
    """
    op = request.get("op", "")
    # Only the immediate next worker request can use a completed pre-Ctrl scan.
    pending, _REFS.paste_guard = _REFS.paste_guard, None
    saved, _REFS.paste_scan = _REFS.paste_scan, None
    if op == "paste_structure":
        scan = saved[2] if saved and saved[:2] == (request["window_id"], request["ref"]) else None
        return {"ok": True, "result": post_snapshot.capture(request, scan)}
    if op != "paste_focus" or not request.get("after_paste"):
        _REFS.paste_baseline = None
    if op == "paste_guard":
        try:
            valid = (
                pending is not None
                and valid_deadline(request.get("deadline"))
                and pending[:2] == (request["window_id"], request["ref"])
                and pending[2](request["deadline"], request["workspace"])
            )
        except ActivationRefusedError as exc:
            detail = str(exc)
            if detail in ("deadline_expired", "window_query_failed", "window_not_focused"):
                return {"ok": True, "result": False, "reason": detail}
            valid = False
        except Exception:
            valid = False
        return {"ok": True, "result": valid}

    if "deadline" in request and not valid_deadline(request["deadline"]):
        return {"ok": False, "error": "Invalid deadline"}

    if op == "query":
        try:
            elements, walk = query_elements(_locator(request), _limits(request))
        except _ScopeUnavailableError as exc:
            return {"ok": False, "error": str(exc)}
        return {"ok": True, "result": elements, "walk": walk}

    if op == "wait":
        try:
            result = wait_elements(
                _locator(request),
                _limits(request),
                until=str(request.get("until", "present")),
                timeout_ms=int(request.get("timeout_ms", 5000)),
                poll_interval_ms=int(request.get("poll_interval_ms", 200)),
            )
        except _ScopeUnavailableError as exc:
            return {"ok": False, "error": str(exc)}
        return {"ok": True, "result": result}

    if op == "resolve":
        return {"ok": True, "result": resolve_refs([str(ref) for ref in request.get("refs", [])])}

    if op == "prepare_activation":
        return {
            "ok": True,
            "result": _prepare_activation(
                request["window_id"], request.get("deadline"), request.get("expected")
            ),
        }

    if op == "confirm_activation":
        _ACTIVATION.confirm(request["window_id"], request["activated_at"])
        return {"ok": True, "result": True}

    if op == "paste_focus":
        from kwin_mcp.editable_text import FocusDiagnostics, paste_focus

        diagnostics = FocusDiagnostics()
        ref = paste_focus(request, diagnostics)
        result: dict[str, Any] = {"ok": True, "result": ref}
        if request.get("after_paste") and (
            ref is None
            or (
                "final_expected" in request
                and (
                    not diagnostics.text_digest
                    or request["final_expected"] != diagnostics.text_digest
                )
            )
        ):
            result["post_structure"] = post_snapshot.capture(request, diagnostics.scan)
        elif request.get("retain_scan") and diagnostics.scan is not None and ref is not None:
            _REFS.paste_scan = (request["window_id"], ref, diagnostics.scan)
        if ref is None:
            return {**result, "reason": diagnostics.reason}
        if diagnostics.text_digest is not None:
            result["text_digest"] = diagnostics.text_digest
        if diagnostics.post_detail:
            result["post_focus_detail"] = diagnostics.post_detail
        return result

    if op == "edit_text":
        from kwin_mcp.editable_text import edit

        try:
            result = edit(request)
        except Exception:
            result = {"dispatch": "unknown"}
        return {"ok": True, "result": result}

    if op == "action":
        try:
            result = invoke_action(
                dict(request.get("address") or {}), request.get("action_name", "")
            )
        except _ActionRefusedError as exc:
            return {"ok": False, "error": str(exc)}
        return {"ok": True, "result": result}

    return {"ok": False, "error": f"Unknown operation: {op}"}


def _serve(generation: int) -> None:
    """Answer newline-delimited JSON requests on stdin until EOF.

    Refs are minted for ``generation``. A request that raises is answered
    with ``{"worker_error": ...}`` so the caller can discard this worker and
    retry on a fresh one.
    """
    import warnings

    global _REFS
    _REFS = _RefTable(generation)

    # The worker's stderr is the server's stderr; silence the one library
    # warning that fires on every tree walk and is not actionable for users.
    warnings.filterwarnings("ignore", message=r"Atspi\.Action\.get_action_name is deprecated")

    # Keep the response stream private: anything a library prints lands on stderr.
    responses = os.fdopen(os.dup(sys.stdout.fileno()), "w", encoding="utf-8")
    os.dup2(sys.stderr.fileno(), sys.stdout.fileno())

    def answer(line: bytes) -> None:
        try:
            request = json.loads(line)
            if isinstance(request, dict) and request.get("op") in _ATSPI_OPS:
                # Not at start: libatspi aborts the process when the a11y bus is
                # unreachable, and a request that needs no AT-SPI must still work.
                _subscribe_popups()
            resp = _handle_request(request)
        except Exception as exc:
            resp = {"worker_error": f"{type(exc).__name__}: {exc}"}
        responses.write(json.dumps(resp) + "\n")
        responses.flush()

    # libatspi subscribes this process to AT-SPI event signals on the a11y bus and
    # reads them only when the GLib main context runs. A worker that blocked on
    # stdin between requests never read them: its queue grew until dbus-broker's
    # per-UID quota ran out, and the broker then disconnected every peer of that
    # UID (browsers, Qt apps, the registry), emptying the desktop's tree. So the
    # worker idles in a GLib main loop that dispatches bus traffic as it arrives
    # and reads requests from a stdin watch.
    loop = GLib.MainLoop()
    fd = sys.stdin.fileno()
    pending = bytearray()

    def on_stdin(_fd: int, _condition: GLib.IOCondition) -> bool:
        chunk = os.read(fd, 65536)
        if not chunk:
            if pending.strip():
                answer(bytes(pending))
            loop.quit()
            return False
        pending.extend(chunk)
        while (end := pending.find(b"\n")) >= 0:
            line = bytes(pending[: end + 1])
            del pending[: end + 1]
            answer(line)
        return True

    _unix_fd_add(fd, GLib.IOCondition.IN | GLib.IOCondition.HUP | GLib.IOCondition.ERR, on_stdin)
    loop.run()


# The worker's event listener; kept referenced so it stays registered.
_LISTENERS: list[Any] = []
# Requests that read the AT-SPI tree; the first one subscribes to popup events.
_ATSPI_OPS = frozenset({"query", "wait", "resolve", "action", "edit_text", "paste_focus"})
_SUBSCRIBE_TRIED: list[bool] = []


def _subscribe_popups() -> None:
    """Feed ``object:state-changed:showing`` events to the popup tracker (once).

    The subscription makes applications emit showing changes on the bus, which
    the main loop dispatches between requests. Failing to subscribe only costs
    the popups, so it is not an error.
    """
    if _SUBSCRIBE_TRIED:
        return
    _SUBSCRIBE_TRIED.append(True)
    try:
        listener = Atspi.EventListener.new(_on_showing)
        listener.register("object:state-changed:showing")
    except Exception as exc:
        print(f"kwin-mcp: cannot track popup menus: {exc}", file=sys.stderr)
        return
    _LISTENERS.append(listener)


def _unix_fd_add(
    fd: int, condition: GLib.IOCondition, callback: Callable[[int, GLib.IOCondition], bool]
) -> None:
    """Watch ``fd`` in the default main context.

    GLib 2.80 moved the Unix fd watch to GLibUnix and PyGObject warns on the old
    ``GLib.unix_fd_add_full`` name; the warning reached the server's stderr (and
    the CLI's output) on every worker start. Older GLib has only the old name.
    """
    try:
        gi.require_version("GLibUnix", "2.0")
        from gi.repository import GLibUnix
    except (ValueError, ImportError):
        GLib.unix_fd_add_full(GLib.PRIORITY_DEFAULT, fd, condition, callback)
        return
    GLibUnix.fd_add_full(GLib.PRIORITY_DEFAULT, fd, condition, callback)
