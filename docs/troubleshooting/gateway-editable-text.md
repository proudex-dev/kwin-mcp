# Workstation gateway text backend

`element_text` is a workstation-mcp backend extension, not a standalone
agent-facing tool. It accepts an existing accessibility ref, its exact KWin
window ID, mode (`inspect`, `insert` at the caret, or `replace`), text, and a
short host-monotonic deadline. It re-resolves the ref and window mapping in
the running AT-SPI worker without replaying a failed write. It does not change
focus, access the system clipboard, inject keys, or return password values.

Use workstation-mcp to obtain task binding, receipts and shared-seat
coordination. An uncertain mutation must not be retried automatically.

The private `paste_key` companion owns the temporary clipboard offer. After
confirming ownership, it re-verifies the exact window and bound accessible
field before pressing Ctrl and again immediately before V. Lost ownership
or a changed target after V makes the outcome uncertain. A transfer counts
only if the helper fully writes the text to a Wayland request observed after
the final key dispatch boundary. An earlier selection read cannot satisfy
the wait or consume the notification for a later read. If there is no
qualifying transfer, the result is uncertain. Wayland does not identify the
requester or confirm that a field changed: the gateway reports a confirmed
transfer as `dispatched_unverified`, not `verified`. The gateway obtains
visible input consent. A compositor focus change can still race EIS delivery.
Older gateways may include `input_dir`; the backend ignores it for wire
compatibility and does not use physical devices.

Coordinated calls carry the backend generation and a monotonic transaction
token. The private `input_fence` no-op records a higher token even when the
tool thread is busy. An old call cannot press another key and releases any
keys it already pressed. The recovery acknowledgment can also wait for the
tool thread to drain. Requests addressed to a previous backend generation
are rejected before dispatch, including after a restart.

## Identical windows

The matching workstation-mcp gateway routes exact window focus and the
activation after app launch through private `window_focus_cas` on the same
keep-alive server as `paste_key`. A gateway that runs its own KWin script
cannot establish this evidence. An older backend without this entry must
refuse gateway focus. The public `window_focus` tool still works directly.

The gateway sends the target ID, expected desktop and active ID (possibly
null), and a host-monotonic deadline. One KWin script checks the deadline
and expected pair before assigning the target. Only a matching readback
returns a confirmed focus pair. A mismatch or refusal makes no assignment.
A missing reply leaves the outcome unknown. Never replay the mutation.

For a browser with identical frames, switch from another window. The worker
samples matching frames before the switch. The eventual frame must have
lacked both activation and focused descendants in that sample. A unique
candidate skips the subtree scan. Preparation budgets one second including
discovery. A late preparation reply is discarded without resetting the worker.

KWin must change the active window to the target and confirm it on readback.
The worker requires a frame activation or positive active-state event strictly
after the script reply and within two seconds. When switching from an
identical peer, another matching frame must first report deactivation or
loss of active state after the reply. A focused event alone never suffices.
Re-focusing an active target preserves existing evidence without renewing
its three-minute lifetime. Worker replacement, contradictory transitions,
changed candidates or an incomplete event history prevent reuse.

Qt and GTK can instead supply a single live, showing active frame on both
observations. Chrome and unknown toolkits still need the event evidence.
Both paths require exactly one focused descendant across matching subtrees,
in the selected frame. The worker checks ancestry, process, geometry and
both KWin snapshots. It pins the frame, focused object and evidence to the
ref. Each recheck, including before Ctrl and V, uses one Collection query
per supported frame, with a bounded walk when unavailable. Incomplete
walks refuse. Ordinary queries, actions and explicit-element inspection
retain conservative window matching.

KWin and AT-SPI have no shared surface identifier. Receipt time cannot prove
event generation time. Delayed or missing signals can cause refusals, and
correlated stale state and events remain a risk. Before live use, check both
switch directions with distinct and identical frames, including rapid switches
and heavy pages. Stop on any mismatched binding. Verify the intended field
before submission.

The initial binding scans for exactly one focused accessible, even if a
match appears early. It allows up to 20,000 nodes and 8 seconds, reserving
1 second for the stability check and IPC inside the transaction deadline.
Rechecks use the same ref and keep the 2-second IPC cap. A slow individual
bus call can still exhaust the IPC timeout.

On refusal, inspect the structured `reason` and the server log. The gateway
can retain `paste_refused_before_key` and expose this code as `subreason` in
both its receipt and audit. Codes contain no window titles or pasted data.

- `activation_missing` means no confirmed transition or qualifying notification.
  `activation_expired` means an event or the binding exceeded its time window.
  `activation_conflict` covers competing events, lost history and inconsistent
  active state. `activation_mismatch` means the event source, eligible frames
  or focus owner did not agree. Older gateway allowlists may report
  `backend_reason_unavailable` for these codes.
- `ambiguous_frames` or `focus_unmapped` means the target could not be bound.
- `focus_not_reported` means a mapped frame had no reported focus. Check
  `multiple_focused` and `focus_unreadable` separately.
- `walk_truncated` means a time or node limit stopped discovery, even if a
  focused element was found. `atspi_timeout` means the worker did not reply in time.
- `clipboard_not_ready` and `selection_not_owned` distinguish helper readiness
  from a failed ownership check. After V, an unconfirmed transfer remains
  uncertain. Do not retry it automatically.
