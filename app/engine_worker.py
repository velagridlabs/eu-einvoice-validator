"""Run the official engine in one long-lived, killable worker process with a capped heap and a time budget (T-052).

Why a process: Saxon runs as a GraalVM native image. If its heap is exhausted it aborts the whole process, and if the
heap is not capped the kernel OOM-kills the container. Neither can be caught in Python, and neither depends on input
size alone: a schema-valid 1 MB invoice whose every line breaks many rules needs several times the memory of a valid
one. So the web process never loads Saxon. The worker may die; then only the document that exhausted it gets a
structured 413 (``XML-SIZE-03``), a fresh worker starts, and every other request is served normally.

* Heap cap: ``app.saxon_heap`` (``ENGINE_HEAP_MB``). Time budget per document: ``ENGINE_TIMEOUT_S``.
* The worker raises its own OOM score, so under memory pressure the kernel picks it and never the web process.
* Native crash dumps (register and heap contents) are discarded: they would flood the log and could hold invoice data.
"""

from __future__ import annotations

import ctypes
import gc
import logging
import os
import signal
import sys
import threading
import time
from typing import Any

from app import official, saxon_heap
from app.limits import ENGINE_HEAP_MB, ENGINE_TIMEOUT_S
from app.pdf_extract import mp_context, raise_own_oom_score

log = logging.getLogger(__name__)

START_TIMEOUT_S = 60.0
TRIM_AFTER_BYTES = 100_000


class EngineBudgetExceeded(Exception):
    """The document needed more memory or time than the worker may use. ``kind`` is "memory" or "time"."""

    def __init__(self, kind: str) -> None:
        super().__init__(kind)
        self.kind = kind


def _silence_native_stderr() -> None:
    """Keep Python's stderr, send what native code writes to file descriptor 2 to /dev/null."""
    sys.stderr = os.fdopen(os.dup(2), "w", buffering=1)
    devnull = os.open(os.devnull, os.O_WRONLY)
    os.dup2(devnull, 2)
    os.close(devnull)


def release_free_memory() -> None:
    """glibc keeps the pages of freed small blocks (libxml2 nodes); without this they pile up between documents."""
    gc.collect()
    try:
        ctypes.CDLL(None).malloc_trim(0)
    except (OSError, AttributeError):  # not glibc
        pass


def _worker_main(conn: Any, heap_mb: int) -> None:  # pragma: no cover - runs in a subprocess
    signal.signal(signal.SIGINT, signal.SIG_IGN)  # Ctrl-C goes to the web process, which ends this one
    raise_own_oom_score()
    _silence_native_stderr()
    saxon_heap.install(heap_mb)
    engine = official.OfficialEngine()
    engine.load()
    conn.send((engine.error, engine.load_ms, saxon_heap.applied()))
    while True:
        try:
            raw, family = conn.recv()
        except (EOFError, OSError):  # the web process is gone
            return
        conn.send(engine.validate_raw(raw, family))
        if len(raw) > TRIM_AFTER_BYTES:  # the answer is already out: hand the freed parse trees back to the OS
            release_free_memory()
        del raw


class WorkerEngine:
    """Same interface as ``official.OfficialEngine``; Saxon and the compiled schemas live in the worker."""

    def __init__(self, *, heap_mb: int = ENGINE_HEAP_MB, timeout_s: float = ENGINE_TIMEOUT_S) -> None:
        self.heap_mb = heap_mb
        self.timeout_s = timeout_s
        self.load_ms = 0.0
        self.heap_capped = False
        self.restarts = 0
        self._meta = official.OfficialEngine()
        self._lock = threading.RLock()
        self._proc: Any = None
        self._conn: Any = None
        self._ready = False
        self._error: str | None = None

    # ---------------------------------------------------------------- process lifecycle
    def _spawn(self) -> None:
        ctx = mp_context()  # the fork server is shared with the PDF sandbox
        self._conn, child = ctx.Pipe(duplex=True)
        self._proc = ctx.Process(target=_worker_main, args=(child, self.heap_mb), daemon=True, name="official-engine")
        self._proc.start()
        child.close()
        self._ready = False

    def _stop(self) -> int | None:
        """End the worker and return its exit code."""
        proc, conn = self._proc, self._conn
        self._proc = self._conn = None
        self._ready = False
        if conn is not None:
            conn.close()
        if proc is None:
            return None
        proc.join(1.0)
        if proc.is_alive():
            proc.kill()
            proc.join(5.0)
        return proc.exitcode

    def _ensure_ready(self) -> bool:
        """True once a worker answers. A worker that dies while loading is replaced once before giving up."""
        if self._ready and self._proc is not None and self._proc.is_alive():
            return True
        return self._start() or self._start()

    def _start(self) -> bool:
        if self._proc is None or not self._proc.is_alive():
            self._stop()
            self._spawn()
        try:
            if not self._conn.poll(START_TIMEOUT_S):
                raise TimeoutError(f"no answer within {START_TIMEOUT_S:g} s")
            self._error, self.load_ms, self.heap_capped = self._conn.recv()
        except (EOFError, OSError, TimeoutError) as exc:
            code = self._stop()
            self._error = f"engine worker did not start ({type(exc).__name__}, exit code {code})"
            log.error("%s", self._error)
            return False
        self._ready = self._error is None
        if self._ready:
            log.info("official engine worker ready in %.0f ms (heap cap: %s)", self.load_ms,
                     f"{self.heap_mb} MiB" if self.heap_capped else "none")
        else:  # the bundle itself does not load: end this worker, the next call tries again
            self._stop()
        return self._ready

    def close(self) -> None:
        with self._lock:
            self._stop()

    # ---------------------------------------------------------------- engine interface
    def load(self) -> bool:
        if self._ready:
            return True
        with self._lock:
            self._meta.load_catalogue()
            return self._ensure_ready()

    @property
    def available(self) -> bool:
        return self.load()

    @property
    def error(self) -> str | None:
        self.load()
        return self._error

    def isolation(self) -> dict[str, Any]:
        return {"mode": "process", "heap_cap_mb": self.heap_mb if self.heap_capped else None,
                "time_budget_s": self.timeout_s, "restarts": self.restarts}

    def catalogue(self) -> dict[str, dict[str, str]]:
        return self._meta.catalogue()

    def rule_ids(self) -> frozenset[str]:
        return self._meta.rule_ids()

    def rule_detail(self, rule_id: str) -> dict[str, Any] | None:
        return self._meta.rule_detail(rule_id)

    def validate_raw(self, raw: bytes, family: str) -> official.OfficialReport:
        """Validate in the worker. Raises EngineBudgetExceeded if this document exhausts the worker's budget."""
        with self._lock:
            for attempt in (1, 2):
                if not self.available or not self._ensure_ready():
                    return official.OfficialReport("unavailable", note=f"Official engine unavailable: {self.error}")
                started = time.monotonic()
                try:
                    self._conn.send((raw, family))
                    if not self._conn.poll(self.timeout_s):
                        self._proc.kill()
                        self._restart("time", started)
                        raise EngineBudgetExceeded("time")
                    return self._conn.recv()
                except (EOFError, OSError):
                    code = self._restart("memory", started)
                    # SIGKILL that we did not send is the kernel's OOM killer, which may have picked the worker because
                    # of someone else's memory: give this document one more chance on a fresh worker.
                    if code != -signal.SIGKILL or attempt == 2:
                        raise EngineBudgetExceeded("memory") from None
        raise AssertionError("unreachable")  # pragma: no cover

    def _restart(self, reason: str, started: float) -> int | None:
        code = self._stop()
        self.restarts += 1
        log.warning("official engine worker ended (%s budget, exit code %s) after %.1f s; starting a new one",
                    reason, code, time.monotonic() - started)
        self._spawn()  # loads in the background while this request is answered
        return code
