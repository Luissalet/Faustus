"""src/node_runtime.py: where Node.js is, and making it usable by child processes.

A machine without a system Node (a Spark, a portable install) can carry one
beside Faustus. Knowing the path of `npx` there is not enough: `npx` is a
script that starts with `#!/usr/bin/env node`, so the folder has to be on PATH
for the process that runs it. `ensure_on_path` adds it to this process, which
every child inherits.
"""
from __future__ import annotations

import logging
import os
import shutil
from typing import List, Optional

from src.constants import BASE_DIR

logger = logging.getLogger(__name__)


def candidates() -> List[str]:
    """Places a Node may live when it is not on PATH, best first."""
    exe = "node.exe" if os.name == "nt" else "node"
    beside = os.path.join(os.path.dirname(BASE_DIR.rstrip("/\\")), "node")
    home = os.path.expanduser("~")
    return [c for c in (
        os.environ.get("FAUSTUS_NODE", ""),
        os.path.join(beside, exe), os.path.join(beside, "bin", exe),     # installed next to Faustus
        os.path.join(home, "faustus-stack", "node", "bin", "node"),      # where the Hoard Hub puts it on a Spark
        r"C:\Program Files\nodejs\node.exe" if os.name == "nt" else "",
        os.path.join(home, ".local", "bin", "node"), "/usr/local/bin/node", "/usr/bin/node",
    ) if c]


def node_path() -> Optional[str]:
    return shutil.which("node") or next((c for c in candidates() if os.path.isfile(c)), None)


def tool_path(name: str) -> Optional[str]:
    """`npm` or `npx`: the one on PATH, or the one that came with Node."""
    shim = name + ".cmd" if os.name == "nt" else name
    found = shutil.which(name) or shutil.which(shim)
    if found:
        return found
    node = node_path()
    beside = os.path.join(os.path.dirname(node), shim) if node else ""
    return beside if beside and os.path.isfile(beside) else None


def ensure_on_path() -> Optional[str]:
    """The Node this process and its children will use, with its folder on
    PATH. None when there is none."""
    found = shutil.which("node")
    if found:
        return found
    node = node_path()
    if node:
        os.environ["PATH"] = os.pathsep.join(p for p in (os.environ.get("PATH", ""), os.path.dirname(node)) if p)
        logger.info("Node.js found at %s; its folder is now on PATH", node)
    return node
