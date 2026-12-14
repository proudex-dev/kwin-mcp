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
