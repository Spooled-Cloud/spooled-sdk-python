"""
Spooled Worker (synchronous)

Worker runtime for processing jobs from a queue.
"""

from __future__ import annotations

import asyncio
import atexit
import contextvars
import inspect
import logging
import math
import socket
import threading
import time
from collections import deque
from collections.abc import Callable, Coroutine
from dataclasses import dataclass
from functools import partial
from queue import Empty, SimpleQueue
from threading import Event
from typing import TYPE_CHECKING, Any

from spooled._version import __version__
from spooled.errors import ConflictError
from spooled.types.jobs import ClaimedJob, coerce_fail_error
from spooled.utils.acks import AckOperation, cannot_release
from spooled.utils.http import call_limits
from spooled.utils.threads import start_thread
from spooled.worker._common import (
    ACK_GRACE_SECONDS,
    MAX_HEARTBEAT_FRACTION,
    MIN_ANSWER_SECONDS,
    UNSTARTED_CLAIM_ERROR,
    Renewal,
    Settlement,
    Tries,
    WarningLog,
    claim_pause,
    describe_exception,
    is_coroutine_function,
    is_refused_result,
    is_routine,
    is_taken_away,
    running_for,
    to_json_result,
)
from spooled.worker.types import (
    ErrorEventData,
    JobClaimedEventData,
    JobCompletedEventData,
    JobContext,
    JobFailedEventData,
    JobHandler,
    JobLeaseLostEventData,
    JobStartedEventData,
    SpooledWorkerOptions,
    StartedEventData,
    StoppedEventData,
    WorkerEvent,
    WorkerState,
)

if TYPE_CHECKING:
    from spooled.client import SpooledClient
    from spooled.types.workers import RegisterWorkerResponse

logger = logging.getLogger(__name__)


def _run_coroutine(coroutine: Coroutine[Any, Any, Any]) -> None:
    """Run what an ``async def`` listener returned to its end.

    On the thread that called the listener, in an event loop of its own. When an
    event loop already runs there (``start()`` was called from async code), on
    another thread.
    """
    try:
        asyncio.get_running_loop()
    except RuntimeError:
        asyncio.run(coroutine)
        return

    errors: list[BaseException] = []

    def run() -> None:
        try:
            asyncio.run(coroutine)
        except BaseException as e:
            errors.append(e)

    thread = threading.Thread(target=contextvars.copy_context().run, args=(run,), daemon=True)
    start_thread(thread)
    thread.join()
    for error in errors:
        raise error


@dataclass(eq=False)
class ActiveJob:
    """One execution of a claimed job."""

    job: ClaimedJob
    started_at: float
    abort_event: Event
    heartbeat_timer: threading.Timer | None = None
    timeout_timer: threading.Timer | None = None
    # Set by whoever acks (complete/fail) first, under the worker lock, so a
    # handler returning at the same moment as a timeout never sends both.
    settled: bool = False
    # The SDK gave up on the handler (job timeout / shutdown timeout) and fails
    # the job from another thread. The handler's thread cannot be killed: it
    # keeps its concurrency slot until it returns.
    abandoned: bool = False
    # Set when the worker does not hold the job any more. The thread may still
    # be running, but this execution must not complete or fail the job: the
    # scheduler has already given it to someone else.
    lease_lost: bool = False
    # When the lease ends, on the clock of ``time.monotonic()``. Counted from
    # before the request that granted it, so never later than on the server.
    lease_until: float | None = None
    # Its thread has begun. Until then the job can still be given back.
    started: bool = False


class _Latch:
    """A flag to wait for that a signal handler may use, too.

    The handler runs on top of whatever its thread is doing, for example this very
    wait. So this must not be an ``Event``, whose lock the interrupted call may hold.
    """

    def __init__(self) -> None:
        self._is_set = False
        self._lock = threading.Lock()
        self._lock.acquire()

    def is_set(self) -> bool:
        return self._is_set

    def set(self) -> None:
        if not self._is_set:
            self._is_set = True
            self._lock.release()

    def wait(self, deadline: float = math.inf) -> bool:
        """Wait until ``deadline`` (a monotonic time).

        The short waits let a signal in that another thread received.
        """
        while not self._is_set:
            left = deadline - time.monotonic()
            if left <= 0:
                break
            if self._lock.acquire(timeout=min(left, 0.5)):
                self._lock.release()
        return self._is_set


class _Claim:
    """A claim on the wire, and then the jobs it brought."""

    def __init__(self, worker_id: str, run: _Latch) -> None:
        self.worker_id = worker_id
        # Which ``start()`` it belongs to (its ``_shutdown``).
        self.run = run
        self.sent_at = time.monotonic()
        self.jobs: deque[ClaimedJob] = deque()
        self.error: BaseException | None = None
        # Registered and announced, but its thread is not started yet.
        self.starting: ActiveJob | None = None
        # Its thread has begun. A worker that stops before that sends no claim.
        self.is_sent = False
        self.answered = _Latch()
        # Nobody waits for the answer any more.
        self.is_abandoned = False
        # The server cannot take these jobs back, so they are treated as before
        # it could: run while stop() still drains, failed after that.
        self.keeps_jobs = False


class SpooledWorker:
    """
    Spooled Worker (synchronous).

    Example:
        >>> from spooled import SpooledClient, SpooledWorker
        >>>
        >>> client = SpooledClient(api_key="sp_live_...")
        >>> worker = SpooledWorker(client, queue_name="my-queue", concurrency=10)
        >>>
        >>> @worker.process
        ... def handle_job(ctx):
        ...     print(f"Processing job {ctx.job_id}")
        ...     return {"success": True}
        >>>
        >>> worker.start()  # Blocks until stopped
    """

    def __init__(
        self,
        client: SpooledClient,
        queue_name: str,
        *,
        concurrency: int = 5,
        poll_interval: float = 1.0,
        lease_duration: int = 30,
        heartbeat_fraction: float = 0.5,
        shutdown_timeout: float = 30.0,
        hostname: str | None = None,
        worker_id: str | None = None,
        worker_type: str = "python",
        version: str = __version__,
        metadata: Any = None,
        auto_start: bool = False,
    ) -> None:
        """
        Initialize the worker.

        Args:
            client: SpooledClient instance
            queue_name: Name of the queue to process
            concurrency: Maximum number of concurrent jobs
            poll_interval: Seconds between polling for new jobs
            lease_duration: Job lease duration in seconds
            heartbeat_fraction: Fraction of lease to wait before heartbeat
            shutdown_timeout: Seconds to wait for jobs to complete on shutdown
            hostname: Worker hostname (auto-detected if not provided)
            worker_id: Stable worker id (1-128 chars, ``[A-Za-z0-9._-]``).
                Supplying one makes registration an upsert so a restarting
                worker reuses its row instead of leaving a stale one against
                the plan worker cap; omit it and the server mints a UUID
                per registration
            worker_type: Type identifier for this worker
            version: Version string for this worker
            metadata: Additional metadata to attach to worker
            auto_start: Start the worker in a background thread as soon as
                ``process()`` registers the handler. Register event listeners
                before that
        """
        self._client = client
        self._options = SpooledWorkerOptions(
            queue_name=queue_name,
            concurrency=concurrency,
            poll_interval=poll_interval,
            lease_duration=lease_duration,
            heartbeat_fraction=heartbeat_fraction,
            shutdown_timeout=shutdown_timeout,
            hostname=hostname or socket.gethostname(),
            worker_id=worker_id,
            worker_type=worker_type,
            version=version,
            metadata={} if metadata is None else metadata,
            auto_start=auto_start,
        )

        self._state: WorkerState = "idle"
        self._worker_id: str | None = None
        self._handler: JobHandler | None = None
        # Jobs this worker holds and has not settled with the server yet.
        self._active_jobs: dict[str, ActiveJob] = {}
        # Executions whose handler thread has not returned. Each takes a slot,
        # also after the SDK gave up on its job.
        self._busy: set[ActiveJob] = set()
        self._worker_heartbeat_timer: threading.Timer | None = None
        # Set by stop(). Every start() has its own, so that nothing of an earlier
        # run can go on in a later one.
        self._shutdown = _Latch()
        self._failed_claims = 0
        self._claim_pause = 0.0
        self._warnings = WarningLog(logger)
        # Jobs of a claim that is answered later than this have no lease left.
        self._claim_timeout = float(lease_duration)
        # Re-entrant: stop() is usually called from a signal handler on the same
        # thread that runs the poll loop, which may be inside a locked section.
        self._lock = threading.RLock()
        # Signalled whenever a job leaves ``_active_jobs`` so stop() can drain.
        self._idle = threading.Condition(self._lock)
        # Closed by stop() once the drain window is over. A claim that lands
        # after that is failed explicitly: deregister leaves a live lease in
        # ``processing``.
        self._intake_closed = False
        # Claims whose HTTP call has not returned. stop() waits for these so
        # the jobs join the drain instead of being dropped.
        self._poll_in_flight = 0
        self._poll_thread_id: int | None = None
        self._claim: _Claim | None = None
        self._worker_heartbeat_stop = Event()
        # Set when stop() has fully finished, so start() can wait for it.
        self._stopped_event = Event()
        # Set when stop() does not wait for acks any longer.
        self._ended = Event()
        # stop() was called while start() was still registering.
        self._stop_requested = False
        # stop() was called before the first start() had begun.
        self._stop_before_start = False
        # When the running stop() has to be done.
        self._stop_ends = math.inf
        self._start_thread_id: int | None = None
        self._stop_thread_id: int | None = None
        self._auto_thread: threading.Thread | None = None
        self._auto_error: BaseException | None = None

        # Event handlers
        self._event_handlers: dict[WorkerEvent, list[Callable[..., Any]]] = {}

        # Debug function from client
        config = client.get_config()
        self._debug = config.debug_fn

    @property
    def state(self) -> WorkerState:
        """Get current worker state."""
        return self._state

    @property
    def worker_id(self) -> str | None:
        """Get worker ID (available after start)."""
        return self._worker_id

    @property
    def active_job_count(self) -> int:
        """Get number of active jobs."""
        return len(self._active_jobs)

    @property
    def _abandoned_running(self) -> int:
        """Handlers that still run although their job is settled or given up."""
        with self._lock:
            return sum(1 for a in self._busy if self._active_jobs.get(a.job.id) is not a)

    def process(self, handler: JobHandler) -> JobHandler:
        """
        Register job handler (decorator).

        Example:
            >>> @worker.process
            ... def handle_job(ctx):
            ...     return {"result": "done"}

        The handler runs in a thread of its own. An ``async def`` function is
        refused with ``TypeError``: use :class:`AsyncSpooledWorker` for those.
        """
        if self._state not in ("idle", "error", "stopped"):
            raise RuntimeError("Cannot set handler after worker has started")
        if is_coroutine_function(handler):
            raise TypeError(
                "SpooledWorker cannot run an 'async def' handler; use AsyncSpooledWorker"
            )
        self._handler = handler
        if self._options.auto_start and self._auto_thread is None:
            self._auto_thread = threading.Thread(target=self._run_auto_start, name="spooled-worker")
            start_thread(self._auto_thread)
        return handler

    def _run_auto_start(self) -> None:
        try:
            self.start()
        except BaseException as e:
            self._auto_error = e
            raise

    def on(
        self, event: WorkerEvent, handler: Callable[..., Any] | None = None
    ) -> Callable[..., Any]:
        """
        Register event handler (decorator).

        A listener runs where the event happens and holds that up until it
        returns. An ``async def`` listener runs to its end there, in an event loop
        of its own, so it cannot use objects that are bound to another loop.

        Example:
            >>> @worker.on("job:completed")
            ... def on_completed(event):
            ...     print(f"Job {event.job_id} completed")
        """

        def decorator(fn: Callable[..., Any]) -> Callable[..., Any]:
            if event not in self._event_handlers:
                self._event_handlers[event] = []
            self._event_handlers[event].append(fn)
            return fn

        if handler is not None:
            decorator(handler)
            return handler
        return decorator

    def start(self) -> None:
        """Start the worker (blocking until it has fully stopped).

        ``KeyboardInterrupt`` (Ctrl+C without a SIGINT handler) and ``SystemExit``
        (``sys.exit()`` in a signal handler or a listener) run a graceful ``stop()``
        before they propagate, so the worker drains and deregisters.

        Raises when the worker cannot be registered. It can be started again
        after that, and after ``stop()``.
        """
        auto = self._auto_thread
        if auto is not None and auto is not threading.current_thread() and auto.is_alive():
            # auto_start got here first: this call only waits, like any start().
            auto.join()
            if self._auto_error is not None:
                raise self._auto_error
            return

        if not self._handler and self._state in ("idle", "error", "stopped"):
            raise RuntimeError("No job handler registered. Call process() first.")
        with self._lock:
            if self._state not in ("idle", "error", "stopped"):
                raise RuntimeError(f"Cannot start worker in state: {self._state}")
            self._stop_requested = False
            self._state = "starting"
            if self._stop_before_start:
                self._stop_before_start = False
                self._state = "stopped"
                self._stopped_event.set()
                return
            self._start_thread_id = threading.get_ident()
            self._stop_thread_id = None
        shutdown = self._shutdown = _Latch()
        stopped = self._stopped_event = Event()
        self._ended.clear()
        self._worker_heartbeat_stop.clear()
        self._intake_closed = False
        self._poll_in_flight = 0
        self._poll_thread_id = None
        self._claim = None
        self._failed_claims = 0

        if self._debug:
            self._debug(f"Starting worker for queue: {self._options.queue_name}", None)

        try:
            # Register with the API
            registration = self._register_apart()
            self._worker_id = registration.id

            if self._debug:
                self._debug(f"Worker registered: {self._worker_id}", None)

            # Start worker heartbeat
            self._schedule_worker_heartbeat(registration.heartbeat_interval_secs)

            # From here on the interpreter must not exit under running handlers:
            # their threads are daemons, so that a hung one cannot block the exit.
            atexit.register(self.stop)

            with self._lock:
                self._state = "running"
                stop_requested = self._stop_requested
            if stop_requested:
                self.stop()
                return

            self._emit(
                "started",
                StartedEventData(
                    worker_id=registration.id,
                    queue_name=self._options.queue_name,
                ),
            )

            # Poll loop (blocking)
            try:
                while self._state == "running" and not shutdown.is_set():
                    self._poll()
                    pause = self._claim_pause if self._failed_claims else 0.0
                    shutdown.wait(time.monotonic() + max(pause, self._options.poll_interval))
            except (KeyboardInterrupt, SystemExit) as e:
                # Ctrl+C with no SIGINT handler installed, or a handler that calls
                # sys.exit(): run the same graceful stop as a SIGTERM handler would
                # (drain, then deregister). The process is about to end, and the
                # threads of the handlers with it. The interrupt is then re-raised;
                # a second one during the drain exits at once. A failing stop() is
                # logged, not raised, so it cannot replace the interrupt.
                try:
                    self.stop()
                except Exception:
                    logger.exception("Graceful stop after %s failed", type(e).__name__)
                self._abandon_claim()
                raise

            # stop() may be running on another thread: hold start() until it has
            # drained and deregistered, so callers can safely close the client
            # as soon as start() returns.
            if self.state == "stopping":
                stopped.wait()

        except BaseException as e:
            is_current = self._shutdown is shutdown  # start() may have been called again
            if is_current and (isinstance(e, Exception) or self._state == "starting"):
                self._state = "error"
                self._worker_heartbeat_stop.set()
            if isinstance(e, Exception):
                self._emit("error", ErrorEventData(error=e))
            raise
        finally:
            if self._shutdown is shutdown:
                atexit.unregister(self.stop)
                self._start_thread_id = None
            # Also when start() failed: a stop() may be waiting for it.
            stopped.set()

    def _register_apart(self) -> RegisterWorkerResponse:
        """Register, from another thread for the same reason as in ``_poll``."""
        answered = _Latch()
        answer: list[RegisterWorkerResponse] = []
        errors: list[BaseException] = []

        def register() -> None:
            running_for.set(self)  # a stop() from in here must not wait for this answer
            try:
                answer.append(self._register(self._options.worker_id))
            except BaseException as e:
                errors.append(e)
            finally:
                answered.set()

        try:
            self._run_in_thread(contextvars.copy_context().run, register)
            answered.wait()
        except BaseException:
            # The server registers the worker all the same, and would list it as healthy.
            answered.wait(time.monotonic() + MIN_ANSWER_SECONDS)
            for registration in answer:
                self._deregister(registration.id)
            raise
        for error in errors:
            raise error
        return answer[0]

    def _register(self, worker_id: str | None) -> RegisterWorkerResponse:
        return self._client.workers.register(
            {
                "queue_name": self._options.queue_name,
                "hostname": self._options.hostname,
                # Dropped when None, so the server mints a UUID instead.
                "worker_id": worker_id,
                "worker_type": self._options.worker_type,
                "max_concurrency": self._options.concurrency,
                "metadata": self._options.metadata,
                "version": self._options.version,
            }
        )

    def stop(self) -> None:
        """Stop the worker gracefully.

        Stops claiming new jobs, then lets running handlers finish for up to
        ``shutdown_timeout`` seconds: a handler that returns (or raises) in that
        window is still acked with ``complete`` (or ``fail``) and its job heartbeat
        keeps the lease alive. Only handlers still running after the timeout are
        signalled through ``ctx.signal`` and failed with "Worker shutdown timeout".
        A claim already on the wire is waited for. Jobs that are claimed but whose
        handler has not begun are not started but given back (``release``), so
        that another worker gets them at once and no retry is counted. With a
        backend before 0.1.134 they run like the others, or are failed when the
        claim is answered after the drain. The worker deregisters last.

        Called before the first ``start()`` has begun (a signal that comes early),
        it makes that ``start()`` return without registering. Called while
        ``start()`` is still registering, it makes the worker stop
        as soon as that is done. Called from a job handler, or from an event
        listener on a thread that serves a job, it returns at once, because the
        drain waits for that very job. A second call waits for the first one.
        """
        me = threading.get_ident()
        from_handler = running_for.get() is self
        with self._lock:
            state = self._state
            if state == "starting":
                self._stop_requested = True
            elif state == "running":
                self._state = "stopping"
                self._stop_thread_id = None if from_handler else me
                self._stop_ends = (
                    time.monotonic() + self._options.shutdown_timeout + ACK_GRACE_SECONDS
                )
            elif state != "stopping":
                if state == "idle":
                    self._stop_before_start = True
                return
            # These threads are needed to finish the stop; they must not wait for it.
            may_wait = not from_handler and me not in (
                self._start_thread_id,
                self._stop_thread_id,
                self._poll_thread_id,
            )

        if state != "running":
            if may_wait:
                self._stopped_event.wait(self._options.shutdown_timeout + ACK_GRACE_SECONDS)
            return
        self._shutdown.set()
        if from_handler:
            start_thread(threading.Thread(target=self._drain, name="spooled-worker-stop"))
        else:
            self._drain()

    def _drain(self) -> None:
        """The work of ``stop()``: finish what is running, then deregister."""
        with self._lock:
            self._stop_thread_id = threading.get_ident()
        # The in-flight claim counts against the shutdown budget: once it
        # returns, only the time still left is available for its handlers.
        deadline = time.monotonic() + self._options.shutdown_timeout

        try:
            if self._debug:
                self._debug("Stopping worker...", None)

            # A claim already on the wire still returns jobs this worker now
            # holds leases for. Wait for it so those jobs join the drain below.
            self._wait_for_inflight_poll(deadline)

            # Drain: job heartbeats and the worker heartbeat keep running so the
            # leases stay valid while handlers finish. Handlers are not signalled
            # yet -- aborting them first is what used to throw their results away.
            if self._active_jobs and self._debug:
                self._debug(
                    f"Waiting for {len(self._active_jobs)} active jobs to complete...",
                    None,
                )
            self._wait_for_idle(deadline, close_intake=True)

            # Whatever is still running outlived the shutdown timeout. Side by
            # side: each of these calls may wait for a server that is slow.
            for active in list(self._active_jobs.values()):
                if self._debug:
                    self._debug(f"Force-failing job {active.job.id} due to shutdown timeout", None)
                self._run_in_thread(self._abandon_job, active, "Worker shutdown timeout")
            # An ack that was already in flight when the timeout hit is left to finish.
            self._wait_for_idle(time.monotonic() + ACK_GRACE_SECONDS)
            self._ended.set()

            # Stop worker heartbeat
            self._worker_heartbeat_stop.set()
            if self._worker_heartbeat_timer:
                self._worker_heartbeat_timer.cancel()
                self._worker_heartbeat_timer = None

            # Deregister last. A live lease is left in place, so every claimed
            # job has already been completed or failed above.
            if self._worker_id:
                self._deregister(self._worker_id)

            self._state = "stopped"
            self._emit(
                "stopped",
                StoppedEventData(
                    worker_id=self._worker_id or "",
                    reason="graceful",
                ),
            )
            self._worker_id = None
        finally:
            self._stopped_event.set()

    def _deregister(self, worker_id: str) -> None:
        try:
            # A server that does not answer must not hold stop() up.
            with call_limits(timeout=MIN_ANSWER_SECONDS, skip_retry=True):
                self._client.workers.deregister(worker_id)
            if self._debug:
                self._debug("Worker deregistered", None)
        except Exception as e:
            self._warnings.warn("Could not deregister the worker", e)
            if self._debug:
                self._debug(f"Failed to deregister worker: {e}", None)

    def _run_in_thread(self, target: Callable[..., Any], *args: Any) -> None:
        """Run ``target`` beside this thread, or in it when no thread can be started."""
        try:
            start_thread(threading.Thread(target=target, args=args, daemon=True))
        except RuntimeError:  # out of threads, or the interpreter is exiting
            target(*args)

    def _wait_for_idle(self, deadline: float, *, close_intake: bool = False) -> None:
        """Block until no job is active or ``deadline`` (a monotonic time) passes.

        ``close_intake`` also closes the intake in the same locked step that
        observes the end of the wait, so a poll cannot register a job after
        stop() decided nothing is left to drain. The jobs of a claim that still
        returns are given back.
        """
        with self._idle:
            while self._active_jobs:
                remaining = deadline - time.monotonic()
                if remaining <= 0:
                    break
                self._idle.wait(remaining)
            if close_intake:
                self._intake_closed = True

    def _wait_for_inflight_poll(self, deadline: float) -> None:
        """Block until a claim that is already on the wire has registered its jobs.

        On the thread that polls (``stop()`` runs in a signal handler or in a
        listener there) nobody else can start the jobs, so this does it.

        The wait ends at ``deadline`` (a monotonic time): a claim call that
        hangs or retries must not hold shutdown past its budget. Jobs it
        returns later are given back (closed intake).
        """
        if self._poll_thread_id == threading.get_ident():
            claim = self._claim
            # An unsent one is not waited for: the signal may have come while this
            # thread starts the other, which cannot begin before stop() returns.
            if claim is not None and claim.is_sent and claim.answered.wait(deadline):
                self._start_claimed(claim)
            return
        with self._idle:
            while self._poll_in_flight:
                remaining = deadline - time.monotonic()
                if remaining <= 0:
                    return
                self._idle.wait(remaining)

    def _poll(self) -> None:
        """Poll for and claim jobs."""
        # The state check and the in-flight counter share the lock so stop()
        # cannot pass the "nothing in flight" check and then lose a claim that
        # starts immediately after.
        with self._lock:
            if self._state != "running" or not self._worker_id:
                return
            # Handlers abandoned after a timeout still occupy a thread.
            available_slots = self._options.concurrency - len(self._busy)
            if available_slots <= 0:
                return
            self._poll_in_flight += 1
            self._poll_thread_id = threading.get_ident()
            claim = self._claim = _Claim(self._worker_id, self._shutdown)

        # Signal handlers run on this thread. They may call stop(), which needs the
        # answer, or raise, which would cut the connection: the server hands the jobs
        # out all the same. So the request is made on another thread.
        self._run_in_thread(
            contextvars.copy_context().run, self._send_claim, claim, available_slots
        )
        claim.answered.wait()
        self._start_claimed(claim)

    def _send_claim(self, claim: _Claim, limit: int) -> None:
        running_for.set(self)  # a stop() from in here must not wait for this answer
        with self._lock:
            claim.is_sent = self._state == "running" and claim.run is self._shutdown
        try:
            if claim.is_sent:
                claim.jobs.extend(self._ask_for_jobs(claim.worker_id, limit))
                if claim.run is self._shutdown:
                    self._failed_claims = 0
        except BaseException as e:
            claim.error = e
        with self._lock:
            claim.answered.set()
            is_abandoned = claim.is_abandoned
        if is_abandoned:
            self._start_claimed(claim)

    def _ask_for_jobs(self, worker_id: str, limit: int) -> list[ClaimedJob]:
        # The poll loop is the retry: waiting inside the call would keep
        # stop() waiting too.
        with call_limits(timeout=self._claim_timeout, skip_retry=True):
            result = self._client.jobs.claim(
                {
                    "queue_name": self._options.queue_name,
                    "worker_id": worker_id,
                    "limit": limit,
                    "lease_duration_secs": self._options.lease_duration,
                }
            )
        return result.jobs

    def _abandon_claim(self) -> None:
        """After an interrupt nobody waits for a claim that ``stop()`` could not wait for.

        The intake is closed, so whoever sees its answer gives the jobs back.
        """
        claim = self._claim
        if claim is None:
            return
        with self._lock:
            claim.is_abandoned = True
            is_answered = claim.answered.is_set()
        if is_answered:
            self._start_claimed(claim)

    def _start_claimed(self, claim: _Claim) -> None:
        """Start the jobs of an answered claim.

        A listener or a signal handler that calls ``stop()`` in the middle of this
        comes here a second time, and starts what is left before it drains.
        """
        error, claim.error = claim.error, None
        if isinstance(error, Exception) and claim.run is self._shutdown:
            self._failed_claims += 1
            self._claim_pause = claim_pause(error, self._failed_claims, self._options.poll_interval)
            if not is_routine(error, self._failed_claims):
                self._report("Claiming jobs failed", error)
        while claim.jobs or claim.starting:
            if claim.jobs and not claim.keeps_jobs and claim.run.is_set():
                jobs = list(claim.jobs)
                claim.jobs.clear()
                claim.jobs.extend(self._release_jobs(jobs, claim.worker_id))
                claim.keeps_jobs = bool(claim.jobs)  # then the server cannot
                continue
            active = claim.starting
            if active is None:
                active = self._register_job(claim.jobs.popleft(), claim)
                if active is None:
                    continue
                claim.starting = active
                self._emit(
                    "job:claimed",
                    JobClaimedEventData(job_id=active.job.id, queue_name=active.job.queue_name),
                )
                if claim.starting is not active:
                    continue
            claim.starting = None
            # A listener of job:claimed may have called stop().
            if claim.run.is_set() and not claim.keeps_jobs and self._release_unstarted(active):
                continue
            self._start_job(active)
        with self._lock:
            if self._claim is claim:
                self._claim = None
                self._poll_in_flight -= 1
                self._poll_thread_id = None
                self._idle.notify_all()
        if error is not None and not isinstance(error, Exception):
            raise error

    def _release_jobs(self, jobs: list[ClaimedJob], worker_id: str) -> list[ClaimedJob]:
        """Give back jobs that a stop keeps from starting, side by side.

        One try each, within the time the stop has left. Returns those the server
        cannot take back. Of the others none may be run here: it was given back,
        is not held any more, or nobody knows, and then its lease ends by itself.
        """
        left = self._stop_ends - time.monotonic()
        if left <= 0:  # stop() has returned: nothing waits for this any more
            left = MIN_ANSWER_SECONDS
        deadline = time.monotonic() + left
        kept: list[ClaimedJob] = []

        def release(job: ClaimedJob, lease_id: str, done: _Latch) -> None:
            running_for.set(self)  # a stop() from in here must not wait for this answer
            try:
                with call_limits(timeout=left, skip_retry=True):
                    self._client.jobs.release(
                        job.id, {"worker_id": worker_id, "lease_id": lease_id}
                    )
            except Exception as e:
                if cannot_release(e):
                    kept.append(job)
                elif self._debug:
                    self._debug(f"Could not give job {job.id} back: {e}", None)
            finally:
                done.set()

        answered: list[_Latch] = []
        for job in jobs:
            if job.lease_id is None:  # a server this old cannot take it back
                kept.append(job)
                continue
            done = _Latch()
            answered.append(done)
            self._run_in_thread(contextvars.copy_context().run, release, job, job.lease_id, done)
        for done in answered:
            done.wait(deadline)
        return list(kept)

    def _release_unstarted(self, active: ActiveJob) -> bool:
        """Give back a job that was taken in; False if the server cannot do that."""
        worker_id = self._claim_settlement(active)
        if worker_id is None:
            return True  # lost, or settled by somebody else: not to be started
        if self._release_jobs([active.job], worker_id):
            active.settled = False
            return False
        self._forget_job(active)
        with self._lock:
            self._busy.discard(active)
        return True

    def _report(self, what: str, error: Exception) -> None:
        """Tell the application about a problem that is not a job's failure."""
        if self._debug:
            self._debug(f"{what}: {error}", None)
        self._warnings.warn(what, error)
        self._emit("error", ErrorEventData(error=error))

    def _register_job(self, job: ClaimedJob, claim: _Claim) -> ActiveJob | None:
        """Take a claimed job in, or give it back when the worker has stopped."""
        active = ActiveJob(
            job=job,
            started_at=time.time(),
            abort_event=Event(),
            lease_until=claim.sent_at + self._options.lease_duration,
        )

        replaced: ActiveJob | None = None
        with self._lock:
            is_late = self._intake_closed or claim.run is not self._shutdown
            if not is_late:
                replaced = self._active_jobs.get(job.id)
                self._active_jobs[job.id] = active
                self._busy.add(active)

        if is_late:
            # stop() already ended its drain (and start() may have been called
            # again). The lease is live, and deregister will not put the job back.
            if self._debug:
                self._debug(f"Not starting job {job.id}: worker is stopping", None)
            self._give_back(job, claim.worker_id)
            return None
        if replaced is not None:
            # The server handed the job out again, so the older run lost its lease.
            self._lose_lease(
                replaced,
                ConflictError(f"Job {job.id} was claimed again", code="LEASE_EXPIRED"),
                "claim",
            )
        return active

    def _start_job(self, active: ActiveJob) -> None:
        """Start the heartbeat and the handler of a registered job."""
        fraction = min(self._options.heartbeat_fraction, MAX_HEARTBEAT_FRACTION)
        try:
            self._schedule_job_heartbeat(active, self._options.lease_duration * fraction)
        finally:
            # Also when a signal handler raised in there: stop() waits for the job, and
            # without a thread it would never end.
            self._start_handler(active)

    def _start_handler(self, active: ActiveJob) -> None:
        # A thread per job: there are never more than ``concurrency``, and unlike
        # those of a pool they do not keep the process alive when they hang.
        try:
            start_thread(
                threading.Thread(
                    target=self._execute_handler,
                    args=(active,),
                    name=f"spooled-job-{active.job.id}",
                    daemon=True,
                )
            )
        except RuntimeError as e:  # out of threads, or the interpreter is exiting
            self._report(f"Could not start job {active.job.id}", e)
            self._abandon_job(active, UNSTARTED_CLAIM_ERROR)
            self._cleanup_job(active)

    def _execute_handler(self, active: ActiveJob) -> None:
        """Execute job handler."""
        job = active.job
        # This thread belongs to the job, listeners it calls included.
        running_for.set(self)
        with self._lock:
            # Given back just now, because stop() did not wait any longer, or lost.
            if active.settled or active.lease_lost:
                self._cleanup_job(active)
                return
            active.started = True

        try:
            self._emit(
                "job:started",
                JobStartedEventData(
                    job_id=job.id,
                    queue_name=job.queue_name,
                ),
            )

            context = JobContext(
                job_id=job.id,
                queue_name=job.queue_name,
                payload=job.payload,
                retry_count=job.retry_count,
                max_retries=job.max_retries,
                signal=active.abort_event,
            )

            try:
                self._start_job_timeout(active)
                result = self._handler(context)  # type: ignore[misc]
                if inspect.isawaitable(result):
                    if inspect.iscoroutine(result):
                        result.close()
                    raise TypeError(
                        "The handler returned a coroutine; use AsyncSpooledWorker for async handlers"
                    )
            except BaseException as e:
                # The handler threw: always report it, even when stop() was requested
                # meanwhile (the abort signal is only a hint to stop early). A
                # SystemExit ends only this thread, so it is a failure like others.
                logger.error("Job %s failed in its handler", job.id, exc_info=e)
                self._fail_job(active, describe_exception(e))
            else:
                # Likewise a handler that returned must be completed, never dropped.
                self._complete_job(active, result)
        finally:
            self._cleanup_job(active)

    def _start_job_timeout(self, active: ActiveJob) -> None:
        """Arm the per-job ``timeout_seconds`` once the handler starts running."""
        seconds = active.job.timeout_seconds
        if not seconds or seconds <= 0:
            return
        timer = threading.Timer(seconds, self._on_job_timeout, args=(active,))
        timer.daemon = True
        with self._lock:
            if active.settled:
                return
            active.timeout_timer = timer
        start_thread(timer)

    def _on_job_timeout(self, active: ActiveJob) -> None:
        """The handler ran past the job's ``timeout_seconds``: stop extending its lease."""
        running_for.set(self)  # as in _send_job_heartbeat
        if self._debug:
            self._debug(
                f"Job {active.job.id} exceeded its {active.job.timeout_seconds}s timeout", None
            )
        self._abandon_job(active, "Job timeout exceeded")

    def _abandon_job(self, active: ActiveJob, reason: str) -> None:
        """Give up on a handler that is still running and fail its job.

        A thread cannot be killed, so ``ctx.signal`` is set (handlers that watch
        it stop early) and the handler's eventual return value is dropped: the
        job is failed here and no longer owned by this execution. The slot stays
        taken until the thread really returns.
        """
        with self._lock:
            worker_id = self._claim_settlement(active)
            # Before the signal: the handler may return while ``fail`` is on the
            # wire, and must find out then that the job is not its own any more.
            active.abandoned = worker_id is not None
            never_ran = not active.started
        active.abort_event.set()
        if worker_id is None:
            return  # the handler already returned; its own ack is in flight
        try:
            if never_ran:
                # Only a stop gives it back: a thread that cannot be started would
                # otherwise claim the same job over and over.
                if not self._shutdown.is_set() or self._release_jobs([active.job], worker_id):
                    self._send_fail(active, worker_id, UNSTARTED_CLAIM_ERROR, never_ran=True)
            else:
                self._send_fail(active, worker_id, reason)
        finally:
            self._forget_job(active)

    def _give_back(self, job: ClaimedJob, worker_id: str) -> None:
        """Return a claimed job that was never taken in."""
        error_message = coerce_fail_error(UNSTARTED_CLAIM_ERROR)
        params: dict[str, Any] = {"worker_id": worker_id, "error": error_message}
        if job.lease_id is not None:
            params["lease_id"] = job.lease_id
        try:
            self._client.jobs.fail(job.id, params)
        except Exception as e:
            self._report(f"Could not give job {job.id} back", e)
            return
        self._emit_failed(job, error_message, will_retry=self._revive(job))

    def _revive(self, job: ClaimedJob) -> bool:
        """After the ``fail`` of a job that never ran: whether it will run again.

        The API has no call that only gives a job back. ``fail`` reschedules one
        that has retries left and dead-letters any other; a retry fetches it back.
        """
        if job.retry_count < job.max_retries:
            return True
        try:
            self._client.jobs.retry(job.id)
        except Exception as e:
            self._report(f"Could not fetch job {job.id} back from the dead letter queue", e)
            return False
        return True

    def _emit_failed(self, job: ClaimedJob, error_message: str, *, will_retry: bool) -> None:
        self._emit(
            "job:failed",
            JobFailedEventData(
                job_id=job.id,
                queue_name=job.queue_name,
                error=error_message,
                will_retry=will_retry,
            ),
        )

    def _claim_settlement(self, active: ActiveJob) -> str | None:
        """Atomically take the right to ack ``active``; returns the worker id or None.

        Only the execution that still owns its job slot may ack, and only once:
        a late return from an abandoned handler, or a duplicate execution that a
        newer claim replaced, gets None and sends nothing.
        """
        with self._lock:
            worker_id = self._worker_id
            # A lost lease must not be acked: complete/fail with the stale
            # lease_id 409s, and the payload may already be running elsewhere.
            if (
                active.lease_lost
                or active.settled
                or self._active_jobs.get(active.job.id) is not active
            ):
                return None
            if not worker_id:
                return None
            active.settled = True
            return worker_id

    def _lease_left(self, active: ActiveJob) -> float:
        """Seconds until the lease ends as far as this worker knows."""
        if active.lease_until is None:
            active.lease_until = time.monotonic() + self._options.lease_duration
        return active.lease_until - time.monotonic()

    def _deliver(self, tries: Tries, call: Callable[..., Any], *args: Any) -> float | None:
        """Send a heartbeat or an ack until it is answered, on threads of their own.

        Returns when the request was sent that got through, or None: then
        ``tries.error`` says why none did.
        """
        answers: SimpleQueue[tuple[float, Exception | None]] = SimpleQueue()

        def send(sent_at: float) -> None:
            error: Exception | None = None
            try:
                with call_limits(timeout=math.inf, skip_retry=True):
                    call(*args)
            except Exception as e:
                error = e
            except BaseException as e:
                error = RuntimeError(describe_exception(e))
            answers.put((sent_at, error))

        while True:
            if tries.is_due():
                self._run_in_thread(contextvars.copy_context().run, send, tries.sent_at)
            wait = tries.wait()
            if wait is None:
                return None
            try:
                sent_at, error = answers.get(timeout=wait)
            except Empty:
                continue
            if error is None:
                return sent_at
            if not tries.failed(error):
                return None

    def _settle(
        self,
        active: ActiveJob,
        operation: AckOperation,
        params: dict[str, Any],
    ) -> Exception | None:
        """Report the end of a job for as long as its lease may last.

        The job's heartbeat goes on meanwhile. Returns None once the server has
        recorded it, or the error that ended the tries; when that is a lost lease,
        ``active.lease_lost`` is set.
        """
        job = active.job
        if job.lease_id is not None:
            params["lease_id"] = job.lease_id

        def on_error(error: Exception) -> None:
            if self._debug:
                self._debug(f"Try to {operation} job {job.id} failed: {error}", None)

        lease = self._options.lease_duration
        tries = Settlement(active, lease, operation, self._ended.is_set, on_error)
        send = getattr(self._client.jobs, operation)
        if self._deliver(tries, send, job.id, params) is not None or tries.is_proven():
            return None
        error = tries.error
        if error is not None and is_taken_away(error):
            self._lose_lease(active, error, operation)
        return error

    def _complete_job(self, active: ActiveJob, result: dict[str, Any] | None) -> bool:
        """Complete an active execution only while it still owns the job slot."""
        job = active.job
        worker_id = self._claim_settlement(active)
        if worker_id is None:
            return False
        try:
            plain = to_json_result(result)
        except Exception as e:
            # Unreported, the job would run again to the same end until its
            # retries are used up, and nobody would learn why.
            reason = f"The job result cannot be written as JSON: {describe_exception(e)}"
            logger.error("Job %s: %s", job.id, reason)
            self._send_fail(active, worker_id, reason)
            return False
        error = self._settle(active, "complete", {"worker_id": worker_id, "result": plain})
        if error is None:
            self._emit(
                "job:completed",
                JobCompletedEventData(
                    job_id=job.id,
                    queue_name=job.queue_name,
                    result=result,
                ),
            )
            return True
        if active.lease_lost:
            return False
        self._report(f"Could not complete job {job.id}", error)
        if is_refused_result(error):
            self._send_fail(
                active,
                worker_id,
                f"The server did not accept the job result: {describe_exception(error)}",
            )
        return False

    def _fail_job(self, active: ActiveJob, error_message: str) -> bool:
        """Fail an active execution only while it still owns the job slot."""
        worker_id = self._claim_settlement(active)
        if worker_id is None:
            return False
        return self._send_fail(active, worker_id, error_message)

    def _send_fail(
        self, active: ActiveJob, worker_id: str, error_message: str, *, never_ran: bool = False
    ) -> bool:
        """Send ``fail`` for an execution whose settlement was already claimed."""
        # The API needs a text. Without one the job would stay processing until
        # its lease expired.
        error_message = coerce_fail_error(error_message)
        error = self._settle(active, "fail", {"worker_id": worker_id, "error": error_message})
        if error is None:
            job = active.job
            will_retry = self._revive(job) if never_ran else job.retry_count < job.max_retries
            self._emit_failed(job, error_message, will_retry=will_retry)
            return True
        if not active.lease_lost:
            self._report(f"Could not fail job {active.job.id}", error)
        return False

    def _forget_job(self, active: ActiveJob) -> None:
        """The job is settled with the server, or lost: stop its timers."""
        with self._lock:
            if self._active_jobs.get(active.job.id) is active:
                del self._active_jobs[active.job.id]
            if active.heartbeat_timer:
                active.heartbeat_timer.cancel()
            if active.timeout_timer:
                active.timeout_timer.cancel()
            self._idle.notify_all()

    def _cleanup_job(self, active: ActiveJob) -> None:
        """The handler's thread is done with this exact execution."""
        with self._lock:
            self._busy.discard(active)
            # The thread that gave up on the handler forgets the job, once its
            # ``fail`` is through: stop() must not deregister before that.
            if not active.abandoned:
                self._forget_job(active)

    def _lose_lease(self, active: ActiveJob, error: Exception, operation: str) -> None:
        """Stop this execution: another worker may have the job already.

        A thread cannot be killed, so ``ctx.signal`` is set (handlers that
        watch it stop early) and further heartbeats are cancelled. The handler's
        eventual return value is dropped.
        """
        with self._lock:
            if active.lease_lost:
                return
            active.lease_lost = True
            if active.heartbeat_timer is not None:
                active.heartbeat_timer.cancel()
                active.heartbeat_timer = None
            if active.timeout_timer is not None:
                active.timeout_timer.cancel()
                active.timeout_timer = None
        active.abort_event.set()
        self._warnings.warn(f"Lost the lease of job {active.job.id}", error)
        if self._debug:
            self._debug(f"Lost lease for job {active.job.id} during {operation}: {error}", None)
        self._emit(
            "job:lease_lost",
            JobLeaseLostEventData(
                job_id=active.job.id,
                queue_name=active.job.queue_name,
                lease_id=active.job.lease_id,
                operation=operation,
                error=error,
            ),
        )

    def _schedule_job_heartbeat(
        self, active: ActiveJob, interval: float, delay: float | None = None
    ) -> None:
        """Renew the lease after ``delay``, then every ``interval`` seconds.

        Without a delay the first interval counts from the claim, as the lease does:
        the answer to the claim may have taken a while. The heartbeats are bound to
        one immutable execution.
        """
        left = self._lease_left(active)
        if delay is None:
            delay = max(0.0, left - self._options.lease_duration + interval)
        timer = threading.Timer(delay, partial(self._send_job_heartbeat, active, interval))
        timer.daemon = True
        with self._lock:
            if active.lease_lost or self._active_jobs.get(active.job.id) is not active:
                return
            active.heartbeat_timer = timer
            try:
                start_thread(timer)
            except RuntimeError as e:  # out of threads, or the interpreter is exiting
                self._warnings.warn("Could not schedule a job heartbeat", e)

    def _send_job_heartbeat(self, active: ActiveJob, interval: float) -> None:
        running_for.set(self)  # a stop() from a listener must not hold the renewals up
        job = active.job
        lease = self._options.lease_duration
        with self._lock:
            worker_id = self._worker_id
            if active.lease_lost or self._active_jobs.get(job.id) is not active or not worker_id:
                return
        params: dict[str, Any] = {"worker_id": worker_id, "lease_duration_secs": lease}
        if job.lease_id is not None:
            params["lease_id"] = job.lease_id

        def is_over() -> bool:
            return active.lease_lost or self._active_jobs.get(job.id) is not active

        def on_error(error: Exception) -> None:
            self._report(f"Could not renew the lease of job {job.id}", error)

        self._lease_left(active)  # the lease runs from now on when it is unknown
        tries = Renewal(active, lease, interval, is_over, on_error)
        sent_at = self._deliver(tries, self._client.jobs.heartbeat, job.id, params)
        if sent_at is not None:
            active.lease_until = sent_at + lease
            self._schedule_job_heartbeat(
                active, interval, max(0.0, sent_at + interval - time.monotonic())
            )
            return
        # Once the job's ack is on its way, that may be what ended the lease, and
        # its answer decides. There is nothing left to renew either way.
        if not is_over() and not active.settled and tries.error is not None:
            self._lose_lease(active, tries.error, "heartbeat")

    def _schedule_worker_heartbeat(self, interval: float) -> None:
        """Schedule worker heartbeat (it keeps running while stop() drains)."""

        def send_heartbeat() -> None:
            running_for.set(self)  # as in _send_job_heartbeat
            worker_id = self._worker_id
            if self._worker_heartbeat_stop.is_set() or not worker_id:
                return

            try:
                # The next beat is the retry.
                with call_limits(timeout=math.inf, skip_retry=True):
                    self._client.workers.heartbeat(
                        worker_id,
                        {
                            "current_jobs": len(self._active_jobs) + self._abandoned_running,
                            "status": "healthy",
                        },
                    )
            except Exception as e:
                self._report("The worker heartbeat failed", e)

            # Reschedule
            if not self._worker_heartbeat_stop.is_set():
                self._schedule_worker_heartbeat(interval)

        timer = threading.Timer(interval, send_heartbeat)
        timer.daemon = True
        self._worker_heartbeat_timer = timer
        try:
            start_thread(timer)
        except RuntimeError as e:  # out of threads, or the interpreter is exiting
            self._warnings.warn("Could not schedule the worker heartbeat", e)

    def _emit(self, event: WorkerEvent, data: Any) -> None:
        """Emit an event to handlers."""
        handlers = self._event_handlers.get(event, [])
        for handler in handlers:
            try:
                result = handler(data)
                if inspect.iscoroutine(result):
                    _run_coroutine(result)
            except Exception as e:
                self._warnings.warn(f"A listener for {event} failed", e)
                if self._debug:
                    self._debug(f"Event handler error for {event}: {e}", None)
