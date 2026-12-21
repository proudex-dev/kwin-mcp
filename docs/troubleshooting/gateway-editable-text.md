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
requester. To confirm dispatch, the backend also requires an exact change
in the original field. It predicts insertion at the caret or replacement of
one selection before Ctrl and compares the entire field after release. Only a
digest crosses the worker boundary on readback. Password and protected
values are never read. An unchanged, unexpected, unreadable or oversized
value (over 32,768 characters) leaves the receipt `uncertain`. So do missing
caret or selection details. The gateway can still report a confirmed dispatch
as `dispatched_unverified`. The gateway obtains visible input consent.
A compositor focus change can still race EIS delivery.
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

For identical Chrome, Chromium or unknown-toolkit frames, you must switch
from another window outside the identical group. Wait until every matching
frame is inactive and has no focused input or competing control before
switching to the target. A direct switch between twins cannot establish
identity, even if the departure and arrival notifications appear in order.
A unique candidate skips the preparation scan. Preparation budgets one
second including discovery. A late preparation reply is discarded without resetting the worker.

KWin must change the active window to the target and confirm it on readback.
The worker requires a frame activation or positive active-state event strictly
after the script reply and within two seconds. For the Qt/GTK event
fallback from an identical peer, another matching frame must first report
deactivation or loss of active state after the reply. A focused event alone never suffices.
Re-focusing an active target preserves existing evidence without renewing
its three-minute lifetime. Worker replacement, contradictory transitions,
changed candidates or an incomplete event history prevent reuse.

Qt and GTK can instead supply a single live, showing active frame on both
observations. Chrome and unknown toolkits still need the event evidence.
The worker checks ancestry, process, geometry and both KWin snapshots.
It pins the frame, focused object and evidence to the ref.

## Field selection and rechecks

For every paste, including a uniquely mapped window, the KWin target must
be active on both snapshots. Exactly one focused input across all candidate
trees must belong to the independently selected frame. An editable state
counts on any document or editor. Text, entry, password text, edit bar and
paragraph roles also count without that state. The active target may itself
be a dialog, alert or file chooser. Native popup, menu, dialog and list
ancestors below it block paste, except for editable Qt inline text fields
inside lists. Inside a web document, a list or ARIA dialog may contain the
input. Competing focus still blocks paste.

The worker rechecks the application's AT-SPI top-level set, including for
unique mappings. A separate popup needs an explicit link to another inactive
frame through AT-SPI `popup-for` or `subwindow-of`, or a KWin transient
owner in another background window. A retained top-level with no KWin
match or ownership link may report showing. Ignore it only when it is
inactive, its entire tree has no focus and KWin has no unexplained transient
or popup for the application.

After transfer, one inactive completion dropdown may appear, including during
a recheck. Its accessible must link to the bound input and have no focused
node. A matching KWin popup must be attached to the target and cannot be
a dialog or modal. For a KWin-only popup the worker infers completion from
that parent and the input's `supports-autocompletion` state. This inference
does not prove field ownership. The same exact readback is required.
This exception never authorizes a keypress.

Only the Chrome and Chromium toolkits can retain non-editable `document web`
focus without competing with the input. The worker still checks their children.
Electron apps reporting Chromium get the same treatment. Every other
structural focus counts during preparation and field selection. With several
WebContents in a single frame (side panel, split view or docked DevTools),
or delayed cross-site iframe focus, a stale input in another document may
be the only focused input reported. A readback mismatch cannot undo delivery
to a different document. Inspect the intended field before proceeding.

Collection positives can expose conflicts early.
Even an apparently valid match may omit another input, and an empty
result may miss the entire focus set. The worker scans at binding, immediately
before Ctrl, and at both post-transfer checks. The pre-Ctrl scan also predicts
the expected edit.
Ordinary queries, actions and explicit-element inspection keep their existing
matching rules.

KWin and AT-SPI have no shared surface identifier. Receipt time cannot prove
event generation time. Delayed or missing signals can cause refusals, and
correlated stale state and events remain a risk. Before live use, check both
switch directions with distinct and identical frames, including rapid switches
and heavy pages. Stop on any mismatched binding. Verify the intended field
before submission.

Seat keys can reach another field or window if focus changes between the
last check and delivery. A change detected after V leaves the receipt
`uncertain`. Check the destination and never automatically replay the paste.

Each full scan looks for exactly one focused input, even if a match appears
early. Each walk allows up to 20,000 nodes and 8 seconds.
The IPC cap is 9 seconds per request. The transaction deadline limits both,
with one second reserved for stability and IPC. Rechecks keep the original
ref. A slow individual bus call or several large scans can still exhaust
the available time.

Ctrl-down starts a separate 300 ms deadline for dispatching V, including
Shift if requested, selection ownership and IPC. The existing worker reads
the desktop, active window and window set in one KWin script. No process
starts during this check. The worker also checks accessible top-levels, frame evidence,
and the original field's parent chain, role, editability and focus. It reads
field focus last. It never walks descendant trees while Ctrl is down.
Failure or expiry releases the modifiers and refuses V.

The short check can veto changes to top-level child counts or focus on
up to eight previously idle editable nodes. It cannot prove that every
other field stayed unfocused after the full scan. Scheduling and device
delays can affect actual release time. Slow post-transfer checks can still
exhaust the transaction deadline and leave the receipt uncertain.

On refusal, inspect the structured `reason` and the server log. The gateway
can retain `paste_refused_before_key` and expose this code as `subreason` in
both its receipt and audit. Codes contain no window titles or pasted data.

- `atspi_busy` means the final guard could not acquire the worker lock.
- After V, `input_superseded` means the final fence rejected the old transaction.
  `deadline` covers expiry after dispatch. Both leave the outcome uncertain.
- For `key_release`, check `backend_dispatch`: `unknown` means cleanup failed
  before the V attempt, and `uncertain` means V was attempted.
- `ctrl_to_v` measures through the V attempt, including the held guard.
  It is absent on a refusal before V. It does not measure modifier release time.

If both KWin script unload attempts raise, the warning includes
`possible_leftovers=1` for that request. The count describes a possible
leftover script because a failed reply can leave its unload state unknown.

- `activation_switch_required` means a matching peer was active in KWin or
  a matching frame still reported active state or input focus during preparation.
  Switch to a distinct window, let focus settle, then focus the target via
  the gateway and verify the intended field before retrying.
- `activation_missing` means no confirmed transition or qualifying notification.
  `activation_expired` means an event or the binding exceeded its time window.
  `activation_conflict` covers competing events, lost history and inconsistent
  active state, overlays or an input in the wrong frame. `activation_mismatch`
  means the event source or eligible frames did not agree. Older gateway
  allowlists may report `backend_reason_unavailable` for these codes.
- `ambiguous_frames` or `focus_unmapped` means the target could not be bound.
- `focus_not_reported` means a mapped frame had no focused input.
  `multiple_focused` indicates competing focus or duplicate matches.
  `focus_unreadable` includes an incomplete or truncated focus walk.
- `walk_truncated` means a time or node limit stopped discovery, even if a
  focused element was found. `atspi_timeout` means the worker did not reply in time.
- `clipboard_not_ready` and `selection_not_owned` distinguish helper readiness
  from a failed ownership check. After V, an unconfirmed transfer remains
  uncertain. Do not retry it automatically.

## Measure the guard without pressing keys

From the checkout in a Wayland session with accessibility already enabled, run

```sh
uv run --frozen python -m kwin_mcp.paste_guard_probe --delay 5 --samples 10
```

During the delay, focus an empty, disposable text field in a uniquely
identifiable window. Keep focus there through the run. Use a single window
if identical frames require activation history. The probe starts a private
worker and performs the usual field binding and pre-Ctrl recheck for each
sample. These can read field text for the edit prediction. The probe never
activates a window, opens an input device, accesses the clipboard or sends
keys. It prints only times and counts for a live run.

`elapsed_ms` times the production guard call, including worker IPC, the
KWin snapshot and the final accessibility checks. Setup and full scans are
outside the timer. The probe allows the guard the full 300 ms. In a real
paste the modifier delays, device waits and clipboard ownership check use
part of that budget, so look for headroom. A successful probe does not
verify key delivery or readback.

- `passed` counts positive replies before expiry.
- `refused` counts negative replies and errors before expiry.
- `over_budget` counts calls that used at least 300 ms.
- `setup_failed` counts attempts that could not bind and arm a field.
  They have no timing sample.

Exit status is zero only if all requested samples passed. A late worker
reply is discarded before the next request. The worker unloads its script
on exit from the check, even on timeout. If the worker dies, the gateway
uses its private script directory to retry unloading and remove leftovers.
This recovery requires a surviving gateway and a responsive KWin session bus.
