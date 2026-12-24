"""
Spooled Cloud Python SDK

Official Python SDK for the Spooled Cloud job queue service.

Example:
    >>> from spooled import SpooledClient
    >>> client = SpooledClient(api_key="sp_live_...")
    >>> result = client.jobs.create({
    ...     "queue_name": "emails",
    ...     "payload": {"to": "user@example.com"},
    ... })
    >>> print(f"Created job: {result.id}")
"""

from typing import TYPE_CHECKING

from spooled._version import __version__
from spooled.config import (
    CircuitBreakerConfig,
    RetryConfig,
    SpooledClientConfig,
)
from spooled.errors import (
    AuthenticationError,
    AuthorizationError,
    CircuitBreakerOpenError,
    ConflictError,
    JobAbortedError,
    NetworkError,
    NotFoundError,
    PayloadTooLargeError,
    QuotaExceededError,
    RateLimitError,
    ServerError,
    SpooledError,
    TimeoutError,
    UnsupportedOperationError,
    ValidationError,
    is_lease_expired,
    is_spooled_error,
)
from spooled.webhook_signature import verify_webhook_signature

if TYPE_CHECKING:
    from spooled.async_client import AsyncSpooledClient, create_async_client
    from spooled.client import SpooledClient, create_client
    from spooled.grpc.client import SpooledGrpcClient
    from spooled.realtime.unified import SpooledRealtime
    from spooled.worker import AsyncSpooledWorker, SpooledWorker

__all__ = [
    # Version
    "__version__",
    # Configuration
    "SpooledClientConfig",
    "RetryConfig",
    "CircuitBreakerConfig",
    # Errors
    "SpooledError",
    "AuthenticationError",
    "AuthorizationError",
    "NotFoundError",
    "ConflictError",
    "ValidationError",
    "PayloadTooLargeError",
    "RateLimitError",
    "QuotaExceededError",
    "UnsupportedOperationError",
    "ServerError",
    "NetworkError",
    "TimeoutError",
    "CircuitBreakerOpenError",
    "JobAbortedError",
    "is_spooled_error",
    "is_lease_expired",
    # Clients
    "SpooledClient",
    "AsyncSpooledClient",
    "create_client",
    "create_async_client",
    # Worker
    "SpooledWorker",
    "AsyncSpooledWorker",
    # gRPC
    "SpooledGrpcClient",
    # Realtime
    "SpooledRealtime",
    # Webhooks
    "verify_webhook_signature",
]


# Imported on first use, so that a program pays only for what it needs and the
# optional extras stay optional.
_LAZY = {
    "SpooledClient": "spooled.client",
    "create_client": "spooled.client",
    "AsyncSpooledClient": "spooled.async_client",
    "create_async_client": "spooled.async_client",
    "SpooledWorker": "spooled.worker",
    "AsyncSpooledWorker": "spooled.worker",
    "SpooledGrpcClient": "spooled.grpc.client",
    "SpooledRealtime": "spooled.realtime.unified",
}

# Hidden from type checkers: they see the imports above, and a misspelled name.
if not TYPE_CHECKING:

    def __getattr__(name):
        """Lazy import for clients, workers, gRPC, and realtime."""
        if name not in _LAZY:
            raise AttributeError(f"module {__name__!r} has no attribute {name!r}")
        from importlib import import_module

        return getattr(import_module(_LAZY[name]), name)
