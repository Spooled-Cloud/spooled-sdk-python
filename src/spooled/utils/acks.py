"""What the answers to an ack (complete, fail, heartbeat) mean.

Acks are fenced by the lease: the server carries out one and refuses the rest.
When the answer to a request got lost, the refusal of its repeat is the proof
that the first one worked.
"""

from __future__ import annotations

from typing import Literal

import httpx

from spooled.errors import (
    ConflictError,
    NetworkError,
    NotFoundError,
    ServerError,
    SpooledError,
    TimeoutError,
    is_foreign_answer,
    is_lease_expired,
)

AckOperation = Literal["complete", "fail", "release"]

# Errors from before a request leaves.
_NEVER_SENT = (
    httpx.ConnectError,
    httpx.ConnectTimeout,
    httpx.PoolTimeout,
    httpx.ProxyError,
    httpx.UnsupportedProtocol,
)


def is_lease_lost(error: BaseException) -> bool:
    """The worker does not hold the job any more.

    409 ``LEASE_EXPIRED``, or the 404 that servers up to 0.1.131 answer once the
    job went back to the queue.
    """
    return not is_foreign_answer(error) and (
        is_lease_expired(error) or isinstance(error, NotFoundError)
    )


def cannot_release(error: BaseException) -> bool:
    """The server has no way to give a job back (backend before 0.1.134).

    That is a 404 which is not its answer about a job, "Resource not found".
    """
    return isinstance(error, NotFoundError) and not any(
        text in error.message.lower() for text in ("resource not found", "job not found")
    )


def is_no_verdict(error: BaseException) -> bool:
    """The answer does not say what became of an ack, so it has to be sent again.

    It came from something in front of the API, or it cannot be read. A 413 counts
    whoever sent it: a proxy that finds the request too large will find so again.
    """
    return isinstance(error, SpooledError) and (
        (is_foreign_answer(error) and error.status_code != 413) or error.code == "INVALID_RESPONSE"
    )


def may_have_arrived(error: BaseException) -> bool:
    """Whether the server may have carried out a request that ended in ``error``.

    Not after a refused connection, and not after a 429. A success that cannot be
    read may have been cut short on the way.
    """
    if isinstance(error, (NetworkError, TimeoutError)):
        return not isinstance(error.__cause__, _NEVER_SENT)
    return isinstance(error, ServerError) or (
        isinstance(error, SpooledError) and 200 <= error.status_code < 300
    )


def is_recorded(operation: AckOperation, error: BaseException, sent_before: bool) -> bool:
    """Whether ``error`` proves that an earlier try of the same ack got through.

    ``sent_before``: an earlier try may have reached the server, but its answer
    got lost. Without one the job was settled by somebody else, for example by a
    later run of the same worker.
    """
    if not sent_before:
        return False
    conflict = error.message.lower() if isinstance(error, ConflictError) else ""
    if operation == "release":
        # A job that was given back is not held, so the second try is refused.
        return is_lease_expired(error)
    if operation == "complete":
        return "already completed" in conflict
    # Recording a failure takes the job away from the worker, so the answer to a
    # second ``fail`` is the one for a job the worker does not hold.
    return is_lease_lost(error) or "already failed" in conflict or "already deadletter" in conflict
