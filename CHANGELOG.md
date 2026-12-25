# Changelog

All notable changes to the Spooled Python SDK are documented here.

## [Unreleased]

## [1.9.2] - 2026-12-25
### Fixed

- `stop()` of a worker no longer waits up to 30 seconds more for a server that accepts the
  deregistration but does not answer. It waits at most 5 seconds for it.
- A worker that stops shortly after an outage deregisters, although the circuit breaker is still
  open. The server listed it as running until its heartbeats were missed, and until then it took a
  place in the plan's worker limit. `workers.deregister()` is now also retried after a network
  error, a timeout or a 5xx.
- `GrpcJob.result` is `None` for a job without a result, as its type says and as over REST. It was
  `{}`, which is now only a result that is empty. Code that reads it without a check needs one.

## [1.9.1] - 2026-12-24
### Fixed

- A realtime connection is tried again after an error of the server's certificate. The client took
  it for a mistake in its own settings and stopped for good.
- The pause between two realtime connections grows when the server accepts a connection and closes
  it at once, and the client gives up after its number of tries. The greeting of the server counted
  as proof of a healthy connection.
- A worker that gives a job back which no longer exists no longer takes the answer for one of a
  server that cannot do that.
- Ctrl+C at the moment in which the worker starts a job no longer fails that job. It got no
  thread, so the worker waited for it until the shutdown timeout and then failed it.
- An error page of a proxy (400, 422 or 500) in reply to a result no longer fails the job when the
  tries run out.

## [1.9.0] - 2026-12-24
### Added

- `jobs.release(job_id, {"worker_id", "lease_id"})`, sync and async, and
  `client.grpc.queue.release(...)`: give a claimed job back without running it. It is queued
  again and no retry is counted. Needs Spooled 0.1.134 or newer.
- `workers.list()` takes `limit` and `offset` and returns a `Page` (still a `list`) with
  `has_more`.
- The webhook event `workflow.cancelled`, `last_run_status` of a schedule and `updated_at` of a
  job summary.

### Changed

- **A stopping worker gives back the jobs it has not started**, instead of running them during
  the drain or failing them: they are queued again, no retry is counted, and no `job:failed`
  is emitted for them. With a server older than 0.1.134 it behaves as before.

### Fixed

- `StreamOptions.on_connected` of a gRPC job stream is called when the server has answered,
  not when the call was started, and not for a refused stream.
- `worker.stop()` before `start()` had begun was ignored, and the worker then ran for good.
  That `start()` now returns at once.
- An `async def` listener on the sync `SpooledWorker` was never run.
- Two `events()` loops on one `AsyncWebSocketClient` ran handlers twice. The second loop now
  raises `RuntimeError`.
- `client.realtime(retry_first_connect=True)` raised when the API was away at the first
  sign-in. It now returns and the client signs in when it connects; a refused key still raises.

## [1.8.0] - 2026-12-24

### Security

- **An id can no longer send a call to another endpoint.** Ids went into the URL as
  they were, so an application that passed on an id from its own users could be made
  to call anything its key may call: `client.jobs.cancel("../queues/orders?delete_jobs=true#")`
  deleted a queue with its jobs. Every method that takes an id now checks it before a
  request leaves. An id that is empty, is `.` or `..`, or contains a slash, a backslash,
  `?`, `#`, `%` or a control character raises `ValidationError` (code
  `INVALID_PATH_PARAMETER`); no id the API issues looks like that. Queue names are
  escaped instead, so every existing name still works; only an empty name, `.` and `..`
  are refused.

- **`with_options()` does not mix two identities.** On a client with an access token,
  `with_options(api_key=...)` kept using the inherited token for REST and the new key
  for gRPC, so one client talked to two organizations. A new `api_key` or
  `access_token` now replaces the inherited key and tokens (`admin_key` stays).
- Printing a `SpooledClientConfig` or `client.get_config()` no longer shows the API key,
  the tokens or the admin key.

- The lowest allowed `pydantic` is now 2.4.0: earlier releases have PYSEC-2026-1812, a
  regular expression that a crafted email address can stall.
- The lowest allowed `httpx` is now 0.25.1: 0.25.0 cannot be installed with a patched `h11`
  (PYSEC-2026-348).

### Added

- Python 3.15 is tested and listed as supported.

- `verify_webhook_signature(body, headers, secret)` checks that a webhook comes from Spooled:
  constant-time comparison, a 5 minute window, and `False` for anything malformed.
- `auth.verify_email_login(email, code)` finishes what `start_email_login()` begins, and that
  one takes a `turnstile_token` for servers that ask for it.
- `api_keys.list()` takes `limit` and `offset`. Keys past the newest 100 could not be listed.
- `api_keys.list()`, `webhooks.list_inbound_deliveries()`, `webhooks.get_deliveries()` and
  `admin.list_organizations()` return a `Page` with `has_more`, still a `list`; the last one
  also has `total`, and takes `search`, `sort_by` and `sort_order`.
- `grpc_use_tls` and `grpc_root_certificates` for `client.grpc`, which now also uses the
  client's `timeout`. A self-hosted server without TLS could not be reached.
- `enqueue(scheduled_at=...)` over gRPC, `jobs.get_stats(queue_name)`, `expires_at` for workflow
  jobs, and `is_active` in `schedules.update()`.
- Fields that the API sends and the models dropped: `deadletter_jobs` of a queue, `job_status` of
  a schedule run, `is_system` and `queues` of API keys, `grpc` and `scheduler` of the health
  report, `pending_billing_email` and `billing_email_verified_at` of an organization, `usage`
  in the admin list, `scheduled` on the dashboard.
- `retry_first_connect` for all realtime clients: go on trying when the first attempt fails.
- `QuotaExceededError`, `UnsupportedOperationError`, `is_lease_expired`, `create_client` and
  `create_async_client` can be imported from `spooled`, and `AsyncJobContext` from
  `spooled.worker`.

### Changed

- **A time without a time zone is refused at once** for `scheduled_at` and `expires_at` (jobs,
  bulk items, workflow jobs, API keys), with a message that says what to write. The API always
  refused it ("premature end of input"). The error is now the `ValidationError` of pydantic, as
  for other parameters of the wrong type, and no `SpooledError`. Search filters still take such
  a time as UTC.
- **Renewing a lease without a length leaves the length to the server.** `jobs.heartbeat()` sent
  30 seconds and `renew_lease()` over gRPC too, so a job claimed for 10 minutes was handed to
  another worker 30 seconds after its first heartbeat. Over REST the server renews for the
  length the lease was claimed with. Over gRPC servers up to 0.1.131 renew for 300 seconds;
  pass `extension_secs` for a longer job. `jobs.claim()` without a length gets the server's
  default, which is 30 seconds unless its operator changed it. In the models
  `ClaimJobsParams`, `JobHeartbeatParams` and `GrpcRenewLeaseRequest` that field is now `None`
  by default instead of 30.
- Parameters that the API does not apply are not sent any more and give a `UserWarning`:
  `queue_name` in `schedules.update()`, `settings` and `custom_limits` in
  `admin.create_organization()`, `name` in `admin.update_organization()`. They looked accepted.
- `client.grpc` of a client without an API key raises `UnsupportedOperationError`. The gRPC API
  does not take access tokens, so every call failed.
- Sending on a `process_jobs()` stream that the server has ended logs a warning; the request
  was lost without a word.
- **An established realtime connection comes back until you disconnect.** The clients gave up
  after 10 failed attempts, about four minutes, and a consumer then waited for ever without an
  error. `max_reconnect_attempts` is `None` (no limit) by default now; a number works as before.
  The pause between attempts is at most 30 seconds in every client. A first `connect()` that
  fails still raises and stops.
- **When a realtime client gives up, it says why.** That is after `max_reconnect_attempts` or
  when the API rejects the token. `WebSocketClient` now has `last_error` and delivers an `error`
  event, as `client.realtime()` does. `events()` raises the reason in every client.
- **`events()` of `client.realtime()` ends or raises** instead of blocking for ever: it raises
  the reason when the client gives up, and returns after the last event of a finished job.
- `connect(filter)` of `client.realtime()` adds a subscription, for both connection types.
  For WebSocket the argument was ignored. `reconnect(filter)` replaces all subscriptions.
- Server-sent events no longer need the `realtime` extra.
- **Workers log.** A handler that raises is logged with its traceback at ERROR, and failed
  claims, heartbeats and acks at WARNING (each problem at most once a minute), on the
  loggers `spooled.worker.worker` and `spooled.worker.async_worker`. Without an `error` or
  `job:failed` listener nothing was visible before, not even a revoked API key.
- **`start()` of the sync worker drains after `sys.exit()`, too.** It stops as after Ctrl+C,
  running handlers get up to `shutdown_timeout`, and then `SystemExit` goes on. Claims are sent
  from a thread of their own, so a signal does not cut one short.
- **Workers claim less often while claims fail,** down to once in 10 seconds (or
  `poll_interval`, if that is longer), instead of once per `poll_interval`.
- `SpooledWorker.process()` refuses an `async def` handler with `TypeError`. Every job of
  such a handler failed.
- A failure text is cut at 4096 bytes, the most the API stores, and marked with
  `... [truncated]`, instead of at 2048 characters. `jobs.fail()` accepts text of any length.
- **`Retry-After` is waited for in full.** It was cut to `retry.max_delay` (30 s), so the
  retry went out while the limit still held, and it was ignored on a 5xx. A 429 or 5xx is
  now retried after the time the server asked for. If that is more than all retries
  together may wait (`max_delay * max_retries`, 90 s by default), the call raises at once
  instead of retrying in vain. `ServerError.retry_after` holds the value of a 5xx.
- **The circuit breaker counts outages, and each failing call once.** A rate limit (429)
  counted as a failure and so did every retry, so two throttled calls blocked the whole
  client for 30 seconds. Only network errors, timeouts, 408 and 5xx count now. While
  half-open the breaker lets as many requests through at a time as it needs to close.
- **Only errors of the network or the API are retried.** A closed client or a body that
  cannot be encoded used to sleep through all retries (about 8 seconds) first.
- An answer that cannot be read is a `SpooledError` with code `INVALID_RESPONSE` instead of
  a raw `JSONDecodeError`: broken JSON, or a web page (a login page, a parked domain),
  which made calls such as `jobs.cancel()` look successful.
- A redirect raises a `SpooledError` with code `REDIRECT` that names the target. As before
  it is not followed; the message used to be "Unknown error".
- An error page of a proxy gives `HTTP 502 Bad Gateway` and the start of a plain text body
  as the message instead of "Unknown error".
- **The page of a proxy or a firewall is an outage, not an answer.** While the API restarts,
  whatever stands in front of it may answer 404, 403 or a web page with status 200. The
  workers gave a finished result up for that and the job ran again. An answer counts as the
  API's own when it has the header `X-Api-Version` or an error body with a text `code` and
  `message`. After any other, acks and heartbeats are repeated, an established realtime
  connection goes on trying, and a lookup is repeated before it raises `NotFoundError`.
- A blank `idempotency_key`, which the API ignores, no longer makes `jobs.create()` repeat
  a request that may have created a job already.
- `health.get()` raises at once when the API reports that it is unhealthy, with the report
  in `error.details`, instead of retrying for 8 seconds. Health checks neither wait for an
  open circuit breaker nor count for it.
- `get_jwt_token(force_refresh=True)` also renews a configured access token when the client
  has a refresh token.

### Deprecated

- `grpcio-tools` in the extra `grpc` and `sseclient-py` in the extra `realtime`. The SDK does not
  use them any more; they leave with the next major version. A program that imports them itself
  should name them in its own requirements.
- Using an `AsyncSpooledClient` again after `close()`. It still opens new connections, which
  nothing closes, and gives a `DeprecationWarning`. The sync client raises an error.
- `HAS_SSE` in `spooled.realtime.sse`, `HAS_SSE` and `HAS_HTTPX` in `spooled.realtime.unified`.
  They are always true.

### Fixed

- **Type checkers see the real classes.** `SpooledClient`, `AsyncSpooledClient`, both workers,
  `SpooledGrpcClient` and `SpooledRealtime` were `Any` when imported from `spooled`, so no
  mistake was found and editors completed nothing.
- **`webhooks.get_deliveries()` applies `status`, `limit` and `offset`.** The API has no such
  filters and ignored them: a loop over pages got the same 100 rows for ever.
- `jobs.create({"payload": None})` sends the payload instead of dropping it.
- Names of outgoing webhooks may have up to 255 characters, and `schedules.list()` takes a
  `limit` of up to 500, as the API does.
- An answer that does not fit its model no longer prints the answer in the error, which could
  show a new API key.
- A `process_jobs()` stream that the server ended left a thread behind. `stream_jobs()` calls
  `on_end` after an error as well.
- **`client.realtime(type="sse")` delivers what is subscribed to.** Only one subscription
  counted, `unsubscribe()` did nothing, a reconnect fell back to another filter or to none,
  and the reader of an older stream stayed behind and closed the new one a minute later.
- **`AsyncWebSocketClient.events()` survives the server's hourly close and more than one
  failed reconnect.** It ended without a word after the first and raised after the second.
- **Unsubscribing the last filter means "no events".** The server then sent those of the
  whole organization. Other filters on the same queue are no longer dropped with one.
- **`disconnect()` during a reconnect attempt sticks,** ends `events()` and leaves no thread
  behind. The client connected again on its own. It waits at most 3 seconds, not 10, for the
  goodbye of a server that has vanished.
- A WebSocket whose server has vanished without closing is noticed after about a minute with
  every version of `websockets`. The sync clients waited for ever with versions before 15.
- `sys.exit()` in a realtime handler, or a `debug` function that raises, no longer ends the
  thread that reads events. The client looked connected and delivered nothing.
- A WebSocket that the API refuses with 401 or 403 raises the typed error at once instead
  of using up all attempts. It is also still an instance of the exception that `websockets`
  raised (`InvalidStatus`). `client.realtime()` renews a cached token that was refused.
- The four stand-alone clients accept a function as `token`, called before every connection
  attempt (`token=client.get_jwt_token`; for the async clients it may be `async def`). With a
  fixed JWT they could not reconnect after it had expired.
- Two `events()` loops on one `AsyncWebSocketClient` both end after `disconnect()`. One of them
  waited for ever, and its connection stayed open.
- `AsyncSSEClient` lost events whose text contains U+2028, U+2029 or U+0085.
- On Python 3.10 `RealtimeEvent.timestamp` was the time of arrival, not the server's.
- The debug output of the realtime clients no longer contains the token.
- `websockets` 17 no longer warns about how the connection is opened.
- **A worker delivers a finished result once the API is back.** An ack that failed for
  longer than the HTTP retries (about 7 seconds) was dropped, although the job's lease was
  still running: the job ran again, or was dead-lettered although it had succeeded. Both
  workers now repeat `complete` and `fail` until the API answers or the lease ends, and
  keep renewing the lease meanwhile.
- **The sync worker does not lose concurrency slots.** Each job that exceeded its
  `timeout_seconds` while its handler stopped as told cost one slot for good; with none
  left the worker stayed "healthy" and claimed nothing. The async worker had the opposite
  fault: a handler that ignored its cancellation did not count, so more than
  `concurrency` handlers ran at a time.
- **A lost lease is noticed.** The API answers 404 once an expired job went back to the
  queue, which the workers took for a passing error: the handler kept running next to the
  new one. They now signal (async: cancel) the handler and emit `job:lease_lost`, also when
  no heartbeat got through until the lease ended, and when the same worker claims the job
  again.
- **One heartbeat without an answer does not cost the lease.** It waited for the client's
  timeout (30 s by default, the length of a default lease) before the next one was sent. Now
  another one goes out beside it, and the same goes for `complete` and `fail`. The first is not
  cut off, so a server that is only slow is still heard: up to 10 seconds for a heartbeat, even
  if the lease is shorter, and up to the client's timeout for an ack.
- **A claim that is answered late does not cost the job its lease.** The first renewal was timed
  from the start of the handler instead of from the claim. With the default lease of 30 seconds,
  a claim that took longer than 15 seconds had its longer jobs run twice.
- **A result without a JSON form, or one the API refuses, fails the job** with the reason.
  Only an `error` event was emitted, and the job ran again until its retries were used up.
  `NaN` and the infinities have no JSON form either; they were stored as `null` without a word.
- **`sys.exit()` in a handler, or an awaited task that was cancelled in an async one, fails the
  job.** Neither was reported at all, and `sys.exit()` in an async handler ended the event loop
  with all other jobs.
- **SIGTERM during a claim loses no job.** With `signal.signal(signal.SIGTERM, lambda *_:
  worker.stop())`, as the README shows, the jobs that this claim brought never ran and were
  failed: each such deploy cost them a retry, or put them into the dead letter queue. They now
  run within `shutdown_timeout`. The same goes for Ctrl+C, for `sys.exit()` in the signal
  handler, for a `stop()` in a `job:claimed` listener, and for a cancelled `start()` of the
  async worker.
- **A job that never ran is given back.** When a claim is answered only after
  `shutdown_timeout`, or no thread can be started for a job, both workers return it to the queue
  even if it has no retries left. It ended in the dead letter queue. This needs the program to run
  until the answer is there; if it ends first, the job waits for its lease to run out.
- **`start()` after a `stop()` that did not wait for a claim does not mix the two runs.** The late
  jobs were run under the new worker id, so none of their results was accepted, and the sync
  worker polled twice from then on.
- An interrupted `start()` (Ctrl+C, `sys.exit()` in a signal handler, a cancelled task) that was
  still registering takes the worker off the server's list again.
- **`stop()` in a signal handler cannot hang.** A signal that arrived just when the sync worker
  began or ended its pause between two claims left it waiting for itself for ever.
- **`sys.exit()` in a signal handler always ends `start()`.** A signal that arrived just
  when the sync worker started a thread could turn it into a `RuntimeError` or lose it, and
  the worker sent one more claim.
- The async worker logs a warning when a handler blocks the event loop for so long that a lease
  ends.
- **`stop()` while `start()` is registering is honoured.** It was ignored, and the worker
  ran until it was killed.
- **`stop()` from inside a job handler works.** The sync worker waited for itself and failed
  the finished job; the async worker never finished stopping. A second `stop()` waits for
  the first, and cancelling `await worker.stop()` no longer leaves the worker half stopped.
- **`SpooledWorker(auto_start=True)` starts the worker,** when `process()` registers the
  handler. It tried to start before that was possible and never ran.
- A worker can be started again after a failed registration (and after `stop()`).
- A hung sync handler no longer keeps the process alive after `start()` has returned.
- The async worker awaits event listeners that are `async def` functions, and completes the
  job of a handler that is a plain function instead of failing it after it ran.
- `heartbeat_fraction=1.0` renewed the lease just when it ended; anything above 0.9 now
  counts as 0.9.
- **Acks and heartbeats get through while the circuit breaker is open.** After a few
  seconds without the API the breaker stayed open for 30 seconds, the length of a default
  lease. `complete`, `fail` and heartbeats were refused inside the client all that time, so
  finished results were lost and running jobs were handed to another worker.
- **An ack whose answer got lost is not reported as an error.** When `jobs.complete()` or
  `jobs.fail()` had been carried out but the connection dropped, the retry was refused
  ("already completed", 404 or `LEASE_EXPIRED`) and the call raised. It now succeeds.

## [1.7.0] - 2026-11-16

gRPC claims use the server's default lease when none is given, gRPC payloads keep
their integers, and a worker stopped with Ctrl+C deregisters like one stopped with
SIGTERM. Two changes alter what existing code sees; read "Changed" before upgrading.

### Changed

- **gRPC `dequeue()`, `stream_jobs()` and `GrpcDequeueRequest` no longer send a
  30-second lease by default.** `lease_duration_secs` defaulted to `30`, so the
  server's gRPC default lease (300 s on Spooled Cloud, as the README says) never
  applied and a job that ran longer than 30 s was handed to another worker. The
  default is now `None`: the field is left unset and the server applies its default.
  Pass `lease_duration_secs` (5-3600) to choose a lease, as before.
- **gRPC payloads and results keep their integers.** `Struct` carries every number
  as a double, and the client decoded `{"x": 1}` as `{"x": 1.0}` where REST returns
  `{"x": 1}`. Whole numbers up to 2^53 - 1 in magnitude now decode as `int`, at any
  depth. Fractional numbers stay `float`, and so do integers of 2^53 and above,
  which a double cannot hold exactly. A whole-number float the producer sent
  (`1.0`) also decodes as `1`, since `Struct` cannot tell the two apart.
- **Ctrl+C stops a worker gracefully.** A `KeyboardInterrupt` in `SpooledWorker.start()`
  (Ctrl+C with no SIGINT handler installed) ended the process without deregistering,
  so the worker kept its slot against the plan worker cap until the server noticed the
  missing heartbeats. `start()` now runs the same `stop()` a SIGTERM handler would
  (drain running jobs for up to `shutdown_timeout`, then deregister) and re-raises the
  interrupt. `AsyncSpooledWorker.start()` does the same when its task is cancelled,
  which is what Ctrl+C does under `asyncio.run()`, and re-raises the cancellation.
  If that `stop()` raises, the error is logged (loggers `spooled.worker.worker` and
  `spooled.worker.async_worker`) and the interrupt or cancellation still propagates.

### Fixed

- **Cancelling a gRPC stream from the client ends the loop quietly.** `JobStream.cancel()`
  made a loop that was iterating the stream raise
  `ServerError("Locally cancelled by application!")`, and `ProcessJobsStream.cancel()`
  did the same to a `receive()` loop. A cancel the caller requested now ends the
  iteration normally (`on_end` runs once, `on_error` does not). A `CANCELLED` status
  the client did not request is still raised.

### Documentation

- Worker examples (README, `docs/WORKER.md`, `examples/worker_example.py`) no longer
  pin a fixed worker id, and they stop the worker on both SIGINT and SIGTERM. Worker
  ids are global across all Spooled accounts, so ids such as `worker-1`, or a bare host
  name that machines of other accounts share (AWS defaults such as `ip-172-31-5-17`),
  are rejected with a 409. The examples omit the id (the server generates one) or read
  `SPOOLED_WORKER_ID`, and `docs/WORKER.md` builds a stable id from a prefix, the host
  name and a random suffix generated once and kept.
- `pip install "spooled[grpc]"` and the other extras are quoted everywhere, including
  the install hints in import errors, because an unquoted `[...]` is a glob in zsh.
- `docs/WORKER.md` no longer says that deregistering re-queues the worker's jobs or
  that an in-flight claim is left unstarted; both changed in 1.6.0.

### Removed

- `PYTHON_SDK_TECHNICAL_TASK.md` (archived in the workspace) and a placeholder
  `vitest.config.ts`. Neither is used by the Python package.

## [1.6.0] - 2026-10-16

Workers hand back a job they claimed while shutting down, WebSocket clients stop
reconnecting to a server that keeps closing them, and gRPC errors for a lost
lease or an exhausted plan quota carry the same type and code as their REST
counterparts. One change affects code that catches rate-limit errors from gRPC
calls; read "Changed" before upgrading.

### Changed

- **A gRPC `RESOURCE_EXHAUSTED` for a plan limit is now `QuotaExceededError`.**
  Messages such as "Daily job limit reached" or "queues limit reached (1/1)"
  share the `RESOURCE_EXHAUSTED` status with per-second rate limits, and the gRPC
  client mapped all of them to `RateLimitError`. When the status has no
  `retry-after` trailer and the message says that a limit was reached, the client
  now raises `QuotaExceededError`, the error REST raises for a quota. It is a
  subclass of `RateLimitError`, so `except RateLimitError` keeps catching it, but
  it is not retryable and carries no `retry_after`: a cap does not clear after a
  delay. A real rate limit stays a `RateLimitError`, and its `retry_after` is now
  read from the `retry-after` trailer when the status carries one.
- **`CreateScheduleParams.queue_name` and `WorkflowJobDefinition.queue_name`
  accept at most 100 characters** (they accepted 255). The API rejects anything
  longer than 100 with a 400, the same cap as `POST /jobs`, so a longer name now
  fails when the model is built instead of when the request is sent.
  `UpdateScheduleParams.queue_name` is unchanged because the update route does not
  apply a new queue name.

### Fixed

- **A worker no longer drops a job it claims while `stop()` is running.** Backend
  0.1.126 and later does not requeue a job whose lease is still live when the
  worker deregisters, so a job claimed after `stop()` had ended its drain window
  stayed in `processing` until the lease expired. The sync and async workers now
  fail such a job (`"Worker stopped before the job started"`) instead of leaving
  it unstarted: it is rescheduled when `retry_count < max_retries` and
  dead-lettered otherwise, the same rule as a handler failure, and `job:failed`
  is emitted. The handler does not run.
- **`stop()` waits for a claim that is already in flight.** A claim request on the
  wire when `stop()` started returns jobs this worker holds leases for. `stop()`
  now waits for it so those jobs join the drain. The wait ends at the shutdown
  deadline, so a claim that hangs or retries cannot hold `stop()` past
  `shutdown_timeout`; jobs it returns later are failed as above. When the sync
  `stop()` runs inside a signal handler on the thread that is blocked in the claim
  call, it does not wait for itself.
- **WebSocket clients stop reconnecting after repeated accept-then-close.**
  `WebSocketClient`, `AsyncWebSocketClient` and the WebSocket transport of
  `SpooledRealtime` reset the attempt counter as soon as the upgrade succeeded.
  A server that accepted the connection and closed it at once (close 1011 when the
  event channel cannot be opened) therefore refilled the budget on every cycle
  and the client reconnected forever. The counter is now reset only after a socket
  stayed up for 10 seconds (`STABLE_CONNECTION_SECONDS`); a socket that closes
  sooner keeps counting toward `max_reconnect_attempts`, and the client gives up
  when the budget is spent. An explicit `disconnect()` still starts with a fresh
  budget.
- **A lost lease over gRPC is `LEASE_EXPIRED`.** Unary `Complete`, `Fail` and
  `RenewLease` report a lost lease as `FAILED_PRECONDITION` with the text
  "Lease expired", or the text saying that `lease_id` does not match the job's
  current lease, and no error code. The client mapped it to a `ConflictError`
  with the generic code `conflict`, so `is_lease_expired` was false and the worker
  kept the handler running. It now raises `ConflictError` with code `LEASE_EXPIRED`, so a worker
  stops the handler and sends no ack, as it does for REST. Other
  `FAILED_PRECONDITION` answers, such as "Job is already completed", are still a
  plain `ConflictError`.

### Added

- `ProcessResponse.error_code`: the error code of an in-band ProcessJobs error
  (for example `LEASE_EXPIRED`), so callers can branch on it instead of parsing
  `ProcessResponse.error`, which keeps the format `"<code>: <message>"`.

## [1.5.0] - 2026-10-15

Workers stop working a job whose lease is gone, and a partial DLQ retry now
reports the jobs it left behind. Everything is additive: existing calls,
parameters and return values keep working, and the fixes only change behaviour
that was wrong.

### Fixed

- **A worker no longer completes or fails a job after losing its lease.** A job
  heartbeat answered with HTTP 409 `LEASE_EXPIRED` (the lease timed out, or
  `lease_id` no longer matches the job's current lease) was logged and retried on
  the next tick. The handler kept running and then sent `complete` or `fail` with
  the stale lease, so the same payload could run on two workers. The sync and
  async workers now treat that 409, on a heartbeat, `complete` or `fail`, as a
  lost lease: heartbeats and the job timeout timer stop, `ctx.signal` is set, the
  handler's result is dropped and no further ack is sent for that job. The async
  worker also cancels the handler task. A sync handler runs in a thread that
  cannot be killed, so it should watch `ctx.signal` to stop early. Other 409
  answers, such as "Job is already completed" on a replayed ack, behave as before.
- **`RetryDlqResponse.job_ids` and `retried_jobs` are the same ids.** The API
  answers with `retried_jobs`, so `job_ids` was `None`. It now mirrors
  `retried_jobs`, and a response that only carries the older `job_ids` fills
  `retried_jobs`.

### Added

- `RetryDlqResponse.skipped_jobs`: the ids a DLQ retry left dead-lettered because
  reviving their workflow would pass the plan's `max_workflows`. A partial retry
  is still HTTP 200, so `retried_count` and `skipped_jobs` are the only sign that
  some jobs were not retried.
- Worker event `job:lease_lost`, with `JobLeaseLostEventData` (`job_id`,
  `queue_name`, `lease_id`, `operation` as `"heartbeat"`, `"complete"` or
  `"fail"`, and the `error`), exported from `spooled.worker`.
- `spooled.errors.is_lease_expired(error)`: true for a `ConflictError` with code
  `LEASE_EXPIRED`. The API uses that one code both when the lease timed out and
  when `lease_id` does not match the job's current lease.

## [1.4.0] - 2026-10-12

Catches up with backend 0.1.122. Everything is additive: existing calls,
parameters and return values keep working, and the two fixes only change
behaviour that was wrong.

### Fixed

- **`webhooks.list()`, `get()` and `update()` no longer fail on newer webhooks.**
  A webhook subscribed to `job.deadlettered`, `job.retried`, `workflow.completed`
  or `workflow.failed` (which the dashboard already offers) made every read raise
  `pydantic.ValidationError`, for the whole organization's list. `update()` raised
  after the server had applied the change. Webhook `events`, `format` and
  `last_status` now accept values this SDK does not know yet.
- **gRPC `queue.fail(..., retry=False)` dead-letters the job again.** The bundled
  proto had a plain `bool retry`, so `False` was never put on the wire and the
  server retried the job up to `max_retries`. The proto is synced with the backend
  (`optional bool retry = 4`) and the stubs regenerated; the ProcessJobs `fail`
  message is fixed the same way. `retry=None` leaves the field unset (server
  default: retry).
- No response model fails on a new enum value any more: job, worker and workflow
  `status`, plan tiers (`plan_tier`, `UsageInfo.plan`), webhook delivery `status`
  and `dependency_mode` keep an unknown value as a string.
- gRPC `ALREADY_EXISTS` maps to `ConflictError` (was `ServerError`).
- `scripts/generate_grpc.sh` writes LF line endings on Windows too.

### Added

- Webhook `format` (`json`, `slack`, `discord`, `teams`) on create, update and
  read, and the four new events on `WebhookEvent`.
- `client.jobs.list()` filters: `status` as a list or `"failed,deadletter"`,
  `q`, `job_type`, `created_after`, `created_before` (RFC 3339; a naive datetime
  is UTC). `jobs.dlq.list()` takes the same filters except `status`. `tag`
  accepts up to 1024 characters (was 64; the API allows 1024 bytes).
- `jobs.list()`, `jobs.dlq.list()` and the new `jobs.history()` return a `Page`:
  still a `list`, plus `has_more` from the `X-Has-More` header.
- `client.jobs.history(job_id, {"order_dir": "desc", "limit": 50})` for
  `GET /jobs/{id}/history` (`JobHistoryEvent`: `id`, `job_id`, `event_type`,
  `worker_id`, `details`, `created_at`).
- `Worker.jobs_processed` / `jobs_failed` and the same on `WorkerSummary`.
- `client.webhooks.list_inbound_deliveries()` for the inbound webhook log
  (`GET /webhooks/deliveries`, filters `status`, `since`, `queue_name`).
- `client.rate_limit`: the `X-RateLimit-Limit`, `-Remaining`, `-Reset` (Unix
  seconds, as an aware UTC datetime) and `-Scope` values of the latest response,
  which the API sends on every response. `RateLimitError.scope` is new.
- gRPC `workers.register(..., worker_id=...)` (stable id upsert) and
  `GrpcRegisterWorkerRequest.worker_id`.
- `client.metrics.get(token=...)`: `GET /metrics` takes the server's metrics
  token, not an API key.

### Docs

- The README no longer says the API sends no `X-RateLimit-*` headers, and no
  longer claims `SpooledClient` reads `SPOOLED_API_KEY` / `SPOOLED_BASE_URL` (it
  does not; the examples use those names). `lease_id` is documented as required
  on REST `complete`/`fail`/`heartbeat` (422 without it) and gRPC settlement, and
  the gRPC `Struct` limits are spelled out: only object payloads, and integers of
  2^53 and above lose precision over gRPC (REST keeps them).
- `scripts/test_local.py` / `test_production.py` follow the current API: they
  send `lease_id`, `confirm=True` on DLQ purge, accept `sp_` keys, expect `/metrics`
  to answer 401 without the metrics token, cover the additions above, and skip
  steps with side effects outside the test organization (new organization, login
  email, billing portal) against a non-local server unless `ALLOW_UNSAFE=1`.

## [1.3.0] - 2026-10-10

Worker shutdown and failure semantics, realtime auth and several client defaults
change, so this is a minor release. Everything below was found by the 2026-10-10
SDK audit and is covered by new unit tests; sync and async clients/workers get
every fix.

### Changed (read before upgrading)

- **`stop()` now drains instead of aborting.** It stops claiming jobs, lets
  running handlers finish for up to `shutdown_timeout` seconds, and still sends
  `complete` (or `fail`) for a handler that returned (or raised) in that window.
  `ctx.signal` is no longer set when `stop()` starts; it is set only when a
  handler outlives the timeout (it is then failed with "Worker shutdown timeout",
  and the async handler is cancelled) or exceeds the job's `timeout_seconds`.
  Job heartbeats keep running during the drain and the worker deregisters last.
  `start()` now returns only after `stop()` has finished. Handlers that polled
  `ctx.signal` to react to shutdown should rely on `shutdown_timeout` instead.
- **`PurgeDlqParams.confirm` has no default.** `client.jobs.dlq.purge({})` used to
  confirm on your behalf and delete every dead-lettered job of the organization;
  it now raises a validation error. Pass `"confirm": True` explicitly.
- **gRPC `complete`, `fail` and `renew_lease` require `lease_id`** (keyword-only,
  also on `GrpcCompleteRequest` / `GrpcFailRequest` / `GrpcRenewLeaseRequest`).
  The server already rejected settlement without one with `INVALID_ARGUMENT`.
- **`client.grpc` dials `grpc_address`** (default `grpc.spooled.cloud:443`, TLS
  unless the host is local). It used to dial `<api host>:50051` and ignore the
  setting, which cannot reach Spooled Cloud. Self-hosted users set `grpc_address`.
- **`WorkflowJob.key` and `WorkflowJobStatus.key` are `None`** instead of `""`:
  `GET /workflows/{id}` does not return job keys. Map `job_id` to a key with the
  `job_ids` from `workflows.create()`.
- **`organizations.clear_webhook_token()` is deprecated** and raises the new
  `UnsupportedOperationError` without a network call: the API always rejects it.
  Rotate the token with `regenerate_webhook_token()`.
- `SpooledClient(admin_key=...)` alone is now accepted (admin endpoints only).

### Fixed

- **A handler that finished during shutdown was dropped, then re-run.** See above;
  the job used to be re-queued by deregistering and executed twice.
- **`timeout_seconds` is enforced.** A handler running past its job's timeout is
  signalled (`ctx.signal`), the job is failed with "Job timeout exceeded" and its
  lease is no longer extended. A sync handler thread cannot be killed, so it keeps
  occupying a concurrency slot until it returns; the async handler is cancelled.
- **Failure text is always accepted.** An empty error becomes "Job failed" and
  anything over 2048 characters is cut to 2048 before `POST /jobs/{id}/fail`
  (the API answered 400, leaving the job `processing` until its lease expired).
- **Acks are retried.** `jobs.complete`, `jobs.fail`, `jobs.heartbeat` and
  `workers.heartbeat` retry network errors, timeouts, 5xx and 408 (they are
  lease-fenced, so a replay is safe). A failed ack is reported through the
  worker's `error` event instead of only the debug log.
- **A plan limit is not retried.** A 429 with code `QUOTA_EXCEEDED` (no
  `Retry-After`) raises the new `QuotaExceededError` (a `RateLimitError`) at once
  instead of sleeping 3 x 30 s, and no longer counts toward the circuit breaker,
  so a full quota cannot block worker acks and reads.
- **`get_jwt_token()` / `realtime()` no longer replace the REST bearer.** For an
  API-key client the 24 h JWT became the bearer of every later REST call and was
  never renewed, so everything returned 401 a day later. The realtime transport
  keeps its own cached token (renewed before it expires; the async `realtime()`
  now supplies a token provider too), and a configured `access_token` with a
  `refresh_token` is renewed before it expires.
- **Concurrent 401s share one token refresh.** Only one of N simultaneous
  requests used to recover; the rest raised `AuthenticationError`.
- **SSE clients no longer use httpx's 5 s read timeout** (60 s now, the server
  sends keep-alives every 15 s), which reconnected quiet streams every 5 s and
  lost the events in the gap.
- **SSE checks the HTTP status.** A 401/403/404 raises the typed error and stops
  instead of reconnecting once a second forever; 429/5xx back off and are
  retried. The retry counter is restored by a delivered event, not by a mere
  connect, so a failing stream runs out of attempts. A job stream (`job_id`) ends
  after the job's terminal status instead of replaying it on every reconnect, and
  the unified `realtime(type="sse")` client reconnects when the server ends the
  stream (its 30 minute cap) and stops, with `last_error` and an `error` event,
  on a rejected token.
- **`queues.pause(name)` without a reason works** (it sent an empty body with a
  JSON content type, which the API answers with 400).
- **`with_options()` keeps the whole configuration** (headers, retry, circuit
  breaker, user agent, timeouts, `grpc_address`, `ws_url`) instead of resetting
  everything but credentials, base URL, timeout and debug.
- **422 responses raise `ValidationError`** (like 400); `details` may be a list.
- Schedule name/queue name and workflow name/job queue name accept up to 255
  characters (the API limit), not 100.
- Async worker keeps references to its per-job tasks and tracks claimed jobs
  immediately, so a poll cannot over-claim.
- gRPC TLS auto-detection recognises `[::1]:port` as local.
- Removed a dead placeholder in `AsyncHttpClient.request()`.

## [1.2.2] - 2026-09-26

### Fixed

- **Synchronous SSE never delivered an event.** `SSEClient` and
  `realtime(type="sse")` had two stacked bugs, found by running them against the
  production API: they entered `httpx.Client.stream(...)` by hand and dropped its
  context manager, so the garbage collector closed the response straight away
  ("the stream has been closed"); and they passed `iter_lines()` to `sseclient`,
  which needs raw bytes to find event boundaries and raised `TypeError` on the
  first line. Both now use `send(..., stream=True)` and `iter_bytes()`, and
  `AsyncSSEClient` keeps its response open the same way. Verified live:
  `job.created` and `job.completed` arrive on all three clients.

## [1.2.1] - 2026-09-26

### Fixed

- **SSE queue subscriptions stream job events.** `SSEClient(queue=...)`,
  `AsyncSSEClient(queue=...)` and `realtime(type="sse").subscribe(SubscriptionFilter(queue=...))`
  connected to `/events/queues/{name}`, which only carries `queue.stats`, so
  `job.created` / `job.completed` handlers never fired. They now use
  `/events?queue={name}` (URL-encoded). Needs API 0.1.114+, where
  `/api/v1/events` started forwarding job events.

## [1.2.0] - 2026-09-10

A contract-parity pass against the backend: every fix below is a place where
this SDK's route, request shape, or response model disagreed with what the API
actually serves. Pair it with backend `0.1.112`, which supplies the response
fields several of these now read.

### Fixed

- `Schedule.payload_template` and `Schedule.metadata` now accept any JSON.
  They were typed `dict[str, Any]`, so `GET /schedules/{id}` raised
  `ValidationError` on a string, array, or boolean.
- `Job.payload` / `Job.result`, `ClaimedJob.payload`, and
  `CompleteJobParams.result` now accept any JSON. They were typed
  `dict[str, Any]`, so `GET /jobs/{id}` and claim/complete raised
  `ValidationError` on a string, array, or boolean (backend
  `serde_json::Value`).
- `Job.tags` and `Schedule.tags` now accept the API's JSON tags: an object
  (`{"urgent": true}`) or a string array (`["urgent"]`). They were typed
  `dict[str, str]`, so `GET /jobs/{id}` and `GET /schedules/{id}` raised
  `ValidationError` on either documented shape. Create/update params match.
- `ingest.custom` (sync and async) now maps OpenAPI `WebhookResponse`
  (`job_id`, `queue_name`, `status`). It previously required `{job_id, created}`
  (raised on empty 200) then returned `None` and dropped the job id the API
  actually sends. An empty 200 still maps to unset fields.
- `auth.logout` (sync and async) now sends the refresh token in the body.
  Without it the access token is blacklisted but `/auth/refresh` still mints a
  new pair, so logout did not end the session. The stored refresh token is used
  when the argument is omitted, matching the Node and PHP SDKs.
- `auth.validate` now maps `claims.org_id` / `api_key_id` / `queues` / `exp`
  onto `organization_id` / `api_key_id` / `queues` / `expires_at`. It previously
  looked for top-level `organization_id` and `expires_at`, which the API never
  sends, so a valid token looked empty.
- `auth.check_email` (sync and async) now calls `GET /auth/check-email`. It
  previously requested `GET /auth/email/check`, which is not a backend route, so
  every check 404'd. The response model now also reads `available` and
  `signup_enabled`, which the handler always sends.
- `auth.start_email_login` now reads `email_sent_to` from
  `POST /auth/email/start`. It previously looked for `email_to`, which the API
  never sends, so the masked address was always `None`.
- `workflows.jobs.get_dependencies` now derives `JobDependency.completed` from
  `status == "completed"`. The API never sends `completed`, so the flag was
  always `False`.
- `organizations.check_slug` now reads `error` and `suggestion` from
  `GET /organizations/check-slug`. It previously typed `slug`, which the API
  never sends, so a taken slug never offered an alternative.
- `JobSummary.retry_count` now maps `attempt` from `GET /jobs` and
  `GET /jobs/dlq`. Those list bodies send `attempt` and `max_retries`, not
  `retry_count`, so the count was always `None`.
- `BatchJobStatus` now reads `retry_count`, `created_at`, and `completed_at`
  from `GET /jobs/status`. It previously typed only `id`/`status`/`queue_name`,
  so retry count and timestamps were dropped.
- `admin.create_organization` (sync and async) now returns
  `CreateOrganizationResponse`. `POST /admin/organizations` sends
  `{organization, api_key}`; validating that wrapper as `Organization` raised
  on every create and dropped the one-time key.
- `queues.delete()` sends `delete_jobs`, and `jobs.dlq.purge()` sends `confirm`
  and `older_than`. Both parameters exist on the API; the SDK previously
  dropped them, so "delete the jobs too" silently deleted only the config.
- `ingest.custom()` maps OpenAPI `WebhookResponse` (`job_id`, `queue_name`,
  `status`). It previously required a `{job_id, created}` body that the endpoint
  never sent. An empty 200 — a backend older than `0.1.112` — still maps to a
  response with those fields unset rather than raising.
- Job list and DLQ summaries read the `job_type` and `last_error` that backend
  `0.1.112` adds to `JobSummary`.

## [1.1.0] - 2026-08-16

### Added

- Optional stable `worker_id` on worker registration. Supplying the same id
  across restarts makes registration an upsert, so a restarting worker reuses
  its row instead of leaving the old one against the plan worker cap until the
  stale-worker reaper clears it (~2 minutes). Omitting it keeps the previous
  behaviour of a server-minted UUID. An id owned by another organization
  returns 409.
- `auto_disabled` in the outgoing-webhook `last_status` domain. The backend now
  disables a webhook after 20 consecutive failed deliveries; re-enable it by
  setting `enabled: true`, which is charged against the plan webhook cap and can
  therefore return `429 QUOTA_EXCEEDED`.

### Changed

- Webhook updates can now express clearing the signing secret distinctly from
  leaving it alone. Backend 0.1.111 treats an explicit `null` as a destructive
  clear, so an untouched secret must be omitted rather than serialised.
- `failure_count` on outgoing webhooks is now counted once per delivery rather
  than once per retry attempt, so for the same failures it is roughly 5x smaller
  than before.
- Documented that `last_used` on API keys is coarse (written at most once per
  key per five minutes) and that webhook delivery history is retained by plan
  rather than kept indefinitely.

### Note

- Backend 0.1.111 no longer accepts API keys in the query string on REST
  endpoints. This SDK sends credentials as an `Authorization` header on REST;
  SSE and WebSocket connections continue to use the query string, which the
  backend still supports for those routes.

## [1.0.24] - 2026-07-19

### Fixed

- REST and gRPC job creation now omit unset retry/timeout defaults so the backend queue/server policy can apply; explicitly provided values are still sent.
- Long-lived gRPC `StreamJobs` / `ProcessJobs` calls no longer inherit the unary 30-second deadline by default. Use `stream_timeout` to opt into a stream deadline; stream deadline errors now preserve that timeout in the SDK `TimeoutError`.
- Worker `progress()` now emits local job logs instead of silently no-oping.
- Maintainer scripts now pass Ruff unused-code checks.

## [1.0.23] - 2026-07-13

### Fixed

- Add default gRPC per-call deadlines and map `grpc.RpcError` statuses into the SDK error hierarchy.

## [1.0.22] - 2026-07-12

### Fixed

- The default REST `User-Agent` now derives from the canonical package version
  instead of remaining stuck at `spooled-python/1.0.1`.
- Direct `SpooledWorkerOptions` construction now defaults its registration
  version to the canonical package version instead of `1.0.0`.
- Added release-contract coverage for project metadata, source fallback, REST
  user-agent, worker options, sync/async workers, and gRPC registration.

### Changed

- Added a release advisory checklist and strengthened the GitHub Release workflow
  to validate release metadata and run the normal lint, type, test, build, and
  artifact checks before Trusted Publishing uploads to PyPI.

## [1.0.21] - 2026-07-12

### Fixed

- Aligned the optional gRPC runtime and generator floors with the checked-in
  generated stubs (`grpcio`/`grpcio-tools` 1.80.0+, protobuf 6.33.5+) and
  regenerated the stubs and lockfile.
- Worker and gRPC registration defaults now use the package's canonical version
  instead of reporting `1.0.0`; source-only imports retain a synchronized
  `1.0.21` fallback when installed package metadata is unavailable.
- Sync and async workers now bind heartbeat, settlement, and cleanup to the exact
  active execution, so a stale lease cannot borrow, settle, remove, or cancel a
  replacement execution for the same job ID.
- Added regression coverage for bidirectional stream lease fencing, async
  heartbeat lease serialization, unary complete/fail/renew wire fields, and
  generated-stub imports at the declared minimum dependency versions.

## [1.0.20] - 2026-07-11

### Added

- **Lease fencing (backend v0.1.94, audit F9).** The claim/dequeue response now
  carries a `lease_id` fencing token; the SDK captures it on `ClaimedJob` and
  the workers echo it back on complete/fail/heartbeat. A stale token is
  rejected server-side with `409 LEASE_EXPIRED` (gRPC `FAILED_PRECONDITION`),
  so a worker whose lease was reclaimed can no longer complete or fail a job
  it no longer owns. Omitting the token preserves legacy behavior against
  older servers.
- **gRPC client fencing support.** `complete()`, `fail()`, and `renew_lease()`
  accept an optional `lease_id` keyword; `GrpcJob` exposes the `lease_id`
  returned on dequeue, and the `ProcessJobs` streaming request models carry it
  as well. Stubs regenerated from the v0.1.94 proto (`Job.lease_id = 19`,
  `CompleteRequest.lease_id = 4`, `FailRequest.lease_id = 5`,
  `RenewLeaseRequest.lease_id = 4`).

## [1.0.19] - 2026-07-09

### Fixed

- **Realtime WebSocket commands now use the backend `{"cmd": ...}` shape.**
  `subscribe`, `unsubscribe`, and `ping` previously serialized as
  `{"type": "subscribe"}`. The backend's `ClientCommand` enum is internally
  tagged with `cmd`, so those frames failed to deserialize server-side and the
  command was silently dropped. They now send
  `{"cmd": "subscribe", "queue": ..., "job_id": ...}` (and likewise for
  `unsubscribe`/`ping`), matching production.
- **`subscribe()`/`unsubscribe()` no longer block on an ack the server never
  sends.** The synchronous `WebSocketClient` waited up to `command_timeout`
  seconds for a subscribe/unsubscribe/ping acknowledgement and then raised
  `TimeoutError` — the backend sends no such response frame. Commands now fire
  and return immediately. Subscriptions are still tracked so they are re-sent on
  reconnect.
- **Server-Sent Events deliver the payload fields verbatim.** Each event is
  serialized adjacently-tagged as `{"type": "<PascalCase>", "data": {...}}` in
  the SSE `data:` field; the SDK now unwraps that envelope so typed handlers
  receive the inner fields (`job_id`, `result`, ...) instead of the wrapper.

Incoming events are still mapped from the backend's PascalCase `type`
(`JobCompleted`, `QueueStats`, ...) to the SDK's dotted event names
(`job.completed`, `queue.stats`, ...) before dispatch, and the untyped
catch-all handler continues to receive every event.

## [1.0.18] - 2026-07-09

### Fixed

- **Credentials are trimmed of surrounding whitespace.** API keys, access tokens,
  and refresh tokens read from a file or environment variable often carry a
  trailing newline; the client now trims them at config resolution (an
  all-whitespace value is treated as unset). Prevents a cryptic failure such as
  Go's `net/http: invalid header field value` on a newline-tainted key.

## [1.0.17] - 2026-07-08

### Fixed

- Realtime no longer exchanges the API key for a JWT via `POST /auth/login` on
  every (re)connect. The exchanged token is now cached on the client (sync and
  async) and reused across reconnects until it nears expiry, so reconnect storms
  no longer trip the login rate limiter and realtime can recover. The `exp`
  claim is read from the token (base64url-decoded, signature not verified) and
  refreshed ~60s early; a statically configured `access_token` is still used
  verbatim. The synchronous realtime client mints tokens through this cache on
  each (re)connect via a token provider, and `get_jwt_token(force_refresh=True)`
  forces a re-login when the server rejects the current token.

## [1.0.16] - 2026-07-08

### Fixed

- `spooled.__version__` now resolves from the installed package metadata instead
  of a hardcoded literal that lagged the real release (was stuck at `1.0.1`).

## [1.0.15] - 2026-07-08

### Fixed

- **Requests could hang forever**: a per-request `timeout=None` disabled the client
  timeout; the client-level timeout now always applies (sync + async).
- **Opaque job payloads were mangled**: request key-case conversion recursed into
  user `payload`/`result`/`metadata`; those subtrees are now preserved verbatim.
- **Realtime WebSocket auth** exchanges the API key for a JWT and connects with
  `?token=`; standalone SSE clients honor `auto_reconnect`; SSE `disconnect()` no
  longer wipes queue/job filters; the unified client no longer double-consumes the
  socket.
- Auto token-refresh on 401 is now wired (was dead code).
- `Retry-After` is honored on 429; query params are URL-encoded; non-idempotent
  POSTs are not retried unless an idempotency key is present.
- Unknown server event types are dropped instead of misrouted as errors; the
  server-provided event timestamp is preserved.

## [1.0.14] - 2026-07-07

### Security

- Raised the `protobuf` security floor to 5.29.6.

### Changed

- Commit `uv.lock` so installs are reproducible.

### Documentation

- Corrected the API key prefix and the realtime example in the README.

## [1.0.13] - 2026-05-05

### Fixed

- **AsyncWorker**: replaced deprecated `asyncio.get_event_loop().time()` with
  `time.time()` so `ActiveJob.started_at` matches the wall-clock semantics used
  by the synchronous worker and avoids `DeprecationWarning` on Python 3.12+.
- **Realtime events**: `RealtimeEvent.from_server_event` now stamps `timestamp`
  with timezone-aware UTC (`datetime.now(timezone.utc)`) instead of a naive
  local datetime, fixing `TypeError` when comparing client-side fallback
  timestamps against server-provided aware datetimes.
- Added the changelog file referenced by package metadata.
- Added missing `types-protobuf` dev dependency so `mypy --strict` passes in
  fresh environments.
- Updated GitHub Actions workflows to current checkout, Python setup, and
  artifact actions.

## Previous releases

Earlier release history is available in the repository tags.
