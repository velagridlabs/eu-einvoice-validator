"""Load the small C shim that caps Saxon's heap (``app/native/saxon_heap.c``), before ``saxonche`` is imported.

Without it Saxon (a GraalVM native image) lets garbage fill up to 80 % of the container limit before collecting. The
production image compiles the shim and its build fails if the cap does not take effect. Where the shim is absent
(plain ``uvicorn`` on a developer machine) Saxon runs with its default heap.
"""

from __future__ import annotations

import ctypes
import importlib.util
import logging
import os
from pathlib import Path

log = logging.getLogger(__name__)

DEFAULT_SHIM = "/usr/local/lib/libsaxonheap.so"
_shim: ctypes.CDLL | None = None


def install(heap_mb: int) -> bool:
    """Route saxonche's isolate creation through the shim. Call before importing saxonche; True if installed."""
    global _shim
    path = os.getenv("SAXON_HEAP_SHIM") or DEFAULT_SHIM
    spec = importlib.util.find_spec("saxonche")
    if heap_mb <= 0 or not os.path.exists(path) or spec is None or not spec.origin:
        return False
    core = sorted((Path(spec.origin).parent / "saxonche.libs").glob("libsaxonc-core-he*"))
    if not core:
        log.warning("Saxon core library not found; heap cap not installed")
        return False
    shim = ctypes.CDLL(path, mode=ctypes.RTLD_GLOBAL)
    shim.saxon_heap_configure.argtypes = [ctypes.c_char_p, ctypes.c_size_t]
    if shim.saxon_heap_configure(os.fsencode(core[0]), heap_mb) != 0:
        return False
    _shim = shim
    return True


def applied() -> bool:
    """True once Saxon's isolate was really created with the cap."""
    return _shim is not None and bool(_shim.saxon_heap_applied())
