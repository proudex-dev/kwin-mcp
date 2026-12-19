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

## Identical browser windows

For private paste only, a same-process frame ambiguity can be resolved when
KWin reports the exact target as active and AT-SPI reports a single active,
showing, non-defunct top-level matching its caption and geometry. Both are
checked again after mapping. Ordinary element queries and the initial
inspection for an explicit element still use conservative window matching.

There is no shared surface identifier. After switching between identical
siblings, Chrome can still report the old frame as active. In that case
KWin routes keys to its focused window, but AT-SPI may supply focus evidence
from the sibling. A field change inside the target could go undetected and
the paste could reach an unintended field there. During acceptance, switch
between identical windows across workspaces and verify that AT-SPI activation
follows KWin. Read the intended field back before submitting anything.

The initial binding scans for exactly one focused accessible, even if a
match appears early. It allows up to 20,000 nodes and 8 seconds, reserving
1 second for the stability check and IPC inside the transaction deadline.
Rechecks use the same ref and keep the 2-second IPC cap. A slow individual
bus call can still exhaust the IPC timeout.

On refusal, inspect the structured `reason` and the server log. The gateway
can retain `paste_refused_before_key` and expose this code as `subreason` in
both its receipt and audit. Codes contain no window titles or pasted data.

- `ambiguous_frames` or `focus_unmapped` means the target could not be bound.
- `focus_not_reported` means a mapped frame had no reported focus. Check
  `multiple_focused` and `focus_unreadable` separately.
- `walk_truncated` means a time or node limit stopped discovery, even if a
  focused element was found. `atspi_timeout` means the worker did not reply in time.
- `clipboard_not_ready` and `selection_not_owned` distinguish helper readiness
  from a failed ownership check. After V, an unconfirmed transfer remains
  uncertain. Do not retry it automatically.
