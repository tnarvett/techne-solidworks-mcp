"""Single-threaded COM execution for SolidWorks.

COM is single-threaded-apartment (STA) and thread-affine: every call must run on
the same thread that CoInitialized the apartment and connected to SolidWorks.
The MCP server runs on an asyncio event loop, and tool handlers may be scheduled
in ways that make "just call it inline" unsafe over time. So we pin ALL COM work
to one dedicated thread and have handlers submit callables to it.

This is how the kickoff principle "one COM session, single-threaded" is actively
enforced inside an async server -- it does not happen by itself.

The worker blocks on a queue (event-driven, no polling) and runs one job at a
time, which also serialises calls exactly as the stateful SolidWorks API wants.

Design constraints to be aware of:
- Non-pumping STA: the loop only blocks on the queue; it never calls
  PumpWaitingMessages. That is fine for a purely outbound, out-of-process client
  that registers NO COM event sinks (the current usage). Do not register event
  sinks on this thread without adding a message pump.
- No in-flight cancellation: a COM call cannot be force-aborted once started, so
  `call` enforces a timeout on the *await* (surfacing a readable error) but the
  worker thread itself stays on the blocked call until SolidWorks returns.
"""

import asyncio
import concurrent.futures
import queue
import threading
import time

import pythoncom

from . import win_diag
from .errors import SolidWorksError

# Most SolidWorks API calls finish in well under a second; a generous ceiling
# turns an unattended hang (e.g. an unsuppressed modal dialog) into a readable
# error instead of an infinite wait that wedges the whole server.
DEFAULT_CALL_TIMEOUT_S = 120.0


class ComWorker:
    """Runs submitted callables on one dedicated STA thread, one at a time."""

    _STOP = object()

    def __init__(self, call_timeout_s: float = DEFAULT_CALL_TIMEOUT_S) -> None:
        self._call_timeout_s = call_timeout_s
        self._queue: "queue.Queue" = queue.Queue()
        self._ready = threading.Event()
        self._shutting_down = False
        self._current = None  # (label, start time) of the job on the COM thread, None when idle
        self._thread = threading.Thread(target=self._run, name="solidworks-com", daemon=True)
        self._thread.start()
        self._ready.wait()  # block until the apartment is initialised

    def _run(self) -> None:
        pythoncom.CoInitialize()  # STA for this thread
        self._ready.set()
        try:
            while True:
                job = self._queue.get()
                if job is self._STOP:
                    break
                fn, fut, label = job
                if not fut.set_running_or_notify_cancel():
                    continue  # awaiter timed out / gave up before we started this job
                self._current = (label, time.time())
                try:
                    fut.set_result(fn())
                except BaseException as exc:  # noqa: BLE001 - relay to the caller
                    fut.set_exception(exc)
                finally:
                    self._current = None
        finally:
            pythoncom.CoUninitialize()

    def submit(self, fn, label: str | None = None) -> "concurrent.futures.Future":
        if self._shutting_down:
            raise SolidWorksError("The COM worker is shut down; no new operations are possible.")
        fut: "concurrent.futures.Future" = concurrent.futures.Future()
        self._queue.put((fn, fut, label))
        return fut

    def busy(self):
        """{'with': label, 'for_s': seconds} for the job on the COM thread now, or None when idle."""
        current = self._current
        if current is None:
            return None
        return {"with": current[0] or "a tool call", "for_s": round(time.time() - current[1], 1)}

    async def call(self, fn, label: str | None = None):
        """Submit `fn` to the COM thread and await its result, with a timeout.

        A COM call cannot be force-aborted, so a call that outlives the timeout
        keeps the COM thread and everything behind it waits. Two things follow:
        - on a timeout the error says what Windows shows (a real dialog, or a
          SolidWorks that is still working) instead of guessing a dialog;
        - while an earlier call has already outlived the timeout, a new call
          fails at once with what SolidWorks is busy with, rather than costing
          another full timeout each.
        The job, if not yet started, is skipped when dequeued.
        """
        stuck = self.busy()
        if stuck and stuck["for_s"] > self._call_timeout_s:
            raise SolidWorksError(
                f"SolidWorks is still busy with {stuck['with']}, started {stuck['for_s']:.0f}s ago; this call "
                f"was not sent. {win_diag.describe()} Poll get_status (it answers while SolidWorks is busy), "
                "or job_status for a background job.".replace("  ", " ")
            )
        fut = self.submit(fn, label)
        try:
            return await asyncio.wait_for(asyncio.wrap_future(fut), self._call_timeout_s)
        except asyncio.TimeoutError:
            stuck = self.busy()
            behind = ""
            if stuck and stuck["for_s"] > self._call_timeout_s + 1:  # an earlier call holds the COM thread
                behind = f" It waited behind {stuck['with']}, which started {stuck['for_s']:.0f}s ago."
            why = win_diag.describe() or ("A modal dialog may be open in SolidWorks, or it is still working "
                                          "(loading, rebuilding).")
            raise SolidWorksError(
                f"SolidWorks did not respond within {self._call_timeout_s:.0f}s.{behind} {why} "
                "The call was not cancelled and may still finish; later calls wait behind it. "
                "Restart the server only if get_status stays busy."
            )

    def shutdown(self) -> None:
        self._shutting_down = True
        self._queue.put(self._STOP)
        self._thread.join(timeout=5)
