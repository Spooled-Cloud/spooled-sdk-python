# Worker Guide

Guide for processing jobs using the Spooled Worker runtime.

## Basic Usage

```python
import signal

from spooled import SpooledClient
from spooled.worker import SpooledWorker

# Create client
client = SpooledClient(api_key="sp_live_...")

# Create worker
worker = SpooledWorker(
    client,
    queue_name="my-queue",
    concurrency=10,
    # No worker_id: the server generates one (see Stable Worker Identity below).
)

# Register job handler
@worker.process
def handle_job(ctx):
    print(f"Processing: {ctx.job_id}")
    
    # Your job logic here
    result = do_work(ctx.payload)
    
    return {"success": True, "result": result}

# Ctrl+C and SIGTERM drain running jobs, then deregister (frees the worker slot)
signal.signal(signal.SIGINT, lambda *_: worker.stop())
signal.signal(signal.SIGTERM, lambda *_: worker.stop())

# Start worker (blocking until stop() has finished)
worker.start()
client.close()
```

## Worker Options

```python
worker = SpooledWorker(
    client,
    queue_name="my-queue",
    concurrency=10,           # Max concurrent jobs
    poll_interval=1.0,        # Seconds between polls
    lease_duration=30,        # Job lease in seconds
    heartbeat_fraction=0.5,   # Heartbeat at 50% of lease
    shutdown_timeout=30.0,    # Graceful shutdown timeout
    hostname="web-7",         # Custom hostname (default: socket.gethostname())
    worker_id=os.environ.get("SPOOLED_WORKER_ID"),  # Stable id unique to you (see below); None: server-generated
    worker_type="python",     # Worker type identifier
    # version defaults to spooled.__version__
    metadata={"env": "prod"}, # Custom metadata
)
```

`SpooledWorker` also has `auto_start=True`: the worker then starts in a background thread as
soon as `@worker.process` registers the handler. Register event listeners before that.

## Stable Worker Identity

`worker_id` is optional, and what it changes is what happens when a worker restarts.

Pass a stable id (1-128 characters from `A-Z a-z 0-9 . _ -`) and registration becomes an upsert: the worker reuses the same row every time it starts, and re-registering an id you already own is not charged against the plan worker cap.

Omit it and the server mints a fresh UUID on every registration. The row from the previous run keeps occupying the plan worker cap until it has been silent for 90 seconds (two minutes before API 0.1.135) — so a worker that crash-loops on a tight plan can register itself into a `RateLimitError` with code `QUOTA_EXCEEDED`. Give any long-lived or supervised worker a stable id; the UUID default is fine for one-off and short-lived workers.

Worker ids belong to your organization (API 0.1.134 or later; before that, all customers shared them and an id somebody else used was refused with a 409 `ConflictError`). Processes that run at the same time need different ids. Build the id from a prefix, the host name and a random suffix, generate it once, and keep it so every restart sends the same one:

```python
import os
import secrets
import socket
from pathlib import Path


def stable_worker_id(path: Path = Path(".spooled-worker-id")) -> str:
    """Generated on the first start, then read back from the file on every restart."""
    if path.exists():
        return path.read_text().strip()
    worker_id = f"myapp-{socket.gethostname()}-{secrets.token_hex(6)}"  # e.g. myapp-web-1-3f9a0c12b7e4
    path.write_text(worker_id)
    return worker_id


worker = SpooledWorker(
    client,
    queue_name="my-queue",
    worker_id=os.environ.get("SPOOLED_WORKER_ID") or stable_worker_id(),
)
```

A container loses that file on redeploy: generate the id once the same way and set it per replica as `SPOOLED_WORKER_ID` in your deployment config instead.

## Job Context

The job handler receives a context object:

```python
@worker.process
def handle_job(ctx):
    # Job information
    ctx.job_id          # Job ID
    ctx.queue_name      # Queue name
    ctx.payload         # Job payload (dict)
    ctx.retry_count     # Current retry count
    ctx.max_retries     # Maximum retries allowed
    
    # Abort signal (threading.Event). It is set when the job exceeds its
    # timeout_seconds, when its lease is lost, or when the worker's
    # shutdown_timeout runs out - not as soon as stop() is called. Long handlers
    # should check it between steps.
    if ctx.signal.is_set():
        print("Job was aborted!")
        return None
    
    # Logging
    ctx.log("info", "Processing started", {"key": "value"})
    
    # Progress is recorded as a local job log entry (percent clamped to 0-100);
    # it is not persisted server-side
    ctx.progress(50, "Halfway done")
    
    return {"result": "done"}
```

## Event Handlers

Register handlers for worker events:

```python
@worker.on("started")
def on_started(event):
    print(f"Worker {event.worker_id} started on {event.queue_name}")

@worker.on("stopped")
def on_stopped(event):
    print(f"Worker stopped: {event.reason}")

@worker.on("error")
def on_error(event):
    print(f"Worker error: {event.error}")

@worker.on("job:claimed")
def on_claimed(event):
    print(f"Job {event.job_id} claimed")

@worker.on("job:started")
def on_started(event):
    print(f"Job {event.job_id} started")

@worker.on("job:completed")
def on_completed(event):
    print(f"Job {event.job_id} completed: {event.result}")

@worker.on("job:failed")
def on_failed(event):
    print(f"Job {event.job_id} failed: {event.error}")
    print(f"Will retry: {event.will_retry}")

@worker.on("job:lease_lost")
def on_lease_lost(event):
    print(f"Job {event.job_id} runs somewhere else now ({event.operation}: {event.error})")
```

The async worker takes plain functions and `async def` functions as listeners.

Without any listener the worker still tells you what goes wrong through `logging`: the
traceback of a handler that raised (logger `spooled.worker.worker` or
`spooled.worker.async_worker`, level ERROR), and failed claims, heartbeats and acks at
WARNING, the same problem at most once a minute.

## Graceful Shutdown

```python
import signal

def shutdown(signum, frame):
    print("Shutting down...")
    worker.stop()  # Drains running jobs (up to shutdown_timeout), then deregisters

signal.signal(signal.SIGTERM, shutdown)
signal.signal(signal.SIGINT, shutdown)  # Ctrl+C

worker.start()  # Returns once stop() has finished
client.close()
```

Without a SIGINT handler, Ctrl+C raises `KeyboardInterrupt` inside `start()`. The worker
catches it, runs the same graceful `stop()` and then re-raises it, so an interrupted worker
still deregisters and frees its slot. `sys.exit()` in a signal handler does the same. A second
Ctrl+C during the drain exits at once,
without deregistering. The async worker does the same when the task running `start()` is
cancelled, which is what Ctrl+C does under `asyncio.run()`.

`stop()` (sync) / `await worker.stop()` (async) drains the worker:

1. It stops claiming new jobs. Jobs that were claimed but whose handler has not begun, also
   those of a claim that was still in flight, are given back with `release`: they are queued
   again at once and no retry is counted. They emit neither `job:started` nor `job:failed`.
   This never takes longer than the time the stop has left. A server older than 0.1.134
   cannot release: jobs of a claim in flight then run in the drain, and jobs it returns after
   the drain are given back with `fail`, which counts as a retry (a job without retries left
   is fetched from the dead letter queue again with `jobs.retry()`). If the program ends
   before the claim is answered, such jobs wait for their lease to run out.
2. Running handlers keep going for up to `shutdown_timeout` seconds. Their job
   heartbeats and the worker heartbeat keep running, so the leases stay valid.
   `ctx.signal` is **not** set yet.
3. A handler that returns in that window is acked with `complete`, one that raises
   with `fail` - exactly as if no shutdown had been requested. A result is never
   dropped.
4. Handlers still running after `shutdown_timeout` get `ctx.signal` set (the async
   worker also cancels the task) and their jobs are failed with
   "Worker shutdown timeout", so they retry elsewhere. A sync handler thread cannot
   be killed: it keeps running but its late result is discarded.
5. The worker deregisters last, once every claimed job has been completed, failed or given back.

A server that does not answer cannot hold `stop()` up for long: after `shutdown_timeout` it waits up
to 10 seconds for the last acks and up to 5 seconds for the deregistration.

`start()` returns only after `stop()` has finished, so it is safe to close the client
right after `start()` returns, even when `stop()` ran on another thread. Set
`shutdown_timeout` at least as long as your longest handler.

`stop()` may be called at any time and more than once:

- before `start()` has begun (the thread or task that runs it has not got there yet), that
  `start()` returns at once without registering; the one after it runs as usual;
- while `start()` is still registering, the worker stops as soon as that is done;
- from inside a job handler ("drain and quit") it returns at once, the handler finishes,
  its job is completed, and then the worker stops;
- a second call waits for the first one. Cancelling `await worker.stop()` does not cancel
  the stop.

An async worker under `asyncio.run()` handles Ctrl+C by itself, but not the SIGTERM a
container gets:

```python
async def main():
    ...
    loop = asyncio.get_running_loop()
    loop.add_signal_handler(signal.SIGTERM, lambda: asyncio.create_task(worker.stop()))
    await worker.start()
```

(`add_signal_handler` does not exist on Windows.)

A worker can be started again after `stop()`, and after `start()` raised because the
registration failed.

A sync handler that never returns does not keep the process alive: once `start()` has
returned, the interpreter can exit.

## Job Timeouts

A job's `timeout_seconds` (set when it is created, 300 by default) is enforced by the
worker. When a handler runs longer, the worker sets `ctx.signal`, fails the job with
"Job timeout exceeded" and stops extending its lease; the server then retries the job
or dead-letters it like any other failure. The async handler is also cancelled. A sync
handler thread cannot be killed, and an async handler can ignore its cancellation: such a
handler keeps occupying one of the `concurrency` slots until it returns, so there are
never more than `concurrency` handlers running. Give blocking calls their own timeouts,
or check `ctx.signal`.

## Error Handling

Exceptions in job handlers are automatically caught and reported:

```python
@worker.process
def handle_job(ctx):
    if ctx.payload.get("should_fail"):
        raise ValueError("Intentional failure")
    
    return {"success": True}
```

The job will be marked as failed and retried if retries remain. The failure text is
`str(exception)`: an empty message is sent as "Job failed", and text longer than the 4096
bytes the API stores is cut and marked with `... [truncated]`.

A job also fails, with the reason in its error text, when

- the handler calls `sys.exit()` or raises another exception that is no `Exception` (in an
  async handler `KeyboardInterrupt` ends the event loop as well, as in any task), or
  something it awaited was cancelled;
- its result has no JSON form (an open file, an object of your own, `NaN` or infinity), or the
  API does not accept it, for example because it is too large.

`SpooledWorker` runs plain functions and refuses an `async def` handler with `TypeError`.
`AsyncSpooledWorker` is for `async def` handlers; a plain function works, but it blocks
the event loop while it runs.

## Async Worker

```python
import asyncio

from spooled import AsyncSpooledClient
from spooled.worker import AsyncSpooledWorker

async def main():
    async with AsyncSpooledClient(api_key="sp_live_...") as client:
        worker = AsyncSpooledWorker(
            client,
            queue_name="my-queue",
            concurrency=10,
            # No worker_id: the server generates one (see Stable Worker Identity)
        )

        @worker.process
        async def handle_job(ctx):
            # Async job processing
            await asyncio.sleep(1)
            return {"success": True}

        # Ctrl+C cancels main(); the worker drains and deregisters before exiting
        await worker.start()

asyncio.run(main())
```

## Lease Renewal and Fencing

Each claimed job is tracked as a distinct active execution. The sync worker renews its lease with a per-execution timer; the async worker uses a per-execution task. Heartbeat, completion, failure, and cleanup all remain bound to that exact execution and include the claimed job's `lease_id` when the server provides one. This prevents stale work from renewing or settling a replacement lease for the same job ID.

A finished job is reported for as long as its lease may last. When the API cannot be
reached, answers 5xx or a rate limit, the worker repeats `complete` or `fail` with growing
pauses, and the job's heartbeats go on meanwhile, so a restart of the API that is shorter
than the lease costs neither a result nor a second run. An open circuit breaker does not
hold acks and heartbeats back. When the lease ends first, the worker gives up and emits
`error`.

A job's lease is lost when no heartbeat got through until it ended, or when the API says
that the job is not this worker's any more. The worker then sets `ctx.signal` (the async
worker also cancels the handler), emits `job:lease_lost`, and sends nothing more for that
job, because it may already run somewhere else.

The first renewal is timed from the moment the job was claimed, not from the start of its
handler. A heartbeat or an ack that gets no answer is followed by another one beside it, in case
its connection is dead: a heartbeat after a third of the lease, an ack after half of the time the
lease has left (5 seconds at least). The first one still counts when the server is only slow. An
answer may take 10 seconds even if the lease is shorter, and an ack that has been sent is waited
for as long as the client's `timeout` allows.

While claims fail, the worker claims less and less often, down to once in 10 seconds (or
`poll_interval`, if that is longer).

Handlers should still be idempotent because jobs can be reclaimed after a lease expires.

## Best Practices

1. **Set appropriate timeouts** — Match `lease_duration` to your job's expected runtime
2. **Check abort signal** — For long-running jobs, periodically check `ctx.signal.is_set()`; it is set on job timeout, on a lost lease and when `shutdown_timeout` runs out
3. **Handle graceful shutdown** — Always call `worker.stop()` on SIGTERM/SIGINT, with `shutdown_timeout` longer than your longest job
4. **Use idempotent handlers** — Jobs may be retried, so handle duplicates gracefully
5. **Return meaningful results** — Include relevant data in the return value for debugging
6. **Give long-lived workers a stable `worker_id`** — Restarts then reuse one row instead of leaving stale ones against the plan worker cap
