# Read-only window stream (protocol v1)

`kwin_mcp.window_reader.PROTOCOL_VERSION` is the integer 1. Check it before
calling `serve()` with inherited stdin and stdout. Keep this value across
compatible package releases and change it for breaking protocol changes.
The original unmarked `1.0.0+proudex.1` build also implements v1.

Launch a dedicated process with the installed interpreter and
`-I -m kwin_mcp.window_reader`. The caller supplies the live session environment.
Send exactly `read\n` on stdin and consume one UTF-8 JSON line on stdout before
sending another request. The result is the structured `window_list(snapshot=true)`
object without `filter` or window captions. It contains `desktop_ids`,
`current_desktop_id`, `active_window_id` (nullable) and `windows`.
Close stdin and wait for exit to detach. Treat a missing or malformed reply as
failure and discard the stream. Unknown commands close the stream.

The worker connects as an observer and invokes the engine's session-gated
window list on its main thread. Its engine, GLib context, private script root
and per-call D-Bus reply names are independent of the MCP tool thread.
Each request runs one read-only script for all fields. Other clients can change
state between reads. A snapshot cannot authorize input. The tool thread still
checks the target at dispatch. The parent watches the worker by pidfd and
finishes orphan cleanup before exiting, including on worker failure. On
detach the worker removes its empty script root even if the parent has exited.
Callers that use a drain lock can pass its inherited shared-lock descriptor
as `KWIN_MCP_READER_DRAIN_FD`. Both processes keep it open through cleanup.
