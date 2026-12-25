"""
Async Spooled Worker

Worker runtime for processing jobs from a queue (async version).
"""

from __future__ import annotations

import asyncio
import inspect
import logging
import math
import socket
import time
from collections.abc import Callable, Coroutine
from dataclasses import dataclass
from typing import TYPE_CHECKING, Any

from spooled._version import __version__
from spooled.errors import ConflictError
from spooled.types.jobs import ClaimedJob, coerce_fail_error
from spooled.utils.acks import AckOperation, cannot_release
from spooled.utils.http import call_limits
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
    is_refused_result,
    is_routine,
    is_taken_away,
    running_for,
    to_json_result,
)
from spooled.worker.types import (
    AsyncJobContext,
    AsyncJobHandler,
    ErrorEventData,
    JobClaimedEventData,
    JobCompletedEventData,
    JobFailedEventData,
    JobLeaseLostEventData,
    JobStartedEventData,
    SpooledWorkerOptions,
    StartedEventData,
    StoppedEventData,
    WorkerEvent,
    WorkerState,
)

if TYPE_CHECKING:
    from spooled.async_client import AsyncSpooledClient
    from spooled.types.workers import RegisterWorkerResponse

logger = logging.getLogger(__name__)


@dataclass(eq=False)
class ActiveJob:
    """One execution of a claimed job."""

    job: ClaimedJob
    started_at: float
    abort_event: asyncio.Event
    heartbeat_task: asyncio.Task[None] | None = None
    process_task: asyncio.Task[None] | None = None
    # Set by whoever acks (complete/fail) first, so a handler returning at the
    # same moment as a timeout never sends both.
    settled: bool = False
    # Why stop() cancelled the handler; the cancelled task fails the job with it.
    cancel_reason: str | None = None
    # Set when the worker does not hold the job any more. The task may still be
    # running, but this execution must not complete or fail the job: the
    # scheduler has already given it to someone else.
    lease_lost: bool = False
    # When the lease ends, on the clock of ``time.monotonic()``. Counted from
    # before the request that granted it, so never later than on the server.
    lease_until: float | None = None
    # The handler itself. It can outlive the process task when it ignores its
    # cancellation, and keeps its concurrency slot until it returns.
    handler_task: asyncio.Task[Any] | None = None
    # Its task has begun. Until then the job can still be given back.
    started: bool = False


class AsyncSpooledWorker:
    """
    Async Spooled Worker.

    Example:
        >>> from spooled import AsyncSpooledClient, AsyncSpooledWorker
        >>>
        >>> async def main():
        ...     async with AsyncSpooledClient(api_key="sp_live_...") as client:
        ...         worker = AsyncSpooledWorker(client, queue_name="my-queue")
        ...
        ...         @worker.process
        ...         async def handle_job(ctx):
        ...             print(f"Processing job {ctx.job_id}")
        ...             return {"success": True}
        ...
        ...         await worker.start()
    """

    def __init__(
        self,
        client: AsyncSpooledClient,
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
    ) -> None:
        """
        Initialize the async worker.

        Args:
            client: AsyncSpooledClient instance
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
        )

        self._state: WorkerState = "idle"
        self._worker_id: str | None = None
        self._handler: AsyncJobHandler | None = None
        # Jobs this worker holds and has not settled with the server yet.
        self._active_jobs: dict[str, ActiveJob] = {}
        # Executions whose handler has not returned. Each takes a slot, also
        # after the SDK gave up on its job.
        self._busy: set[ActiveJob] = set()
        self._failed_claims = 0
        self._claim_pause = 0.0
        self._warnings = WarningLog(logger)
        # Jobs of a claim that is answered later than this have no lease left.
        self._claim_timeout = float(lease_duration)
        self._warned_plain_handler = False
        self._worker_heartbeat_task: asyncio.Task[None] | None = None
        self._shutdown_event: asyncio.Event | None = None
        # Guards ownership checks of ``_active_jobs``; never held across I/O.
        self._active_jobs_lock = asyncio.Lock()
        # Strong references to the per-job tasks: the event loop only keeps weak
        # ones, so an unreferenced task could be garbage collected mid-job.
        self._job_tasks: set[asyncio.Task[None]] = set()
        # Closed by stop() once the drain window is over. A claim that lands
        # after that is failed explicitly: deregister leaves a live lease in
        # ``processing``.
        self._intake_closed = False
        # Completed when the claim HTTP call returns. stop() awaits it so those
        # jobs join the drain instead of being dropped.
        self._claim_inflight: asyncio.Future[None] | None = None
        # Set when stop() has fully finished, so start() can wait for it.
        self._stopped_event: asyncio.Event | None = None
        # Set when stop() does not wait for acks any longer.
        self._ended: asyncio.Event | None = None
        # stop() was called while start() was still registering.
        self._stop_requested = False
        # stop() was called before the first start() had begun.
        self._stop_before_start = False
        # When the running stop() has to be done.
        self._stop_ends = math.inf
        # stop() does its work here, so that cancelling a caller cannot end it.
        self._stop_task: asyncio.Task[None] | None = None
        self._poll_task: asyncio.Task[None] | None = None
        # Strong references to the calls of ``async def`` event listeners.
        self._listener_tasks: set[asyncio.Task[None]] = set()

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

    def process(
        self, handler: Callable[[AsyncJobContext], Coroutine[Any, Any, dict[str, Any] | None]]
    ) -> Callable[[AsyncJobContext], Coroutine[Any, Any, dict[str, Any] | None]]:
        """
        Register job handler (decorator).

        Example:
            >>> @worker.process
            ... async def handle_job(ctx):
            ...     return {"result": "done"}
        """
        if self._state not in ("idle", "error", "stopped"):
            raise RuntimeError("Cannot set handler after worker has started")
        self._handler = handler
        return handler

    def on(
        self, event: WorkerEvent, handler: Callable[..., Any] | None = None
    ) -> Callable[..., Any]:
        """
        Register event handler (decorator).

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

    async def start(self) -> None:
        """Start the worker (runs until it has fully stopped).

        Cancelling the task that runs ``start()`` (which is what Ctrl+C does
        under ``asyncio.run()``) runs a graceful ``stop()`` before the
        cancellation propagates, so the worker drains and deregisters.

        Raises when the worker cannot be registered. It can be started again
        after that, and after ``stop()``.
        """
        if self._state not in ("idle", "error", "stopped"):
            raise RuntimeError(f"Cannot start worker in state: {self._state}")

        if not self._handler:
            raise RuntimeError("No job handler registered. Call process() first.")

        if self._stop_before_start:
            self._stop_before_start = False
            self._state = "stopped"
            return

        self._state = "starting"
        self._stop_requested = False
        self._stop_task = None
        # Its own for every start(), so that nothing of an earlier run can go on in
        # a later one.
        shutdown = self._shutdown_event = asyncio.Event()
        stopped = self._stopped_event = asyncio.Event()
        self._ended = asyncio.Event()
        self._intake_closed = False
        self._claim_inflight = None
        self._failed_claims = 0

        if self._debug:
            self._debug(f"Starting async worker for queue: {self._options.queue_name}", None)

        try:
            # Register with the API
            registration = await self._register_apart()
            self._worker_id = registration.id

            if self._debug:
                self._debug(f"Worker registered: {self._worker_id}", None)

            # Start worker heartbeat
            self._worker_heartbeat_task = asyncio.create_task(
                self._worker_heartbeat_loop(registration.heartbeat_interval_secs)
            )

            self._state = "running"
            if self._stop_requested:
                await self.stop()
                return

            self._emit(
                "started",
                StartedEventData(
                    worker_id=registration.id,
                    queue_name=self._options.queue_name,
                ),
            )

            # Poll loop
            try:
                while self._state == "running" and not shutdown.is_set():
                    # Its own task: when start() is cancelled during a claim, the
                    # server hands the jobs out all the same. stop() waits for them.
                    self._poll_task = asyncio.create_task(self._poll())
                    await asyncio.shield(self._poll_task)
                    pause = self._claim_pause if self._failed_claims else 0.0
                    try:
                        await asyncio.wait_for(
                            shutdown.wait(),
                            timeout=max(pause, self._options.poll_interval),
                        )
                        break  # Shutdown requested
                    except asyncio.TimeoutError:
                        pass  # Continue polling
            except (asyncio.CancelledError, KeyboardInterrupt):
                # Ctrl+C under asyncio.run() cancels this task (or raises
                # KeyboardInterrupt in it). Run the same graceful stop as a
                # SIGTERM handler would (drain, then deregister), so the worker
                # frees its slot, then let the cancellation/interrupt continue.
                # A failing stop() is logged, not raised: it must not replace
                # the cancellation the caller is waiting for.
                try:
                    await self.stop()
                except Exception:
                    logger.exception("Graceful stop after cancellation failed")
                raise

            # stop() runs in its own task: hold start() until it has drained and
            # deregistered, so callers can safely close the client once start()
            # returns.
            if self.state == "stopping":
                await stopped.wait()
            if self._listener_tasks:
                await asyncio.wait(set(self._listener_tasks), timeout=ACK_GRACE_SECONDS)

        except BaseException as e:
            is_current = self._shutdown_event is shutdown  # start() may have been called again
            if is_current and (isinstance(e, Exception) or self._state == "starting"):
                self._state = "error"
                self._cancel_worker_heartbeat()
            if isinstance(e, Exception):
                self._emit("error", ErrorEventData(error=e))
            raise
        finally:
            # Also when start() failed: a stop() may be waiting for it.
            if self._stopped_event is not stopped or self.state != "stopping":
                stopped.set()

    async def _register_apart(self) -> RegisterWorkerResponse:
        """Register, in a task of its own for the same reason as the claims."""
        registering = asyncio.ensure_future(self._register(self._options.worker_id))
        try:
            return await asyncio.shield(registering)
        except asyncio.CancelledError:
            # The server registers the worker all the same, and would list it as healthy.
            undoing = asyncio.ensure_future(self._undo(registering))
            await asyncio.wait({undoing}, timeout=MIN_ANSWER_SECONDS)
            raise

    async def _undo(self, registering: asyncio.Future[RegisterWorkerResponse]) -> None:
        try:
            registration = await registering
        except Exception:
            return  # nothing to undo
        await self._deregister(registration.id)

    async def _register(self, worker_id: str | None) -> RegisterWorkerResponse:
        return await self._client.workers.register(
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

    async def stop(self) -> None:
        """Stop the worker gracefully.

        Stops claiming new jobs, then lets running handlers finish for up to
        ``shutdown_timeout`` seconds: a handler that returns (or raises) in that
        window is still acked with ``complete`` (or ``fail``) and its job heartbeat
        keeps the lease alive. Only handlers still running after the timeout are
        signalled through ``ctx.signal``, cancelled, and failed with "Worker
        shutdown timeout". A claim already on the wire is waited for. Jobs that are
        claimed but whose handler has not begun are not started but given back
        (``release``), so that another worker gets them at once and no retry is
        counted. With a backend before 0.1.134 they run like the others, or are
        failed when the claim is answered after the drain. The worker deregisters
        last.

        Called before the first ``start()`` has begun (a signal that comes early),
        it makes that ``start()`` return without registering. Called while
        ``start()`` is still registering, it makes the worker stop
        as soon as that is done. Called from a job handler it returns at once,
        because the drain waits for that very job. A second call waits for the
        first one, and cancelling a call does not cancel the stop.
        """
        from_handler = running_for.get() is self
        if self._state == "idle":
            self._stop_before_start = True
            return
        if self._state == "starting":
            self._stop_requested = True
            if self._stopped_event is not None and not from_handler:
                await self._stopped_event.wait()
            return
        if self._state == "running":
            self._state = "stopping"
            self._stop_ends = time.monotonic() + self._options.shutdown_timeout + ACK_GRACE_SECONDS
            if self._shutdown_event:
                self._shutdown_event.set()
            self._stop_task = asyncio.create_task(self._drain())
        if self._state == "stopping" and self._stop_task is not None and not from_handler:
            await asyncio.shield(self._stop_task)

    async def _drain(self) -> None:
        """The work of ``stop()``: finish what is running, then deregister."""
        # The in-flight claim counts against the shutdown budget: once it
        # returns, only the time still left is available for its handlers.
        loop = asyncio.get_running_loop()
        deadline = loop.time() + self._options.shutdown_timeout

        try:
            if self._debug:
                self._debug("Stopping async worker...", None)

            # A claim already on the wire still returns jobs this worker now
            # holds leases for. Wait for it so those jobs join the drain below.
            # The wait ends at the shutdown deadline: a claim that hangs or
            # retries must not hold stop() past its budget. Jobs it returns
            # later are released because the intake is closed.
            inflight = self._claim_inflight
            if inflight is not None:
                try:
                    await asyncio.wait_for(
                        asyncio.shield(inflight), timeout=max(0.0, deadline - loop.time())
                    )
                except asyncio.TimeoutError:
                    pass

            # Drain: job heartbeats and the worker heartbeat keep running so the
            # leases stay valid while handlers finish. Handlers are not signalled
            # yet -- aborting them first is what used to throw their results away.
            if self._active_jobs and self._debug:
                self._debug(
                    f"Waiting for {len(self._active_jobs)} active jobs to complete...",
                    None,
                )
            while True:
                running = {t for t in self._job_tasks if not t.done()}
                remaining = deadline - loop.time()
                if not running or remaining <= 0:
                    # Closed in the same step that observes the end of the wait, so
                    # a poll cannot register a job after this point (there is no
                    # await between the check and the flag). A claim that still
                    # returns is given back in ``_poll`` instead of started.
                    self._intake_closed = True
                    break
                await asyncio.wait(running, timeout=remaining)

            # Whatever is still running outlived the shutdown timeout: signal and
            # cancel it; each cancelled task fails its own job with the reason.
            for active in list(self._active_jobs.values()):
                if self._debug:
                    self._debug(f"Force-failing job {active.job.id} due to shutdown timeout", None)
                active.cancel_reason = "Worker shutdown timeout"
                active.abort_event.set()
                # A handler that already returned is mid-ack: cancelling it would
                # interrupt the request, so it gets the ack grace period instead.
                if active.process_task and not active.process_task.done() and not active.settled:
                    active.process_task.cancel()
            cancelled = {t for t in self._job_tasks if not t.done()}
            if cancelled:
                await asyncio.wait(cancelled, timeout=ACK_GRACE_SECONDS)
            # From here on an ack gets one more try, not a series of them.
            if self._ended is not None:
                self._ended.set()
            # Anything still listed never reached its handler.
            await asyncio.gather(
                *(
                    self._abandon_job(active, "Worker shutdown timeout")
                    for active in list(self._active_jobs.values())
                )
            )

            # Stop the worker heartbeat now that every job is settled
            self._cancel_worker_heartbeat()

            # Deregister last. A live lease is left in place, so every claimed
            # job has already been completed or failed above.
            if self._worker_id:
                await self._deregister(self._worker_id)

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
            if self._stopped_event:
                self._stopped_event.set()

    async def _deregister(self, worker_id: str) -> None:
        try:
            # A server that does not answer must not hold stop() up.
            with call_limits(timeout=MIN_ANSWER_SECONDS, skip_retry=True):
                await self._client.workers.deregister(worker_id)
            if self._debug:
                self._debug("Worker deregistered", None)
        except Exception as e:
            self._warnings.warn("Could not deregister the worker", e)
            if self._debug:
                self._debug(f"Failed to deregister worker: {e}", None)

    def _cancel_worker_heartbeat(self) -> None:
        if self._worker_heartbeat_task is not None:
            self._worker_heartbeat_task.cancel()
            self._worker_heartbeat_task = None

    async def _poll(self) -> None:
        """Poll for and claim jobs."""
        # No await between the state check and publishing the future, so stop()
        # cannot decide nothing is in flight and then miss this claim.
        if self._state != "running" or not self._worker_id:
            return

        # Handlers that outlive their job (they ignore the cancellation) still run.
        available_slots = self._options.concurrency - len(self._busy)
        if available_slots <= 0:
            return

        loop = asyncio.get_running_loop()
        done: asyncio.Future[None] = loop.create_future()
        self._claim_inflight = done
        worker_id = self._worker_id
        run = self._shutdown_event  # which start() this belongs to
        try:
            try:
                claimed_at = time.monotonic()
                # The poll loop is the retry: waiting inside the call would keep
                # stop() waiting too.
                with call_limits(timeout=self._claim_timeout, skip_retry=True):
                    result = await self._client.jobs.claim(
                        {
                            "queue_name": self._options.queue_name,
                            "worker_id": worker_id,
                            "limit": available_slots,
                            "lease_duration_secs": self._options.lease_duration,
                        }
                    )
                if run is self._shutdown_event:
                    self._failed_claims = 0

                jobs = list(result.jobs)
                if run is not self._shutdown_event or (run is not None and run.is_set()):
                    # What stays is what the server cannot take back.
                    jobs = await self._release_jobs(jobs, worker_id)

                for job in jobs:
                    active = None
                    if run is self._shutdown_event:
                        active = self._register_job(job, claimed_at)
                    if active is None:
                        await self._give_back(job, worker_id)
                        continue
                    task = asyncio.create_task(self._process_job(active))
                    active.process_task = task
                    self._job_tasks.add(task)
                    task.add_done_callback(self._job_tasks.discard)

            except Exception as e:
                if run is not self._shutdown_event:
                    return
                self._failed_claims += 1
                self._claim_pause = claim_pause(e, self._failed_claims, self._options.poll_interval)
                if not is_routine(e, self._failed_claims):
                    self._report("Claiming jobs failed", e)
        finally:
            if self._claim_inflight is done:
                self._claim_inflight = None
            if not done.done():
                done.set_result(None)

    async def _release_jobs(self, jobs: list[ClaimedJob], worker_id: str) -> list[ClaimedJob]:
        """Give back jobs that a stop keeps from starting, side by side.

        One try each, within the time the stop has left. Returns those the server
        cannot take back. Of the others none may be run here: it was given back,
        is not held any more, or nobody knows, and then its lease ends by itself.
        """
        left = self._stop_ends - time.monotonic()
        if left <= 0:  # stop() has returned: nothing waits for this any more
            left = MIN_ANSWER_SECONDS

        async def release(job: ClaimedJob) -> bool:
            if job.lease_id is None:  # a server this old cannot take it back
                return True
            try:
                with call_limits(timeout=left, skip_retry=True):
                    await self._client.jobs.release(
                        job.id, {"worker_id": worker_id, "lease_id": job.lease_id}
                    )
            except Exception as e:
                if cannot_release(e):
                    return True
                if self._debug:
                    self._debug(f"Could not give job {job.id} back: {e}", None)
            return False

        if not jobs:
            return []
        tasks = [asyncio.create_task(release(job)) for job in jobs]
        done, late = await asyncio.wait(tasks, timeout=left if math.isfinite(left) else None)
        for task in late:
            task.cancel()
        return [
            job for job, task in zip(jobs, tasks, strict=True) if task in done and task.result()
        ]

    def _report(self, what: str, error: Exception) -> None:
        """Tell the application about a problem that is not a job's failure."""
        if self._debug:
            self._debug(f"{what}: {error}", None)
        self._warnings.warn(what, error)
        self._emit("error", ErrorEventData(error=error))

    async def _give_back(self, job: ClaimedJob, worker_id: str) -> None:
        """Return a claimed job that was never taken in."""
        error_message = coerce_fail_error(UNSTARTED_CLAIM_ERROR)
        params: dict[str, Any] = {"worker_id": worker_id, "error": error_message}
        if job.lease_id is not None:
            params["lease_id"] = job.lease_id
        try:
            await self._client.jobs.fail(job.id, params)
        except Exception as e:
            self._report(f"Could not give job {job.id} back", e)
            return
        self._emit_failed(job, error_message, will_retry=await self._revive(job))

    async def _revive(self, job: ClaimedJob) -> bool:
        """After the ``fail`` of a job that never ran: whether it will run again.

        The API has no call that only gives a job back. ``fail`` reschedules one
        that has retries left and dead-letters any other; a retry fetches it back.
        """
        if job.retry_count < job.max_retries:
            return True
        try:
            await self._client.jobs.retry(job.id)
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

    def _register_job(self, job: ClaimedJob, claimed_at: float | None = None) -> ActiveJob | None:
        """Track a claimed job right away so the next poll counts its slot."""
        if self._intake_closed:
            # The caller fails the job. Starting it would run the handler
            # after stop() already ended the drain.
            if self._debug:
                self._debug(f"Not starting job {job.id}: worker is stopping", None)
            return None

        if claimed_at is None:
            claimed_at = time.monotonic()
        active = ActiveJob(
            job=job,
            started_at=time.time(),
            abort_event=asyncio.Event(),
            lease_until=claimed_at + self._options.lease_duration,
        )
        replaced = self._active_jobs.get(job.id)
        self._active_jobs[job.id] = active
        self._busy.add(active)
        if replaced is not None:
            # The server handed the job out again, so the older run lost its lease.
            self._mark_lease_lost(
                replaced,
                ConflictError(f"Job {job.id} was claimed again", code="LEASE_EXPIRED"),
                "claim",
            )
        self._emit(
            "job:claimed",
            JobClaimedEventData(
                job_id=job.id,
                queue_name=job.queue_name,
            ),
        )
        return active

    async def _process_job(self, active: ActiveJob) -> None:
        """Start processing a registered job."""
        # Start per-job heartbeat
        fraction = min(self._options.heartbeat_fraction, MAX_HEARTBEAT_FRACTION)
        active.heartbeat_task = asyncio.create_task(
            self._job_heartbeat_loop(active, self._options.lease_duration * fraction)
        )

        # Execute handler
        await self._execute_handler(active)

    async def _execute_handler(self, active: ActiveJob) -> None:
        """Execute job handler."""
        job = active.job
        # This task and those it starts belong to the job, listeners included.
        running_for.set(self)
        active.started = True

        try:
            self._emit(
                "job:started",
                JobStartedEventData(
                    job_id=job.id,
                    queue_name=job.queue_name,
                ),
            )

            context = AsyncJobContext(
                job_id=job.id,
                queue_name=job.queue_name,
                payload=job.payload,
                retry_count=job.retry_count,
                max_retries=job.max_retries,
                signal=active.abort_event,
            )

            ok, outcome = await self._run_handler(active, context)
            if ok:
                # A handler that returned must be completed, never dropped, even
                # when stop() was requested meanwhile (the signal is only a hint).
                await self._complete_job(active, outcome)
            else:
                # Likewise a handler that threw is always reported as failed.
                logger.error("Job %s failed in its handler", job.id, exc_info=outcome)
                await self._fail_job(active, describe_exception(outcome))
        except asyncio.TimeoutError:
            # The job's timeout_seconds elapsed: stop extending its lease, tell
            # the handler to wind down, and fail the job.
            active.abort_event.set()
            await self._fail_job(active, "Job timeout exceeded")
        except asyncio.CancelledError:
            # Lease loss cancels the task so an await stops. That is not a
            # failure to report: the job is no longer ours.
            if active.lease_lost:
                raise
            if active.cancel_reason is not None:
                await self._fail_job(active, active.cancel_reason)
                return
            # Not by this worker: the event loop is shutting down. The handler is
            # gone, so tell the server now instead of letting the lease run out.
            active.abort_event.set()
            try:
                await asyncio.wait_for(
                    self._fail_job(active, _interrupted_reason(active)), ACK_GRACE_SECONDS
                )
            except asyncio.TimeoutError:
                pass
            raise
        finally:
            await self._cleanup_job(active)

    async def _run_handler(self, active: ActiveJob, context: AsyncJobContext) -> tuple[bool, Any]:
        """Run the handler, returning ``(True, result)`` or ``(False, exception)``.

        Raises ``asyncio.TimeoutError`` only when the job's ``timeout_seconds``
        elapses (an ``asyncio.TimeoutError`` raised by the handler itself is a
        failure like any other exception), and ``asyncio.CancelledError`` only
        when this job was cancelled from outside. The handler has a task of its
        own: a ``CancelledError`` that starts in the handler ends that one.
        """
        task = asyncio.create_task(self._call_handler(context))
        active.handler_task = task
        seconds = active.job.timeout_seconds
        try:
            done, _ = await asyncio.wait({task}, timeout=seconds if seconds > 0 else None)
        except asyncio.CancelledError:
            task.cancel()  # stop()'s cancellation reaches the handler too
            raise
        if not done:
            # Cancel without waiting for it: a handler that ignores cancellation
            # must not keep the job (and its lease) alive.
            task.cancel()
            raise asyncio.TimeoutError
        if task.cancelled():
            return False, asyncio.CancelledError("something the handler awaited was cancelled")
        error = task.exception()
        if error is not None:
            return False, error
        return True, task.result()

    async def _call_handler(self, context: AsyncJobContext) -> Any:
        try:
            result = self._handler(context)  # type: ignore[misc]
            if inspect.isawaitable(result):
                return await result
        except SystemExit as e:
            # It would end the event loop, and with it every other job.
            raise RuntimeError(describe_exception(e)) from e
        # A plain function has done its work by now: failing the job would only
        # do it again.
        if not self._warned_plain_handler:
            self._warned_plain_handler = True
            logger.warning(
                "The job handler is not an 'async def' function: it blocks the event loop "
                "while it runs. Use SpooledWorker for plain functions"
            )
        return result

    async def _claim_settlement(self, active: ActiveJob) -> str | None:
        """Take the right to ack ``active``; returns the worker id or None.

        Only the execution that still owns its job slot may ack, and only once:
        a late return from an abandoned handler, or a duplicate execution that a
        newer claim replaced, gets None and sends nothing.
        """
        async with self._active_jobs_lock:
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

    async def _abandon_job(self, active: ActiveJob, reason: str) -> None:
        """Fail a job whose handler never settled it, and drop it from the worker."""
        active.abort_event.set()
        worker_id = await self._claim_settlement(active)
        if worker_id is not None and active.started:
            await self._send_fail(active, worker_id, reason)
        elif worker_id is not None:
            stopping = self._state != "running"
            if not stopping or await self._release_jobs([active.job], worker_id):
                await self._send_fail(active, worker_id, UNSTARTED_CLAIM_ERROR, never_ran=True)
        await self._cleanup_job(active)

    def _lease_left(self, active: ActiveJob) -> float:
        """Seconds until the lease ends as far as this worker knows."""
        if active.lease_until is None:
            active.lease_until = time.monotonic() + self._options.lease_duration
        return active.lease_until - time.monotonic()

    async def _deliver(self, tries: Tries, call: Callable[..., Any], *args: Any) -> float | None:
        """Send a heartbeat or an ack until it is answered, in tasks of their own.

        Returns when the request was sent that got through, or None: then
        ``tries.error`` says why none did.
        """

        async def send() -> Exception | None:
            try:
                with call_limits(timeout=math.inf, skip_retry=True):
                    await call(*args)
            except Exception as e:
                return e
            except asyncio.CancelledError:
                return RuntimeError("The request was cancelled")
            return None

        waiting: dict[asyncio.Future[Exception | None], float] = {}
        try:
            while True:
                if tries.is_due():
                    waiting[asyncio.ensure_future(send())] = tries.sent_at
                wait = tries.wait()
                if wait is None:
                    return None
                if not waiting:
                    await asyncio.sleep(wait)
                    continue
                done, _ = await asyncio.wait(
                    waiting, timeout=wait, return_when=asyncio.FIRST_COMPLETED
                )
                # A success first, should several have ended.
                for task in sorted(done, key=lambda task: task.result() is not None):
                    sent_at = waiting.pop(task)
                    error = task.result()
                    if error is None:
                        return sent_at
                    if not tries.failed(error):
                        return None
        finally:
            for task in waiting:
                task.cancel()

    async def _settle(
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

        def is_over() -> bool:
            return self._ended is not None and self._ended.is_set()

        def on_error(error: Exception) -> None:
            if self._debug:
                self._debug(f"Try to {operation} job {job.id} failed: {error}", None)

        lease = self._options.lease_duration
        tries = Settlement(active, lease, operation, is_over, on_error)
        send = getattr(self._client.jobs, operation)
        if await self._deliver(tries, send, job.id, params) is not None or tries.is_proven():
            return None
        error = tries.error
        if error is not None and is_taken_away(error):
            await self._lose_lease(active, error, operation)
        return error

    async def _complete_job(self, active: ActiveJob, result: dict[str, Any] | None) -> bool:
        """Complete an active execution only while it still owns the job slot."""
        job = active.job
        worker_id = await self._claim_settlement(active)
        if worker_id is None:
            return False
        try:
            plain = to_json_result(result)
        except Exception as e:
            # Unreported, the job would run again to the same end until its
            # retries are used up, and nobody would learn why.
            reason = f"The job result cannot be written as JSON: {describe_exception(e)}"
            logger.error("Job %s: %s", job.id, reason)
            await self._send_fail(active, worker_id, reason)
            return False
        error = await self._settle(active, "complete", {"worker_id": worker_id, "result": plain})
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
            await self._send_fail(
                active,
                worker_id,
                f"The server did not accept the job result: {describe_exception(error)}",
            )
        return False

    async def _fail_job(self, active: ActiveJob, error_message: str) -> bool:
        """Fail an active execution only while it still owns the job slot."""
        worker_id = await self._claim_settlement(active)
        if worker_id is None:
            return False
        return await self._send_fail(active, worker_id, error_message)

    async def _send_fail(
        self, active: ActiveJob, worker_id: str, error_message: str, *, never_ran: bool = False
    ) -> bool:
        """Send ``fail`` for an execution whose settlement was already claimed."""
        # The API needs a text. Without one the job would stay processing until
        # its lease expired.
        error_message = coerce_fail_error(error_message)
        error = await self._settle(active, "fail", {"worker_id": worker_id, "error": error_message})
        if error is None:
            job = active.job
            will_retry = await self._revive(job) if never_ran else job.retry_count < job.max_retries
            self._emit_failed(job, error_message, will_retry=will_retry)
            return True
        if not active.lease_lost:
            self._report(f"Could not fail job {active.job.id}", error)
        return False

    async def _cleanup_job(self, active: ActiveJob) -> None:
        """Clean up only the exact execution that finished."""
        async with self._active_jobs_lock:
            if self._active_jobs.get(active.job.id) is active:
                del self._active_jobs[active.job.id]
        if active.handler_task is None:
            self._busy.discard(active)
        else:
            # At once, unless the handler ignores its cancellation and still runs:
            # then the slot stays taken until it returns.
            active.handler_task.add_done_callback(lambda task: self._handler_ended(active, task))
        if active.heartbeat_task and active.heartbeat_task is not asyncio.current_task():
            active.heartbeat_task.cancel()
            try:
                await active.heartbeat_task
            except asyncio.CancelledError:
                pass

    def _handler_ended(self, active: ActiveJob, task: asyncio.Task[Any]) -> None:
        self._busy.discard(active)
        if not task.cancelled():
            task.exception()  # looked at, or asyncio logs that nobody did

    async def _lose_lease(self, active: ActiveJob, error: Exception, operation: str) -> None:
        """Stop this execution: another worker may have the job already."""
        self._mark_lease_lost(active, error, operation)

    def _mark_lease_lost(self, active: ActiveJob, error: Exception, operation: str) -> None:
        """Set ``ctx.signal`` and cancel the handler's task, so an await unwinds.

        The handler's result is dropped.
        """
        if active.lease_lost:
            return
        active.lease_lost = True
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
        # Cancel after the flag is set, and do not await: the cancelled handler
        # runs once this coroutine yields, and it must already see lease_lost.
        current = _current_task()
        heartbeat = active.heartbeat_task
        if heartbeat is not None and heartbeat is not current and not heartbeat.done():
            heartbeat.cancel()
        process = active.process_task
        if process is not None and process is not current and not process.done():
            process.cancel()

    async def _job_heartbeat_loop(self, active: ActiveJob, interval: float) -> None:
        """Renew the lease every ``interval`` seconds.

        The first interval counts from the claim, as the lease does: the answer to
        the claim may have taken a while. The heartbeats are bound to one immutable
        execution.
        """
        job = active.job
        lease = self._options.lease_duration

        def is_over() -> bool:
            return active.lease_lost or self._active_jobs.get(job.id) is not active

        def on_error(error: Exception) -> None:
            self._report(f"Could not renew the lease of job {job.id}", error)

        delay = max(0.0, self._lease_left(active) - lease + interval)
        while True:
            planned = time.monotonic() + delay
            await asyncio.sleep(delay)
            late = time.monotonic() - planned
            if late > 1 and self._lease_left(active) <= 0:
                logger.warning(
                    "The event loop was blocked for %.0f seconds, so the lease of job %s ended "
                    "without a renewal. Run blocking code with asyncio.to_thread()",
                    late,
                    job.id,
                )

            async with self._active_jobs_lock:
                worker_id = self._worker_id
                if is_over() or not worker_id:
                    return

            params: dict[str, Any] = {"worker_id": worker_id, "lease_duration_secs": lease}
            if job.lease_id is not None:
                params["lease_id"] = job.lease_id
            tries = Renewal(active, lease, interval, is_over, on_error)
            sent_at = await self._deliver(tries, self._client.jobs.heartbeat, job.id, params)
            if sent_at is not None:
                active.lease_until = sent_at + lease
                delay = max(0.0, sent_at + interval - time.monotonic())
                continue
            # Once the job's ack is on its way, that may be what ended the lease,
            # and its answer decides. There is nothing left to renew either way.
            if not is_over() and not active.settled and tries.error is not None:
                await self._lose_lease(active, tries.error, "heartbeat")
            return

    async def _worker_heartbeat_loop(self, interval: float) -> None:
        """Worker heartbeat loop (it keeps running while stop() drains)."""
        while True:
            await asyncio.sleep(interval)

            worker_id = self._worker_id
            if self._state not in ("running", "stopping") or not worker_id:
                return

            try:
                # The next beat is the retry.
                with call_limits(timeout=math.inf, skip_retry=True):
                    await self._client.workers.heartbeat(
                        worker_id, {"current_jobs": len(self._busy), "status": "healthy"}
                    )
            except Exception as e:
                self._report("The worker heartbeat failed", e)

    def _emit(self, event: WorkerEvent, data: Any) -> None:
        """Emit an event to handlers; what an ``async def`` listener returns is scheduled."""
        handlers = self._event_handlers.get(event, [])
        for handler in handlers:
            try:
                result = handler(data)
                if inspect.iscoroutine(result):
                    task = asyncio.ensure_future(self._finish_listener(event, result))
                    self._listener_tasks.add(task)
                    task.add_done_callback(self._listener_tasks.discard)
            except Exception as e:
                self._listener_failed(event, e)

    async def _finish_listener(self, event: str, result: Coroutine[Any, Any, Any]) -> None:
        try:
            await result
        except Exception as e:
            self._listener_failed(event, e)

    def _listener_failed(self, event: str, error: Exception) -> None:
        self._warnings.warn(f"A listener for {event} failed", error)
        if self._debug:
            self._debug(f"Event handler error for {event}: {error}", None)


def _current_task() -> asyncio.Task[Any] | None:
    try:
        return asyncio.current_task()
    except RuntimeError:  # no running event loop
        return None


def _interrupted_reason(active: ActiveJob) -> str:
    """Why a job ended that was cancelled from outside the worker."""
    task = active.handler_task
    if task is not None and task.done() and not task.cancelled():
        error = task.exception()
        if error is not None:
            # SystemExit and KeyboardInterrupt end the event loop, as in any task.
            return describe_exception(error)
    return "The worker was interrupted while the job ran"
