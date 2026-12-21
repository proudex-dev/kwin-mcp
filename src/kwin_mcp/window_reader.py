"""Version 1 of the caption-free window snapshot stream. See docs/window-reader.md."""

from __future__ import annotations

import os
import subprocess
import sys

from kwin_mcp import geometry

PROTOCOL_VERSION = 1

_COMMAND = [sys.executable, "-I", "-m", "kwin_mcp._window_observer"]


def serve() -> int:
    """Run the v1 protocol over inherited stdin/stdout. EOF detaches."""
    env = dict(os.environ)
    drain_fd = env.pop("KWIN_MCP_READER_DRAIN_FD", "")
    pass_fds = (int(drain_fd),) if drain_fd else ()
    with geometry.script_owner(env) as owner:
        # Include the observer's scratch directory in crash cleanup too.
        env["TMPDIR"] = owner.root.name
        # Each process keeps the shared lock until its own cleanup is done.
        command = [*_COMMAND, "--remove-script-root"]
        with subprocess.Popen(command, env=env, pass_fds=pass_fds) as worker:
            watcher = owner.watch(worker.pid)
            status = worker.wait()
            watcher.join()
            return status


if __name__ == "__main__":
    sys.exit(serve())
