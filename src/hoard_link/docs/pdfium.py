"""PDFium from several threads. The library cannot run two calls at once, and ``pypdfium2`` lets go of the interpreter
during each one: two pages drawn at the same time (the miniatures of a list are enough) give «Failed to load page» or take
the whole app down with a segmentation fault.

    from .hoard_link.docs.pdfium import pdfium
    pdf = pdfium().PdfDocument(data)              # instead of ``import pypdfium2``; ImportError when it is not installed

The first call puts one lock around every function of the library, for the whole process: whoever imported ``pypdfium2`` by
themselves, a library included, goes through it from then on. Documents of different threads take turns call by call, so a
long file does not hold the others for long. One document is still for one thread at a time."""

from __future__ import annotations

import ctypes
import functools
import threading
from typing import Any

__all__ = ["pdfium"]

_turn = threading.RLock()                     # a callback of the library may call it again from the same thread
_ready = False


def _in_turn(function: Any) -> Any:
    def call(*args: Any) -> Any:
        with _turn:
            return function(*args)
    return functools.update_wrapper(call, function, assigned=("__name__", "__doc__"), updated=())


def pdfium() -> Any:
    """``pypdfium2``, safe to use from any thread."""
    global _ready
    import pypdfium2  # type: ignore
    if not _ready:
        with _turn:
            if not _ready:
                raw = pypdfium2.raw
                for name, value in list(vars(raw).items()):
                    if isinstance(value, ctypes._CFuncPtr) and name.startswith(("FPDF", "FORM", "FSDK")):   # type: ignore[attr-defined]
                        setattr(raw, name, _in_turn(value))
                _ready = True
    return pypdfium2
