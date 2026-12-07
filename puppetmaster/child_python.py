"""Argv for a Puppetmaster Python child that cannot import from its cwd.

``python -m`` and ``python -c`` put the cwd first on ``sys.path``. A child
that runs in a user repository or a worker worktree then loads a repository
file such as ``json.py`` or a ``puppetmaster/`` folder in place of the real
module. ``-P`` and ``PYTHONSAFEPATH`` need Python 3.11, and the floor is 3.9.

``module_argv`` starts the module through ``-c`` code that first removes the
cwd entry, then puts the root of this ``puppetmaster`` package on the path
when the path does not hold it (a source checkout that is not installed).
A command that a person reads or copies can keep ``python -m``.

``host_module_args`` gives the start for a command that Puppetmaster writes
into a host configuration (an MCP entry or a hook command). The host starts
it with the user repository as cwd.
"""

from __future__ import annotations

import sys
from pathlib import Path
from typing import Sequence

PACKAGE_ROOT = str(Path(__file__).resolve().parents[1])

# ``-c`` sets sys.path[0] to "" (the cwd). The interpreter imports site and
# the startup modules before it adds that entry, so nothing before this line
# can come from the cwd.
DROP_CWD = "import sys; sys.path[:1] = [p for p in sys.path[:1] if p]"

_MODULE_START = (
    DROP_CWD + "; import os, runpy; root = sys.argv.pop(1); "
    "sys.path[0:0] = [] if any(os.path.realpath(p) == root for p in sys.path) else [root]; "
    "runpy.run_module(sys.argv.pop(1), run_name='__main__', alter_sys=True)"
)


def module_argv(module: str, *args: str, unbuffered: bool = False) -> list[str]:
    """Return argv that runs ``python -m <module> <args>`` without the cwd on the path."""
    flags = ["-u"] if unbuffered else []
    return [sys.executable, *flags, "-c", _MODULE_START, PACKAGE_ROOT, module, *args]


# A host command names the interpreter that has the package, so its start
# code adds no path entry. A path in a host file would go stale.
_HOST_START = (
    DROP_CWD + "; import runpy; "
    "runpy.run_module(sys.argv.pop(1), run_name='__main__', alter_sys=True)"
)


def host_module_args(module: str, *args: str) -> list[str]:
    """Args after the interpreter that run ``python -m <module> <args>`` without the cwd on the path."""
    return ["-c", _HOST_START, module, *args]


def is_legacy_host_args(args: Sequence[object]) -> bool:
    """True for the ``-m`` form that releases up to 1.53.1 wrote."""
    items = [str(item) for item in args]
    return len(items) >= 2 and items[0] == "-m"
