"""Version 1 of the caption-free window snapshot stream. See docs/window-reader.md."""

from __future__ import annotations

import os
import subprocess
import sys

from kwin_mcp import geometry

_COMMAND = [sys.executable, "-I", "-m", "kwin_mcp._window_observer"]


def serve() -> int:
    """Run the v1 protocol over inherited stdin/stdout. EOF detaches."""
    env = dict(os.environ)
    with geometry.script_owner(env) as owner:
        # Include the observer's scratch directory in crash cleanup too.
        env["TMPDIR"] = owner.root.name
        with subprocess.Popen(_COMMAND, env=env) as worker:
            watcher = owner.watch(worker.pid)
            status = worker.wait()
            watcher.join()
            return status


if __name__ == "__main__":
    sys.exit(serve())
