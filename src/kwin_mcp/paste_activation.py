"""Short-lived activation evidence for a single private paste target."""

from __future__ import annotations

import time
from dataclasses import dataclass
from typing import Any

EVENT_WINDOW_S = 2.0
MAX_AGE_S = 180.0
_MAX_EVENTS = 128
_KINDS = (
    "window:activate",
    "window:deactivate",
    "object:state-changed:active",
    "object:state-changed:focused",
)


class ActivationRefusedError(Exception):
    """Only fixed reason codes may cross the worker boundary."""


@dataclass(frozen=True)
class Evidence:
    epoch: int
    revision: int
    frame: Any
    candidates: tuple[Any, ...]


class ActivationTracker:
    """Worker-local listener. Never query the tree from a bus callback."""

    def __init__(self) -> None:
        self.listener: Any = None
        self.subscribed = False
        self.epoch = 0
        self.owner: tuple[int, Any] | None = None
        self.target = ""
        self.switch_required_for = ""
        self.started = 0.0
        self.confirmed: float | None = None
        self.events: list[tuple[float, str, Any, bool]] = []
        self.invalid = False
        self.candidates: list[Any] = []
        self.matching: tuple[Any, ...] = ()
        self.from_peer = False

    def reset(self) -> None:
        self.epoch += 1
        self.owner = None
        self.target = ""
        self.switch_required_for = ""
        self.confirmed = None
        self.events.clear()
        self.candidates.clear()
        self.matching = ()
        self.from_peer = False
        self.invalid = False

    def subscribe(self, atspi: Any) -> bool:
        if self.listener is None:
            self.listener = atspi.EventListener.new(self.receive)
            self.subscribed = all(self.listener.register(kind) for kind in _KINDS)
        return self.subscribed

    def arm(
        self,
        target: str,
        pid: int,
        app: Any,
        candidates: list[Any],
        *,
        matching: list[Any] | None = None,
        from_peer: bool = False,
    ) -> None:
        self.owner = pid, app
        self.started = time.monotonic()
        self.candidates = candidates
        self.matching = tuple(matching if matching is not None else candidates)
        self.from_peer = from_peer
        self.target = target

    def receive(self, event: Any) -> None:
        now = time.monotonic()
        if not self.target or self.invalid:
            return
        try:
            if len(self.events) >= _MAX_EVENTS or event.source is None:
                self.invalid = True
                return
            kind = event.type
            if kind not in _KINDS:
                self.invalid = True
                return
            positive = kind == "window:activate" or (
                kind.startswith("object:") and event.detail1 == 1
            )
            self.events.append((now, kind, event.source, positive))
        except Exception:
            self.invalid = True

    def confirm(self, target: str, stamp: float) -> None:
        if target == self.target and self.started < stamp <= time.monotonic():
            self.confirmed = stamp
        else:
            self.reset()

    def evidence(self, target: str, pid: int, app: Any, candidates: list[Any]) -> Evidence:
        if target == self.switch_required_for:
            raise ActivationRefusedError("activation_switch_required")
        stamp = self.confirmed
        if target != self.target or stamp is None:
            raise ActivationRefusedError("activation_missing")
        if self.invalid:
            raise ActivationRefusedError("activation_conflict")
        if not 0 <= time.monotonic() - stamp <= MAX_AGE_S:
            raise ActivationRefusedError("activation_expired")
        if self.matching != tuple(candidates):
            raise ActivationRefusedError("activation_mismatch")
        frame = None
        departed = False
        seen: set[str] = set()
        for received, kind, source, positive in self.events:
            if received <= stamp or kind == "object:state-changed:focused":
                continue
            if not positive:
                if frame is not None:
                    raise ActivationRefusedError("activation_conflict")
                if source in self.matching:
                    departed = True
                continue
            # A delayed peer activation plus stale peer focus can agree with
            # each other. Require the previous twin to depart first. The
            # contradiction check below also excludes a loss on the winner.
            if self.from_peer and not departed:
                raise ActivationRefusedError("activation_missing")
            if received - stamp > EVENT_WINDOW_S:
                raise ActivationRefusedError("activation_expired")
            # Chrome can send both notifications for one activation. A second
            # transition, even back to the same source, poisons this epoch.
            if kind in seen or (frame is not None and source != frame):
                raise ActivationRefusedError("activation_conflict")
            seen.add(kind)
            frame = source
        if frame is None:
            raise ActivationRefusedError("activation_missing")
        # A pre-boundary event cannot authorize the frame. It can still
        # contradict a later event, as can a reordered loss on that frame.
        for _, kind, source, positive in self.events:
            if kind != "object:state-changed:focused" and positive != (source == frame):
                raise ActivationRefusedError("activation_conflict")
        if self.owner != (pid, app) or frame not in self.candidates:
            raise ActivationRefusedError("activation_mismatch")
        return Evidence(self.epoch, len(self.events), frame, tuple(candidates))
