"""Standard-library process launches with a hidden console on Windows."""

from __future__ import annotations

import asyncio
import subprocess
import sys
from typing import Any

IS_WINDOWS = sys.platform == "win32"
CREATE_NO_WINDOW = getattr(subprocess, "CREATE_NO_WINDOW", 0x08000000)
_INCOMPATIBLE_FLAGS = (getattr(subprocess, "DETACHED_PROCESS", 0x08)
                       | getattr(subprocess, "CREATE_NEW_CONSOLE", 0x10))


def _hide_console(options: dict[str, Any]) -> None:
    if IS_WINDOWS:
        # Windows ignores CREATE_NO_WINDOW when either incompatible flag is set.
        options["creationflags"] = (options.get("creationflags", 0) & ~_INCOMPATIBLE_FLAGS) | CREATE_NO_WINDOW


def run_hidden(*args: Any, **options: Any) -> subprocess.CompletedProcess:
    """Run with subprocess.run semantics and no Windows console window."""
    _hide_console(options)
    return subprocess.run(*args, **options)


def popen_hidden(*args: Any, **options: Any) -> subprocess.Popen:
    """Start with subprocess.Popen semantics and no Windows console window."""
    _hide_console(options)
    return subprocess.Popen(*args, **options)


async def create_subprocess_exec_hidden(*args: Any, **options: Any) -> asyncio.subprocess.Process:
    """Start an asyncio subprocess from an argument vector."""
    _hide_console(options)
    return await asyncio.create_subprocess_exec(*args, **options)


async def create_subprocess_shell_hidden(*args: Any, **options: Any) -> asyncio.subprocess.Process:
    """Start an asyncio subprocess through the platform's shell."""
    _hide_console(options)
    return await asyncio.create_subprocess_shell(*args, **options)


def is_native_runner(runner: Any) -> bool:
    """Recognize the default runner and callers still supplying the stdlib runner."""
    return runner is run_hidden or runner is subprocess.run


def standalone_launch_source(*, popen: bool = False) -> str:
    """Supply the same Windows flags to scripts that run without this package."""
    name, launcher = ("popen_hidden", "Popen") if popen else ("run_hidden", "run")
    # The machine writing the script can be on a different platform.
    return (
        "import os, subprocess\n"
        f"def {name}(*args, **options):\n"
        "    if os.name == 'nt':\n"
        "        options['creationflags'] = (options.get('creationflags', 0)"
        f" & ~{_INCOMPATIBLE_FLAGS}) | {CREATE_NO_WINDOW}\n"
        f"    return subprocess.{launcher}(*args, **options)\n"
    )
