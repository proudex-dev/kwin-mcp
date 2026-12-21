"""Owned, one-shot KWin scripts for trusted local Python integrations."""

import os
import subprocess
import sys

from kwin_mcp import geometry
from kwin_mcp.deadline import valid_deadline

_WORKER = """
import sys
from kwin_mcp.geometry import run_kwin_script
sys.stdout.write(run_kwin_script(sys.stdin.read(), timeout=float(sys.argv[1])))
"""


def run_script(source: str, *, timeout: float) -> str:
    """Return the raw Report payload. A failure does not rule out a mutation."""
    if not valid_deadline(timeout):
        raise ValueError("Invalid script timeout")
    env = dict(os.environ)
    with geometry.script_owner(env):
        result = subprocess.run(
            [sys.executable, "-I", "-c", _WORKER, str(timeout)],
            input=source,
            env=env,
            capture_output=True,
            text=True,
            timeout=timeout,
            check=True,
        )
        return result.stdout
