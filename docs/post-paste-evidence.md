# Post-dispatch paste evidence

By default (`kwin-mcp --paste-snapshot=on-failure`), the private paste
transport returns structural evidence on uncertain delivery. For a success
control, start the backend with `--paste-snapshot=always`. This process
option also samples confirmed pastes after Ctrl release, selection cleanup,
final readback and the delivery decision. It uses the same limits and schema.
It can add latency. Remove the flag after collecting the comparison.
The caller cannot enable the option in a paste request.

The workstation gateway validates the schema again, retains `post_structure`
only in the owner's input audit and rebuilds `post_snapshot` for the caller.
No names, captions, field contents, raw identifiers, digests, coordinates,
arbitrary roles or exception strings belong in either structure.

A failed focus scan uses its own top-level and window observations, plus
bounded structural reads before the worker replies. The final readback can
also identify a missing or mismatched digest. For failures outside a focus
scan, such as losing the foreground window, the engine requests evidence
from the same worker without spawning or retrying. Diagnostics never send
keys, request text, override a refusal or authorize a paste. A deadline or
missing worker can leave only `{"unavailable": true}`. Capture is best effort
and the two buses do not provide an atomic cross-bus snapshot.

- Compare the last held guard against the failure. Ordinals are zero-based.
  `previous` applies only when `new` is false. Removed ordinals use the
  guard order. Reordering compares surviving identities. New tops come first.
- `claims` counts eligible application windows matching client or buffer size
  without a caption test. Each window counts once. Window dimensions describe
  the client area. `changed` compares the recorded flags and size.
- In `nodes`, parent zero means the top, other parent numbers are one-based
  indices into the flat node array. Depth runs from one through eight.
  Focus paths from the deciding scan get priority over breadth-first
  samples. `focus` can include deeper observations. For `popup_unlinked`,
  check whether a focused descendant is in a newly added top.
- Limits are 24 tops, 24 removed ordinals, 96 descendant samples (24 per
  top), four relation targets per node, 16 focus samples, 48 windows and
  48 KiB of JSON. The collector has a cooperative 350 ms budget inside the
  caller deadline. Treat truncated evidence as partial, including counts.
- The wrapped Chromium exception requires an editable browser UI field
  with autocomplete support, a unique controlled list, bidirectional parent
  links and an unfocused subtree. A reverse popup link alone cannot prove
  a wrapped completion. Only browser UI fields can tolerate disappearance of an
  unfocused, unmapped surface. Any editable descendant seen in the full
  scan disqualifies that surface, even if the final text matches.
  A new foreign tooltip still refuses with `popup_foreign_tooltip`.
