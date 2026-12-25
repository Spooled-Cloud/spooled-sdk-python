"""
gRPC client for Spooled SDK.

Provides high-performance gRPC communication with the Spooled API,
including support for unary calls, server-side streaming, and bidirectional streaming.

Note: Requires the 'grpc' extra: pip install "spooled[grpc]"
"""

from __future__ import annotations

import logging
import queue
import re
import threading
from collections.abc import Callable, Generator, Iterator
from dataclasses import dataclass
from datetime import datetime, timezone
from typing import Any

from pydantic import BaseModel, Field, field_validator

try:
    from google.protobuf import struct_pb2, timestamp_pb2
except ImportError as error:
    raise ImportError(
        'gRPC packages required. Install with: pip install "spooled[grpc]"'
    ) from error

from spooled._version import __version__
from spooled.errors import (
    AuthenticationError,
    AuthorizationError,
    ConflictError,
    NetworkError,
    NotFoundError,
    QuotaExceededError,
    RateLimitError,
    ServerError,
    SpooledError,
    TimeoutError,
    ValidationError,
)
from spooled.types.common import require_time_zone
from spooled.types.jobs import coerce_fail_error

logger = logging.getLogger(__name__)

# Plan caps ("Daily job limit reached", "queues limit reached (1/1)") share
# gRPC RESOURCE_EXHAUSTED with per-second rate limits. A quota does not clear
# on a retry delay, so the message is what tells them apart.
_GRPC_QUOTA_MESSAGE = re.compile(r"\blimit reached\b", re.IGNORECASE)

# Unary Complete/Fail/RenewLease report a lost lease as FAILED_PRECONDITION
# with the text only. REST uses 409 code LEASE_EXPIRED for the same two cases.
_LEASE_MISMATCH_SNIPPET = "does not match the job's current lease"

# Struct numbers are doubles. A whole number up to this bound is an integer the
# producer sent (REST returns it as an int); above it the double is no longer
# exact, so it stays a float rather than pretending to be the original value.
_MAX_SAFE_INTEGER = 2**53 - 1

# Optional gRPC imports
try:
    import grpc

    HAS_GRPC = True
except ImportError:
    HAS_GRPC = False
    grpc = None  # type: ignore[assignment]


# ─────────────────────────────────────────────────────────────────────────────
# Pydantic Models for type-safe responses
# ─────────────────────────────────────────────────────────────────────────────


class GrpcEnqueueRequest(BaseModel):
    """Request for enqueueing a job via gRPC."""

    queue_name: str = Field(..., min_length=1, max_length=100)
    payload: dict[str, Any]
    priority: int = Field(default=0, ge=-100, le=100)
    max_retries: int | None = Field(default=None, ge=0, le=100)
    timeout_seconds: int | None = Field(default=None, ge=1, le=86400)
    idempotency_key: str | None = None
    tags: dict[str, str] | None = None

    model_config = {"extra": "forbid"}


class GrpcEnqueueResponse(BaseModel):
    """Response from enqueueing a job via gRPC."""

    job_id: str
    created: bool


class GrpcDequeueRequest(BaseModel):
    """Request for dequeueing jobs via gRPC."""

    queue_name: str = Field(..., min_length=1, max_length=100)
    worker_id: str
    batch_size: int = Field(default=1, ge=1, le=100)
    # None leaves the field unset on the wire; the server then applies its gRPC
    # default lease (GRPC_DEFAULT_LEASE_DURATION_SECS, 300 s unless configured).
    lease_duration_secs: int | None = Field(default=None, ge=5, le=3600)

    model_config = {"extra": "forbid"}


class GrpcJob(BaseModel):
    """Job received via gRPC."""

    id: str
    organization_id: str | None = None
    queue_name: str
    status: str
    payload: dict[str, Any]
    result: dict[str, Any] | None = None
    retry_count: int = 0
    max_retries: int = 3
    last_error: str | None = None
    priority: int = 0
    timeout_seconds: int = 300
    created_at: datetime | None = None
    scheduled_at: datetime | None = None
    started_at: datetime | None = None
    completed_at: datetime | None = None
    lease_expires_at: datetime | None = None
    assigned_worker_id: str | None = None
    idempotency_key: str | None = None
    # Lease fencing token; echo it back on complete/fail/renew_lease so the
    # operation applies only to the lease this worker holds (None = legacy).
    lease_id: str | None = None


class GrpcDequeueResponse(BaseModel):
    """Response from dequeueing jobs via gRPC."""

    jobs: list[GrpcJob]


class GrpcCompleteRequest(BaseModel):
    """Request for completing a job via gRPC."""

    job_id: str
    worker_id: str
    result: dict[str, Any] | None = None
    # Required by the server: it rejects settlement without a lease_id with
    # INVALID_ARGUMENT. Take it from the dequeued job.
    lease_id: str

    model_config = {"extra": "forbid"}


class GrpcCompleteResponse(BaseModel):
    """Response from completing a job."""

    success: bool


class GrpcFailRequest(BaseModel):
    """Request for failing a job via gRPC."""

    job_id: str
    worker_id: str
    error: str = Field(..., min_length=1)
    # ``retry`` defaults to True (honouring max_retries); the server reads a false
    # value as "dead-letter now", so only pass False to give up on the job.
    # ``None`` leaves the proto3 ``optional`` field unset, which the server
    # treats like True.
    retry: bool | None = True
    # Required by the server (INVALID_ARGUMENT otherwise); see GrpcCompleteRequest.
    lease_id: str

    model_config = {"extra": "forbid"}

    @field_validator("error")
    @classmethod
    def fit_error(cls, value: str) -> str:
        return coerce_fail_error(value)


class GrpcFailResponse(BaseModel):
    """Response from failing a job."""

    success: bool
    will_retry: bool
    next_retry_delay_secs: int = 0


class GrpcRenewLeaseRequest(BaseModel):
    """Request for renewing job lease via gRPC."""

    job_id: str
    worker_id: str
    # Omitted, the job keeps the length its lease has.
    extension_secs: int | None = Field(default=None, ge=5, le=3600)
    # Required by the server (INVALID_ARGUMENT otherwise); see GrpcCompleteRequest.
    lease_id: str

    model_config = {"extra": "forbid"}


class GrpcRenewLeaseResponse(BaseModel):
    """Response from renewing job lease."""

    success: bool
    new_expires_at: datetime | None = None


class GrpcReleaseResponse(BaseModel):
    """Response from giving a claimed job back."""

    success: bool


class GrpcGetJobResponse(BaseModel):
    """Response from getting a job."""

    job: GrpcJob | None


class GrpcQueueStats(BaseModel):
    """Queue statistics from gRPC."""

    queue_name: str
    pending: int = 0
    scheduled: int = 0
    processing: int = 0
    completed: int = 0
    failed: int = 0
    deadletter: int = 0
    total: int = 0
    max_age_ms: int = 0


class GrpcRegisterWorkerRequest(BaseModel):
    """Request for registering a worker via gRPC."""

    queue_name: str = Field(..., min_length=1, max_length=100)
    hostname: str
    worker_type: str = "python"
    max_concurrency: int = Field(default=5, ge=1, le=100)
    version: str = __version__
    metadata: dict[str, str] | None = None
    # Stable worker id: re-registering the same id after a restart updates that
    # worker instead of adding one (see RegisterWorkerParams.worker_id).
    worker_id: str | None = Field(
        default=None, min_length=1, max_length=128, pattern=r"^[A-Za-z0-9._-]+$"
    )

    model_config = {"extra": "forbid"}


class GrpcRegisterWorkerResponse(BaseModel):
    """Response from registering a worker via gRPC."""

    worker_id: str
    lease_duration_secs: int = 30
    heartbeat_interval_secs: int = 10


class GrpcHeartbeatRequest(BaseModel):
    """Request for worker heartbeat via gRPC."""

    worker_id: str
    current_jobs: int = Field(ge=0)
    status: str = "healthy"
    metadata: dict[str, str] | None = None

    model_config = {"extra": "forbid"}


class GrpcHeartbeatResponse(BaseModel):
    """Response from worker heartbeat."""

    acknowledged: bool
    should_drain: bool = False


class GrpcDeregisterResponse(BaseModel):
    """Response from deregistering a worker."""

    success: bool


# ─────────────────────────────────────────────────────────────────────────────
# Conversion utilities
# ─────────────────────────────────────────────────────────────────────────────


def _dict_to_struct(d: dict[str, Any] | None) -> struct_pb2.Struct | None:
    """Convert a Python dict to a protobuf Struct."""
    if d is None:
        return None
    struct = struct_pb2.Struct()
    struct.update(d)
    return struct


def _restore_ints(value: Any) -> Any:
    """Turn whole-number floats back into ints, recursively.

    ``Struct`` stores every number as a double, so ``{"x": 1}`` decodes as
    ``{"x": 1.0}``. REST returns ``1``; this makes gRPC agree. Only floats that
    are whole and within ``_MAX_SAFE_INTEGER`` are converted: fractional values,
    NaN/inf and integers too large to be exact stay floats.
    """
    if isinstance(value, float):
        if value.is_integer() and abs(value) <= _MAX_SAFE_INTEGER:
            return int(value)
        return value
    if isinstance(value, dict):
        return {key: _restore_ints(item) for key, item in value.items()}
    if isinstance(value, list):
        return [_restore_ints(item) for item in value]
    return value


def _struct_to_dict(struct: struct_pb2.Struct | None) -> dict[str, Any] | None:
    """Convert a protobuf Struct to a Python dict.

    gRPC carries payload/result as ``google.protobuf.Struct``: only JSON
    objects fit (a non-object REST payload arrives empty), and numbers are
    doubles. Whole numbers come back as ``int``, as over REST; integers of
    2**53 and above lose precision and stay ``float``. A whole-number float the
    producer sent (``1.0``) also comes back as ``int``.
    """
    if struct is None:
        return None
    # MessageToDict preserves all nested structures
    from google.protobuf.json_format import MessageToDict

    result: dict[str, Any] = _restore_ints(MessageToDict(struct))
    return result


def _is_local_cancel(error: Any) -> bool:
    """True when ``error`` carries the CANCELLED status a local ``cancel()`` produces."""
    if grpc is None:
        return False
    try:
        return bool(error.code() == grpc.StatusCode.CANCELLED)
    except (AttributeError, TypeError):
        return False


def _timestamp_to_datetime(ts: timestamp_pb2.Timestamp | None) -> datetime | None:
    """Convert a protobuf Timestamp to a Python datetime."""
    if ts is None or (ts.seconds == 0 and ts.nanos == 0):
        return None
    return datetime.fromtimestamp(ts.seconds + ts.nanos / 1e9, tz=timezone.utc)


def _datetime_to_timestamp(dt: datetime | None) -> timestamp_pb2.Timestamp | None:
    """Convert a Python datetime to a protobuf Timestamp."""
    if dt is None:
        return None
    ts = timestamp_pb2.Timestamp()
    ts.FromDatetime(dt)
    return ts


def _job_status_to_str(status: int) -> str:
    """Convert JobStatus enum to string."""
    status_map = {
        0: "unspecified",
        1: "pending",
        2: "scheduled",
        3: "processing",
        4: "completed",
        5: "failed",
        6: "deadletter",
        7: "cancelled",
    }
    return status_map.get(status, "unknown")


def _grpc_retry_after(error: Any) -> int | None:
    """Seconds from a ``retry-after`` trailing header, if the status carries one."""
    trailing = getattr(error, "trailing_metadata", None)
    if not callable(trailing):
        return None
    try:
        metadata = trailing()
    except (TypeError, ValueError, AttributeError):
        return None
    if not metadata:
        return None
    for key, value in metadata:
        if str(key).lower() == "retry-after":
            try:
                return int(value)
            except (TypeError, ValueError):
                return None
    return None


def _is_grpc_lease_lost(message: str) -> bool:
    """True for the two lease-loss texts unary RPCs send with no error code."""
    text = message.strip().lower()
    return text == "lease expired" or _LEASE_MISMATCH_SNIPPET in text


def _map_grpc_error(error: Any, timeout_seconds: float | None) -> SpooledError:
    """Map grpc.RpcError into the SDK's typed error hierarchy."""
    code = error.code() if hasattr(error, "code") else None
    details = error.details() if hasattr(error, "details") else str(error)

    if grpc is not None:
        if code == grpc.StatusCode.DEADLINE_EXCEEDED:
            return TimeoutError(details or "gRPC request timed out", timeout_seconds or 0.0)
        if code == grpc.StatusCode.UNAUTHENTICATED:
            return AuthenticationError(details or "Authentication failed")
        if code == grpc.StatusCode.PERMISSION_DENIED:
            return AuthorizationError(details or "Access denied")
        if code == grpc.StatusCode.NOT_FOUND:
            return NotFoundError(details or "Resource not found")
        if code == grpc.StatusCode.INVALID_ARGUMENT:
            return ValidationError(details or "Validation failed")
        if code in (
            grpc.StatusCode.FAILED_PRECONDITION,
            grpc.StatusCode.ABORTED,
            # From servers before 0.1.134: a worker_id another organization used (REST: 409).
            grpc.StatusCode.ALREADY_EXISTS,
        ):
            # A lost or mismatched lease has to carry LEASE_EXPIRED so
            # ``is_lease_expired`` sees it. "Job is already <status>" stays a
            # plain conflict: that job was finished, not stolen.
            if code == grpc.StatusCode.FAILED_PRECONDITION and _is_grpc_lease_lost(details or ""):
                return ConflictError(details or "Lease expired", code="LEASE_EXPIRED")
            return ConflictError(details or "Operation conflict")
        if code == grpc.StatusCode.RESOURCE_EXHAUSTED:
            message = details or "Rate limit exceeded"
            retry_after = _grpc_retry_after(error)
            # No retry delay plus a plan-cap message is a quota, not a rate
            # limit. Retrying it cannot succeed until the cap resets.
            if retry_after is None and _GRPC_QUOTA_MESSAGE.search(message):
                return QuotaExceededError(message)
            if retry_after is not None:
                return RateLimitError(message, retry_after=retry_after)
            return RateLimitError(message)
        if code == grpc.StatusCode.UNAVAILABLE:
            return NetworkError(details or "gRPC service unavailable", cause=error)

    return ServerError(details or "gRPC request failed")


def _call_unary(
    callable_: Any, request: Any, metadata: list[tuple[str, str]], timeout_seconds: float
) -> Any:
    try:
        return callable_(request, metadata=metadata, timeout=timeout_seconds)
    except Exception as error:
        if grpc is not None and isinstance(error, grpc.RpcError):
            raise _map_grpc_error(error, timeout_seconds) from error
        raise


def _build_fail_request(
    job_id: str, worker_id: str, error: str, retry: bool | None, lease_id: str
) -> Any:
    """Build a proto ``FailRequest``, putting ``retry`` on the wire when it is set.

    ``retry`` is a proto3 ``optional bool``: ``False`` must be sent explicitly or
    the server cannot tell it from "omitted" and retries the job instead of
    dead-lettering it. ``None`` leaves the field unset (server default: retry).
    """
    from spooled.grpc.stubs import FailRequest

    request = FailRequest(
        job_id=job_id,
        worker_id=worker_id,
        error=error,
        lease_id=lease_id,
    )
    if retry is not None:
        request.retry = retry
    return request


def _proto_job_to_grpc_job(job: Any) -> GrpcJob:
    """Convert a protobuf Job to a GrpcJob model."""
    return GrpcJob(
        id=job.id,
        organization_id=job.organization_id or None,
        queue_name=job.queue_name,
        status=_job_status_to_str(job.status),
        payload=_struct_to_dict(job.payload) or {},
        result=_struct_to_dict(job.result) if job.HasField("result") else None,
        retry_count=job.retry_count,
        max_retries=job.max_retries,
        last_error=job.last_error or None,
        priority=job.priority,
        timeout_seconds=job.timeout_seconds,
        created_at=_timestamp_to_datetime(job.created_at),
        scheduled_at=_timestamp_to_datetime(job.scheduled_at),
        started_at=_timestamp_to_datetime(job.started_at),
        completed_at=_timestamp_to_datetime(job.completed_at),
        lease_expires_at=_timestamp_to_datetime(job.lease_expires_at),
        assigned_worker_id=job.assigned_worker_id or None,
        idempotency_key=job.idempotency_key or None,
        lease_id=job.lease_id or None,
    )


# ─────────────────────────────────────────────────────────────────────────────
# Streaming types
# ─────────────────────────────────────────────────────────────────────────────


@dataclass
class StreamOptions:
    """Options for streaming operations.

    ``on_connected`` runs once, when the server has answered the stream: on a
    thread of its own, or on the one that reads the stream if that sees the first
    message sooner. It does not run for a stream that the server refuses or that
    never reaches it.
    """

    on_connected: Callable[[], None] | None = None
    on_error: Callable[[Exception], None] | None = None
    on_end: Callable[[], None] | None = None


# How long after an empty answer a refusal may still be on its way.
_REFUSAL_SECONDS = 0.2


class _Connected:
    """Calls ``on_connected`` once, when the server has answered a stream."""

    def __init__(self, call: Any, callback: Callable[[], None]) -> None:
        self._call = call
        self._callback = callback
        # Re-entrant: the callback may read the stream.
        self._lock = threading.RLock()
        self._done = False
        self._ended = threading.Event()
        add_callback = getattr(call, "add_callback", None)
        if add_callback is not None and add_callback(self._ended.set) is False:
            self._ended.set()
        threading.Thread(target=self.notify, name="spooled-grpc-connected", daemon=True).start()

    def notify(self, *, has_message: bool = False) -> None:
        with self._lock:
            if self._done:
                return
            if not has_message:
                # Blocks until the server answers or the call ends.
                initial = getattr(self._call, "initial_metadata", None)
                if initial is not None and not initial():
                    # Nothing came with the answer: it may be a refusal.
                    self._ended.wait(_REFUSAL_SECONDS)
                    if self._ended.is_set() and self._call.code() != grpc.StatusCode.OK:
                        self._done = True
                        return
            self._done = True
            try:
                self._callback()
            except Exception:
                logger.exception("The on_connected callback failed")


class JobStream:
    """
    Async-like iterator for streaming jobs from the server.

    Example:
        >>> stream = grpc_client.queue.stream_jobs("my-queue", "worker-1")
        >>> for job in stream:
        ...     print(f"Received job: {job.id}")
        >>> stream.cancel()
    """

    def __init__(
        self,
        call: Any,  # grpc.CallIterator
        options: StreamOptions | None = None,
        timeout_seconds: float | None = None,
    ) -> None:
        self._call = call
        self._options = options or StreamOptions()
        self._timeout_seconds = timeout_seconds
        self._cancelled = False
        self._ended = False
        callback = self._options.on_connected
        self._connected = _Connected(call, callback) if callback else None

    def __iter__(self) -> Iterator[GrpcJob]:
        return self

    def _end(self) -> None:
        """Run ``on_end`` once, however the stream finished."""
        if self._ended:
            return
        self._ended = True
        if self._options.on_end:
            self._options.on_end()

    def __next__(self) -> GrpcJob:
        if self._cancelled:
            self._end()
            raise StopIteration

        try:
            proto_job = next(self._call)
            if self._connected:
                self._connected.notify(has_message=True)
            return _proto_job_to_grpc_job(proto_job)
        except StopIteration:
            self._end()
            raise
        except Exception as e:
            if grpc is not None and isinstance(e, grpc.RpcError):
                # cancel() makes a next() that is blocked on the call raise
                # CANCELLED ("Locally cancelled by application!"). The caller
                # asked for that, so the iteration just ends.
                if self._cancelled and _is_local_cancel(e):
                    self._end()
                    raise StopIteration from None
                mapped = _map_grpc_error(e, self._timeout_seconds)
                if self._options.on_error:
                    self._options.on_error(mapped)
                self._end()
                raise mapped from e
            if self._options.on_error:
                self._options.on_error(e)
            self._end()
            raise

    def cancel(self) -> None:
        """Cancel the stream. A loop iterating it ends without an error."""
        self._cancelled = True
        if hasattr(self._call, "cancel"):
            self._call.cancel()


@dataclass
class ProcessRequest:
    """Request for bidirectional streaming."""

    dequeue: GrpcDequeueRequest | None = None
    complete: GrpcCompleteRequest | None = None
    fail: GrpcFailRequest | None = None
    renew_lease: GrpcRenewLeaseRequest | None = None


@dataclass
class ProcessResponse:
    """Response from bidirectional streaming."""

    job: GrpcJob | None = None
    complete: GrpcCompleteResponse | None = None
    fail: GrpcFailResponse | None = None
    renew_lease: GrpcRenewLeaseResponse | None = None
    error: str | None = None
    # ProcessJobs reports lease loss in-band as code ``LEASE_EXPIRED``. Kept
    # separate from ``error`` (which stays ``"<code>: <message>"``) so callers
    # can branch on the code instead of parsing the string.
    error_code: str | None = None


class ProcessJobsStream:
    """
    Bidirectional stream for processing jobs.

    Example:
        >>> stream = grpc_client.queue.process_jobs()
        >>> stream.send(ProcessRequest(dequeue=GrpcDequeueRequest(...)))
        >>> for response in stream.receive():
        ...     if response.job:
        ...         process(response.job)
        ...         stream.send(ProcessRequest(complete=GrpcCompleteRequest(...)))
        >>> stream.end()
    """

    def __init__(
        self,
        call: Any,  # grpc.StreamStreamMultiCallable
        metadata: list[tuple[str, str]],
        timeout_seconds: float | None = None,
        options: StreamOptions | None = None,
    ) -> None:
        self._call = call
        self._metadata = metadata
        self._timeout_seconds = timeout_seconds
        self._options = options or StreamOptions()
        self._request_queue: queue.Queue[Any] = queue.Queue()
        self._response_iterator: Any = None
        self._stream: Any = None
        self._ended = False
        self._server_ended = False
        self._cancelled = False
        self._started = False
        self._connected: _Connected | None = None

    def _ensure_started(self) -> None:
        """Ensure the stream is started."""
        if self._started:
            return

        # Import stubs

        def request_generator() -> Generator[Any, None, None]:
            while True:
                try:
                    req = self._request_queue.get(timeout=1.0)
                    if req is None:  # End signal
                        break
                    yield req
                except queue.Empty:
                    if self._ended:
                        break
                    continue

        kwargs: dict[str, Any] = {"metadata": self._metadata}
        if self._timeout_seconds is not None:
            kwargs["timeout"] = self._timeout_seconds
        self._stream = self._call(request_generator(), **kwargs)
        self._started = True
        if self._options.on_connected:
            self._connected = _Connected(self._stream, self._options.on_connected)

    def send(self, request: ProcessRequest) -> None:
        """Send a request to the server.

        Once the server has ended the stream a request cannot leave any more. That
        is logged as a warning; :meth:`receive` ends or raises the reason.
        """
        if self._server_ended:
            logger.warning(
                "A request was not sent, because the server has ended the stream. A job of this "
                "stream runs again when its lease ends"
            )
            return

        from spooled.grpc.stubs import (
            CompleteRequest,
            DequeueRequest,
            RenewLeaseRequest,
        )
        from spooled.grpc.stubs import (
            ProcessRequest as ProtoProcessRequest,
        )

        self._ensure_started()

        proto_req = ProtoProcessRequest()

        if request.dequeue:
            dequeue_req = DequeueRequest(
                queue_name=request.dequeue.queue_name,
                worker_id=request.dequeue.worker_id,
                batch_size=request.dequeue.batch_size,
            )
            # Left unset (0), the server applies its gRPC default lease.
            if request.dequeue.lease_duration_secs is not None:
                dequeue_req.lease_duration_secs = request.dequeue.lease_duration_secs
            proto_req.dequeue.CopyFrom(dequeue_req)
        elif request.complete:
            complete_req = CompleteRequest(
                job_id=request.complete.job_id,
                worker_id=request.complete.worker_id,
                result=_dict_to_struct(request.complete.result),
                lease_id=request.complete.lease_id,
            )
            proto_req.complete.CopyFrom(complete_req)
        elif request.fail:
            fail_req = _build_fail_request(
                request.fail.job_id,
                request.fail.worker_id,
                request.fail.error,
                request.fail.retry,
                request.fail.lease_id,
            )
            proto_req.fail.CopyFrom(fail_req)
        elif request.renew_lease:
            renew_req = RenewLeaseRequest(
                job_id=request.renew_lease.job_id,
                worker_id=request.renew_lease.worker_id,
                # Left unset (0), the server decides.
                extension_secs=request.renew_lease.extension_secs or 0,
                lease_id=request.renew_lease.lease_id,
            )
            proto_req.renew_lease.CopyFrom(renew_req)

        self._request_queue.put(proto_req)

    def receive(self) -> Generator[ProcessResponse, None, None]:
        """Receive responses from the server."""
        self._ensure_started()

        try:
            for proto_resp in self._stream:
                if self._connected:
                    self._connected.notify(has_message=True)
                response = ProcessResponse()

                which = proto_resp.WhichOneof("response")
                if which == "job":
                    response.job = _proto_job_to_grpc_job(proto_resp.job)
                elif which == "complete":
                    response.complete = GrpcCompleteResponse(success=proto_resp.complete.success)
                elif which == "fail":
                    response.fail = GrpcFailResponse(
                        success=proto_resp.fail.success,
                        will_retry=proto_resp.fail.will_retry,
                        next_retry_delay_secs=proto_resp.fail.next_retry_delay_secs,
                    )
                elif which == "renew_lease":
                    response.renew_lease = GrpcRenewLeaseResponse(
                        success=proto_resp.renew_lease.success,
                        new_expires_at=_timestamp_to_datetime(
                            proto_resp.renew_lease.new_expires_at
                        ),
                    )
                elif which == "error":
                    response.error_code = proto_resp.error.code or None
                    response.error = f"{proto_resp.error.code}: {proto_resp.error.message}"

                yield response

            self._finish()
        except Exception as e:
            self._finish()
            if grpc is not None and isinstance(e, grpc.RpcError):
                # cancel() ends the response stream with CANCELLED. The caller
                # asked for that, so the generator just finishes.
                if self._cancelled and _is_local_cancel(e):
                    return
                mapped = _map_grpc_error(e, self._timeout_seconds)
                if self._options.on_error:
                    self._options.on_error(mapped)
                raise mapped from e
            if self._options.on_error:
                self._options.on_error(e)
            raise
        finally:
            if self._options.on_end:
                self._options.on_end()

    def _finish(self) -> None:
        """The server is done: release the thread that waits for the next request."""
        self._server_ended = True
        self.end()

    def end(self) -> None:
        """Signal that no more requests will be sent."""
        self._ended = True
        self._request_queue.put(None)

    def cancel(self) -> None:
        """Cancel the stream. A ``receive()`` loop ends without an error."""
        self._ended = True
        self._cancelled = True
        self._request_queue.put(None)
        if self._stream and hasattr(self._stream, "cancel"):
            self._stream.cancel()


# ─────────────────────────────────────────────────────────────────────────────
# Service classes
# ─────────────────────────────────────────────────────────────────────────────


class GrpcQueueService:
    """
    gRPC Queue service methods.

    Provides high-performance job queue operations via gRPC.
    """

    def __init__(
        self,
        stub: Any,
        metadata: list[tuple[str, str]],
        timeout_seconds: float = 30.0,
        stream_timeout_seconds: float | None = None,
    ) -> None:
        self._stub = stub
        self._metadata = metadata
        self._timeout_seconds = timeout_seconds
        self._stream_timeout_seconds = stream_timeout_seconds

    def enqueue(
        self,
        queue_name: str,
        payload: dict[str, Any],
        *,
        priority: int = 0,
        max_retries: int | None = None,
        timeout_seconds: int | None = None,
        idempotency_key: str | None = None,
        tags: dict[str, str] | None = None,
        scheduled_at: datetime | None = None,
    ) -> GrpcEnqueueResponse:
        """
        Enqueue a job via gRPC.

        Args:
            queue_name: Name of the queue
            payload: Job payload data
            priority: Job priority (-100 to 100)
            max_retries: Maximum retry attempts
            timeout_seconds: Job timeout in seconds
            idempotency_key: Optional idempotency key
            tags: Optional job tags
            scheduled_at: When to run the job, with a time zone

        Returns:
            GrpcEnqueueResponse with job_id and created flag
        """
        from spooled.grpc.stubs import EnqueueRequest

        request = EnqueueRequest(
            queue_name=queue_name,
            payload=_dict_to_struct(payload),
            priority=priority,
            idempotency_key=idempotency_key or "",
        )
        if max_retries is not None:
            request.max_retries = max_retries
        if timeout_seconds is not None:
            request.timeout_seconds = timeout_seconds

        if tags:
            request.tags.update(tags)
        if scheduled_at is not None:
            request.scheduled_at.FromDatetime(require_time_zone(scheduled_at))

        response = _call_unary(self._stub.Enqueue, request, self._metadata, self._timeout_seconds)
        return GrpcEnqueueResponse(job_id=response.job_id, created=response.created)

    def dequeue(
        self,
        queue_name: str,
        worker_id: str,
        *,
        batch_size: int = 1,
        lease_duration_secs: int | None = None,
    ) -> GrpcDequeueResponse:
        """
        Dequeue jobs via gRPC.

        Args:
            queue_name: Name of the queue
            worker_id: Worker ID
            batch_size: Number of jobs to dequeue
            lease_duration_secs: Lease duration in seconds (5-3600). Omit it to
                use the server's gRPC default, 300 s unless the server is
                configured otherwise.

        Returns:
            GrpcDequeueResponse with list of jobs
        """
        from spooled.grpc.stubs import DequeueRequest

        request = DequeueRequest(
            queue_name=queue_name,
            worker_id=worker_id,
            batch_size=batch_size,
        )
        # proto3 int32: unset is 0, which the server reads as "use the default".
        if lease_duration_secs is not None:
            request.lease_duration_secs = lease_duration_secs

        response = _call_unary(self._stub.Dequeue, request, self._metadata, self._timeout_seconds)
        jobs = [_proto_job_to_grpc_job(job) for job in response.jobs]
        return GrpcDequeueResponse(jobs=jobs)

    def complete(
        self,
        job_id: str,
        worker_id: str,
        result: dict[str, Any] | None = None,
        *,
        lease_id: str,
    ) -> GrpcCompleteResponse:
        """
        Complete a job via gRPC.

        Args:
            job_id: Job ID
            worker_id: Worker ID
            result: Optional result data
            lease_id: Lease fencing token from the dequeued job (required: the
                server rejects settlement without it). The completion succeeds
                only if it matches the job's current lease.

        Returns:
            GrpcCompleteResponse with success flag
        """
        from spooled.grpc.stubs import CompleteRequest

        request = CompleteRequest(
            job_id=job_id,
            worker_id=worker_id,
            result=_dict_to_struct(result),
            lease_id=lease_id,
        )

        response = _call_unary(self._stub.Complete, request, self._metadata, self._timeout_seconds)
        return GrpcCompleteResponse(success=response.success)

    def fail(
        self,
        job_id: str,
        worker_id: str,
        error: str,
        *,
        retry: bool | None = True,
        lease_id: str,
    ) -> GrpcFailResponse:
        """
        Fail a job via gRPC.

        Args:
            job_id: Job ID
            worker_id: Worker ID
            error: Error message
            retry: Whether to retry the job (default True: the server reschedules
                it until ``max_retries`` is used up; False dead-letters it now;
                None leaves the field unset, which the server treats like True)
            lease_id: Lease fencing token from the dequeued job (required: the
                server rejects settlement without it). The failure succeeds only
                if it matches the job's current lease.

        Returns:
            GrpcFailResponse with success flag and retry info
        """
        request = _build_fail_request(job_id, worker_id, error, retry, lease_id)

        response = _call_unary(self._stub.Fail, request, self._metadata, self._timeout_seconds)
        return GrpcFailResponse(
            success=response.success,
            will_retry=response.will_retry,
            next_retry_delay_secs=response.next_retry_delay_secs,
        )

    def release(self, job_id: str, worker_id: str, *, lease_id: str) -> GrpcReleaseResponse:
        """
        Give a claimed job back without running it (backend 0.1.134+).

        It can be claimed again at once and no retry is counted.

        Args:
            job_id: Job ID
            worker_id: Worker ID
            lease_id: Lease fencing token from the dequeued job

        Returns:
            GrpcReleaseResponse with a success flag

        Raises:
            ConflictError: ``LEASE_EXPIRED``, this worker does not hold the job
                any more.
            ServerError: among others, from an older server, which has no
                ``Release`` (gRPC ``UNIMPLEMENTED``).

        Example:
            >>> for job in grpc_client.queue.dequeue("q", "worker-1").jobs:
            ...     grpc_client.queue.release(job.id, "worker-1", lease_id=job.lease_id)
        """
        from spooled.grpc.stubs import ReleaseRequest

        request = ReleaseRequest(job_id=job_id, worker_id=worker_id, lease_id=lease_id)
        response = _call_unary(self._stub.Release, request, self._metadata, self._timeout_seconds)
        return GrpcReleaseResponse(success=response.success)

    def renew_lease(
        self,
        job_id: str,
        worker_id: str,
        extension_secs: int | None = None,
        *,
        lease_id: str,
    ) -> GrpcRenewLeaseResponse:
        """
        Renew a job's lease via gRPC.

        Args:
            job_id: Job ID
            worker_id: Worker ID
            extension_secs: Length of the renewed lease in seconds (5-3600).
                Omitted, the job keeps the length its lease has; servers up to
                0.1.131 use their gRPC default, 300 s, instead
            lease_id: Lease fencing token from the dequeued job (required: the
                server rejects renewal without it). The renewal succeeds only
                if it matches the job's current lease.

        Returns:
            GrpcRenewLeaseResponse with success flag and new expiration
        """
        from spooled.grpc.stubs import RenewLeaseRequest

        request = RenewLeaseRequest(
            job_id=job_id,
            worker_id=worker_id,
            extension_secs=extension_secs or 0,
            lease_id=lease_id,
        )

        response = _call_unary(
            self._stub.RenewLease, request, self._metadata, self._timeout_seconds
        )
        return GrpcRenewLeaseResponse(
            success=response.success,
            new_expires_at=_timestamp_to_datetime(response.new_expires_at),
        )

    def get_job(self, job_id: str) -> GrpcGetJobResponse:
        """
        Get a job by ID via gRPC.

        Args:
            job_id: Job ID

        Returns:
            GrpcGetJobResponse with job data
        """
        from spooled.grpc.stubs import GetJobRequest

        request = GetJobRequest(job_id=job_id)
        response = _call_unary(self._stub.GetJob, request, self._metadata, self._timeout_seconds)

        job = None
        if response.HasField("job"):
            job = _proto_job_to_grpc_job(response.job)

        return GrpcGetJobResponse(job=job)

    def get_queue_stats(self, queue_name: str) -> GrpcQueueStats:
        """
        Get queue statistics via gRPC.

        Args:
            queue_name: Queue name

        Returns:
            GrpcQueueStats with queue statistics
        """
        from spooled.grpc.stubs import GetQueueStatsRequest

        request = GetQueueStatsRequest(queue_name=queue_name)
        response = _call_unary(
            self._stub.GetQueueStats, request, self._metadata, self._timeout_seconds
        )

        return GrpcQueueStats(
            queue_name=response.queue_name,
            pending=response.pending,
            scheduled=response.scheduled,
            processing=response.processing,
            completed=response.completed,
            failed=response.failed,
            deadletter=response.deadletter,
            total=response.total,
            max_age_ms=response.max_age_ms,
        )

    def stream_jobs(
        self,
        queue_name: str,
        worker_id: str,
        *,
        lease_duration_secs: int | None = None,
        options: StreamOptions | None = None,
    ) -> JobStream:
        """
        Stream jobs from a queue (server-side streaming).

        This opens a persistent connection to the server and receives jobs
        as they become available.

        Args:
            queue_name: Name of the queue
            worker_id: Worker ID
            lease_duration_secs: Lease duration for claimed jobs (5-3600). Omit
                it to use the server's gRPC default, 300 s unless the server is
                configured otherwise.
            options: Stream options for callbacks

        Returns:
            JobStream that yields jobs as they arrive

        Example:
            >>> stream = grpc_client.queue.stream_jobs("my-queue", "worker-1")
            >>> for job in stream:
            ...     print(f"Processing: {job.id}")
            ...     # Process job...
            ...     grpc_client.queue.complete(job.id, "worker-1", lease_id=job.lease_id)
            >>> stream.cancel()
        """
        from spooled.grpc.stubs import StreamJobsRequest

        request = StreamJobsRequest(queue_name=queue_name, worker_id=worker_id)
        # proto3 int32: unset is 0, which the server reads as "use the default".
        if lease_duration_secs is not None:
            request.lease_duration_secs = lease_duration_secs

        kwargs: dict[str, Any] = {"metadata": self._metadata}
        if self._stream_timeout_seconds is not None:
            kwargs["timeout"] = self._stream_timeout_seconds
        call = self._stub.StreamJobs(request, **kwargs)

        return JobStream(call, options, self._stream_timeout_seconds)

    def process_jobs(self, options: StreamOptions | None = None) -> ProcessJobsStream:
        """
        Open a bidirectional stream for processing jobs.

        This allows sending requests and receiving responses over a single
        persistent connection.

        Args:
            options: Stream options for callbacks

        Returns:
            ProcessJobsStream for bidirectional communication

        Example:
            >>> stream = grpc_client.queue.process_jobs()
            >>>
            >>> # Request jobs
            >>> stream.send(ProcessRequest(dequeue=GrpcDequeueRequest(
            ...     queue_name="my-queue",
            ...     worker_id="worker-1",
            ...     batch_size=5,
            ... )))
            >>>
            >>> # Process responses
            >>> for response in stream.receive():
            ...     if response.job:
            ...         # Process the job
            ...         stream.send(ProcessRequest(complete=GrpcCompleteRequest(
            ...             job_id=response.job.id,
            ...             worker_id="worker-1",
            ...             lease_id=response.job.lease_id,
            ...         )))
            ...     elif response.error:
            ...         print(f"Error: {response.error}")
            >>>
            >>> stream.end()
        """
        return ProcessJobsStream(
            self._stub.ProcessJobs,
            self._metadata,
            self._stream_timeout_seconds,
            options,
        )


class GrpcWorkersService:
    """
    gRPC Workers service methods.

    Provides worker registration, heartbeat, and deregistration via gRPC.
    """

    def __init__(
        self, stub: Any, metadata: list[tuple[str, str]], timeout_seconds: float = 30.0
    ) -> None:
        self._stub = stub
        self._metadata = metadata
        self._timeout_seconds = timeout_seconds

    def register(
        self,
        queue_name: str,
        hostname: str,
        *,
        worker_type: str = "python",
        max_concurrency: int = 5,
        version: str = __version__,
        metadata: dict[str, str] | None = None,
        worker_id: str | None = None,
    ) -> GrpcRegisterWorkerResponse:
        """
        Register a worker via gRPC.

        Args:
            queue_name: Queue to process jobs from
            hostname: Worker hostname
            worker_type: Worker type identifier
            max_concurrency: Maximum concurrent jobs
            version: Worker version
            metadata: Additional worker metadata
            worker_id: Optional stable worker id (1-128 characters: letters,
                digits, ``-``, ``_``, ``.``). Registering the same id again
                after a restart updates that worker instead of adding one, so
                it does not count twice against the plan's worker limit.
                Omitted: the server assigns a new id. An id another
                organization uses raises ``ConflictError`` (ALREADY_EXISTS).

        Returns:
            GrpcRegisterWorkerResponse with worker_id and timing info
        """
        from spooled.grpc.stubs import RegisterWorkerRequest

        request = RegisterWorkerRequest(
            queue_name=queue_name,
            hostname=hostname,
            worker_type=worker_type,
            max_concurrency=max_concurrency,
            version=version,
        )

        if metadata:
            request.metadata.update(metadata)
        if worker_id:
            request.worker_id = worker_id

        response = _call_unary(self._stub.Register, request, self._metadata, self._timeout_seconds)
        return GrpcRegisterWorkerResponse(
            worker_id=response.worker_id,
            lease_duration_secs=response.lease_duration_secs,
            heartbeat_interval_secs=response.heartbeat_interval_secs,
        )

    def heartbeat(
        self,
        worker_id: str,
        *,
        current_jobs: int = 0,
        status: str = "healthy",
        metadata: dict[str, str] | None = None,
    ) -> GrpcHeartbeatResponse:
        """
        Send worker heartbeat via gRPC.

        Args:
            worker_id: Worker ID
            current_jobs: Number of jobs currently processing
            status: Worker status
            metadata: Additional heartbeat metadata

        Returns:
            GrpcHeartbeatResponse with acknowledgment and drain signal
        """
        from spooled.grpc.stubs import HeartbeatRequest

        request = HeartbeatRequest(
            worker_id=worker_id,
            current_jobs=current_jobs,
            status=status,
        )

        if metadata:
            request.metadata.update(metadata)

        response = _call_unary(self._stub.Heartbeat, request, self._metadata, self._timeout_seconds)
        return GrpcHeartbeatResponse(
            acknowledged=response.acknowledged,
            should_drain=response.should_drain,
        )

    def deregister(self, worker_id: str) -> GrpcDeregisterResponse:
        """
        Deregister a worker via gRPC.

        Args:
            worker_id: Worker ID to deregister

        Returns:
            GrpcDeregisterResponse with success flag
        """
        from spooled.grpc.stubs import DeregisterRequest

        request = DeregisterRequest(worker_id=worker_id)
        response = _call_unary(
            self._stub.Deregister, request, self._metadata, self._timeout_seconds
        )
        return GrpcDeregisterResponse(success=response.success)


# ─────────────────────────────────────────────────────────────────────────────
# Main client class
# ─────────────────────────────────────────────────────────────────────────────


def _grpc_address_is_local(address: str) -> bool:
    """Whether ``host:port`` points at the local machine (so TLS defaults to off).

    ``[::1]:50051`` must be recognised too: splitting on the first ``:`` would
    read its host as ``[`` and send TLS to a local plaintext server.
    """
    if address.startswith("["):
        host = address[1 : address.find("]")] if "]" in address else address
    else:
        host = address.rsplit(":", 1)[0] if ":" in address else address
    return host.lower() in ("localhost", "127.0.0.1", "::1")


class SpooledGrpcClient:
    """
    gRPC client for Spooled API.

    Provides high-performance communication with the Spooled API using gRPC.
    Supports unary calls, server-side streaming, and bidirectional streaming.

    Note: Requires the 'grpc' extra: pip install "spooled[grpc]"

    Example:
        >>> from spooled.grpc import SpooledGrpcClient
        >>>
        >>> grpc_client = SpooledGrpcClient(
        ...     address="grpc.spooled.cloud:443",
        ...     api_key="sp_live_...",
        ... )
        >>>
        >>> # Wait for connection
        >>> grpc_client.wait_for_ready(timeout=5.0)
        >>>
        >>> # Enqueue a job
        >>> result = grpc_client.queue.enqueue(
        ...     queue_name="emails",
        ...     payload={"to": "user@example.com"},
        ... )
        >>> print(f"Job ID: {result.job_id}")
        >>>
        >>> # Stream jobs (server-side streaming)
        >>> for job in grpc_client.queue.stream_jobs("my-queue", "worker-1"):
        ...     print(f"Received: {job.id}")
        ...     grpc_client.queue.complete(job.id, "worker-1", lease_id=job.lease_id)
        >>>
        >>> grpc_client.close()
    """

    def __init__(
        self,
        address: str,
        api_key: str,
        *,
        use_tls: bool | None = None,
        root_certificates: bytes | None = None,
        options: list[tuple[str, Any]] | None = None,
        timeout: float = 30.0,
        stream_timeout: float | None = None,
    ) -> None:
        """
        Initialize gRPC client.

        Args:
            address: gRPC server address (host:port)
            api_key: API key for authentication
            use_tls: Whether to use TLS. If None, auto-detect from address.
            root_certificates: Custom root certificates for TLS
            options: Additional gRPC channel options
            timeout: Default per-call timeout in seconds
            stream_timeout: Optional timeout for long-lived streaming RPCs. Defaults to no deadline.
        """
        if not HAS_GRPC:
            raise ImportError('grpcio package required. Install with: pip install "spooled[grpc]"')

        self._address = address
        self._api_key = api_key
        self._timeout = timeout

        # Auto-detect TLS based on address
        if use_tls is None:
            use_tls = not _grpc_address_is_local(address)

        self._use_tls = use_tls

        # Create metadata with API key
        self._metadata = [("x-api-key", api_key)]

        # Create channel
        channel_options = options or []
        if use_tls:
            credentials = grpc.ssl_channel_credentials(root_certificates=root_certificates)
            self._channel = grpc.secure_channel(address, credentials, options=channel_options)
        else:
            self._channel = grpc.insecure_channel(address, options=channel_options)

        # Create service stubs (generated code without type annotations)
        from spooled.grpc.stubs import QueueServiceStub, WorkerServiceStub

        self._queue_stub = QueueServiceStub(self._channel)  # type: ignore[no-untyped-call]
        self._worker_stub = WorkerServiceStub(self._channel)  # type: ignore[no-untyped-call]

        # Create service instances
        self._queue = GrpcQueueService(
            self._queue_stub, self._metadata, self._timeout, stream_timeout
        )
        self._workers = GrpcWorkersService(self._worker_stub, self._metadata, self._timeout)

    @property
    def queue(self) -> GrpcQueueService:
        """Queue service methods."""
        return self._queue

    @property
    def workers(self) -> GrpcWorkersService:
        """Workers service methods."""
        return self._workers

    def wait_for_ready(self, timeout: float = 5.0) -> bool:
        """
        Wait for the channel to be ready.

        Args:
            timeout: Timeout in seconds

        Returns:
            True if ready, False if timeout
        """
        try:
            grpc.channel_ready_future(self._channel).result(timeout=timeout)
            return True
        except grpc.FutureTimeoutError:
            return False

    def get_state(self, try_to_connect: bool = False) -> str:
        """
        Get the current connection state.

        Args:
            try_to_connect: Whether to initiate connection if idle

        Returns:
            Connection state string
        """
        state = self._channel._channel.check_connectivity_state(try_to_connect)
        state_names = {
            0: "idle",
            1: "connecting",
            2: "ready",
            3: "transient_failure",
            4: "shutdown",
        }
        return state_names.get(state, "unknown")

    def close(self) -> None:
        """Close the gRPC channel."""
        self._channel.close()

    def __enter__(self) -> SpooledGrpcClient:
        return self

    def __exit__(self, *args: Any) -> None:
        self.close()
