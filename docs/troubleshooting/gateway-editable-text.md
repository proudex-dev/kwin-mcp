# Workstation gateway text backend

`element_text` is a workstation-mcp backend extension, not a standalone
agent-facing tool. It accepts an existing accessibility ref, its exact KWin
window ID, mode (`inspect`, `insert` at the caret, or `replace`), text, and a
short host-monotonic deadline. It re-resolves the ref and window mapping in
the running AT-SPI worker without replaying a failed write. It does not change
focus, access the system clipboard, inject keys, or return password values.

Use workstation-mcp to obtain task binding, receipts and shared-seat
coordination. An uncertain mutation must not be retried automatically.

The private `paste_key` companion checks the current workspace and exact
active KWin window immediately before dispatching one of two paste chords.
It does not own the clipboard or obtain visible input consent; the gateway
must do both. A compositor focus change can still race EIS delivery.
