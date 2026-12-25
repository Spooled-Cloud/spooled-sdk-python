"""
Spooled Client (synchronous)

Main entry point for the Spooled SDK.
"""

from __future__ import annotations

import threading
import time
from typing import TYPE_CHECKING, Any, Literal

from spooled.config import (
    ResolvedConfig,
    SpooledClientConfig,
    merge_client_config,
    resolve_config,
    validate_config,
)
from spooled.errors import AuthenticationError, UnsupportedOperationError
from spooled.resources.admin import AdminResource
from spooled.resources.api_keys import ApiKeysResource
from spooled.resources.auth import AuthResource
from spooled.resources.billing import BillingResource
from spooled.resources.dashboard import DashboardResource
from spooled.resources.health import HealthResource
from spooled.resources.ingest import IngestResource
from spooled.resources.jobs import JobsResource
from spooled.resources.metrics import MetricsResource
from spooled.resources.organizations import OrganizationsResource
from spooled.resources.queues import QueuesResource
from spooled.resources.schedules import SchedulesResource
from spooled.resources.webhooks import WebhooksResource
from spooled.resources.workers import WorkersResource
from spooled.resources.workflows import WorkflowsResource
from spooled.utils.circuit_breaker import create_circuit_breaker
from spooled.utils.http import create_http_client
from spooled.utils.jwt import decode_jwt_exp, jwt_needs_refresh

if TYPE_CHECKING:
    from spooled.grpc.client import SpooledGrpcClient
    from spooled.realtime.unified import SpooledRealtime
    from spooled.types.common import RateLimitInfo


class SpooledClient:
    """
    Spooled Cloud SDK Client (synchronous).

    Example:
        >>> from spooled import SpooledClient
        >>> client = SpooledClient(api_key="sp_live_...")
        >>>
        >>> # Create a job
        >>> result = client.jobs.create({
        ...     "queue_name": "my-queue",
        ...     "payload": {"message": "Hello, World!"}
        ... })
        >>>
        >>> # List queues
        >>> queues = client.queues.list()

    Using as context manager:
        >>> with SpooledClient(api_key="sp_live_...") as client:
        ...     job = client.jobs.create({"queue_name": "test", "payload": {}})
    """

    def __init__(
        self,
        api_key: str | None = None,
        *,
        access_token: str | None = None,
        refresh_token: str | None = None,
        admin_key: str | None = None,
        base_url: str | None = None,
        timeout: float | None = None,
        debug: bool = False,
        config: SpooledClientConfig | None = None,
        **kwargs: Any,
    ) -> None:
        """
        Initialize the Spooled client.

        Args:
            api_key: API key for authentication (sp_live_...)
            access_token: JWT access token (alternative to api_key)
            refresh_token: JWT refresh token for auto-refresh
            admin_key: Admin key for admin operations
            base_url: API base URL (default: https://api.spooled.cloud)
            timeout: Request timeout in seconds
            debug: Enable debug logging
            config: Full configuration object (overrides other params)
        """
        # Build config from params or use provided config
        if config is not None:
            self._config = resolve_config(config)
        else:
            config_params: dict[str, Any] = {
                "api_key": api_key,
                "access_token": access_token,
                "refresh_token": refresh_token,
                "admin_key": admin_key,
                "debug": debug,
                **kwargs,
            }
            if base_url is not None:
                config_params["base_url"] = base_url
            if timeout is not None:
                config_params["timeout"] = timeout

            # Remove None values
            config_params = {k: v for k, v in config_params.items() if v is not None}
            self._config = resolve_config(SpooledClientConfig(**config_params))

        validate_config(self._config)

        # Create circuit breaker
        self._circuit_breaker = create_circuit_breaker(self._config.circuit_breaker)

        # Create HTTP client
        self._http = create_http_client(self._config, self._circuit_breaker)

        # Token refresh state
        self._refresh_promise: str | None = None
        self._token_expires_at: float | None = None

        # Cached realtime JWT (exchanged from an API key). Reused across
        # (re)connects until near expiry so reconnect storms don't hammer the
        # login endpoint. Guarded by a lock because realtime reconnects run on
        # background threads.
        self._jwt_lock = threading.Lock()
        self._cached_jwt: str | None = None
        self._cached_jwt_exp: float | None = None

        # Set up token refresh if using JWT
        if (
            self._config.access_token
            and self._config.refresh_token
            and self._config.auto_refresh_token
        ):
            self._http.set_refresh_token_fn(self._refresh_access_token)

        # Create resource instances
        self._auth = AuthResource(self._http)
        self._jobs = JobsResource(self._http)
        self._queues = QueuesResource(self._http)
        self._workers = WorkersResource(self._http)
        self._schedules = SchedulesResource(self._http)
        self._workflows = WorkflowsResource(self._http)
        self._webhooks = WebhooksResource(self._http)
        self._api_keys = ApiKeysResource(self._http)
        self._organizations = OrganizationsResource(self._http)
        self._billing = BillingResource(self._http)
        self._dashboard = DashboardResource(self._http)
        self._health = HealthResource(self._http)
        self._metrics = MetricsResource(self._http)
        self._admin = AdminResource(self._http, self._config.admin_key)
        self._ingest = IngestResource(self._http)

        # Lazy-loaded gRPC client
        self._grpc: SpooledGrpcClient | None = None

        if self._config.debug_fn:
            self._config.debug_fn(
                "SpooledClient initialized",
                {
                    "base_url": self._config.base_url,
                    "has_api_key": bool(self._config.api_key),
                    "has_access_token": bool(self._config.access_token),
                },
            )

    # Resource properties

    @property
    def auth(self) -> AuthResource:
        """Authentication operations."""
        return self._auth

    @property
    def jobs(self) -> JobsResource:
        """Job operations."""
        return self._jobs

    @property
    def queues(self) -> QueuesResource:
        """Queue operations."""
        return self._queues

    @property
    def workers(self) -> WorkersResource:
        """Worker operations."""
        return self._workers

    @property
    def schedules(self) -> SchedulesResource:
        """Schedule operations."""
        return self._schedules

    @property
    def workflows(self) -> WorkflowsResource:
        """Workflow operations."""
        return self._workflows

    @property
    def webhooks(self) -> WebhooksResource:
        """Outgoing webhook operations."""
        return self._webhooks

    @property
    def api_keys(self) -> ApiKeysResource:
        """API key operations."""
        return self._api_keys

    @property
    def organizations(self) -> OrganizationsResource:
        """Organization operations."""
        return self._organizations

    @property
    def billing(self) -> BillingResource:
        """Billing operations."""
        return self._billing

    @property
    def dashboard(self) -> DashboardResource:
        """Dashboard operations."""
        return self._dashboard

    @property
    def health(self) -> HealthResource:
        """Health endpoints (public)."""
        return self._health

    @property
    def metrics(self) -> MetricsResource:
        """Prometheus metrics (``GET /metrics``; needs the server's metrics token)."""
        return self._metrics

    @property
    def admin(self) -> AdminResource:
        """Admin endpoints (requires admin_key)."""
        return self._admin

    @property
    def rate_limit(self) -> RateLimitInfo | None:
        """Rate-limit state from the most recent API response.

        The API sends ``X-RateLimit-Limit``, ``X-RateLimit-Remaining``,
        ``X-RateLimit-Reset`` (Unix seconds) and ``X-RateLimit-Scope`` on every
        response; this is the latest set seen by this client (``None`` before
        the first response). Shared by everything using this client.
        """
        return self._http.rate_limit

    @property
    def ingest(self) -> IngestResource:
        """Webhook ingestion endpoints."""
        return self._ingest

    @property
    def grpc(self) -> SpooledGrpcClient:
        """
        Get gRPC client (lazy-loaded).

        The gRPC client is created on first access, from ``grpc_address``,
        ``grpc_use_tls``, ``grpc_root_certificates`` and ``timeout`` of this
        client. It needs an API key.

        Example:
            >>> job = client.grpc.queue.enqueue(
            ...     queue_name="test",
            ...     payload={"task": "process"}
            ... )
        """
        if self._grpc is None:
            if not self._config.api_key:
                raise UnsupportedOperationError(
                    "The gRPC API takes an API key, not an access token. "
                    "Create the client with api_key=... to use client.grpc"
                )
            try:
                from spooled.grpc.client import SpooledGrpcClient
            except ImportError as e:
                raise ImportError(
                    'gRPC package required. Install with: pip install "spooled[grpc]"'
                ) from e

            # A different host and port from the REST API, so it is not derived from
            # base_url (default: grpc.spooled.cloud:443, as in the other SDKs).
            self._grpc = SpooledGrpcClient(
                address=self._config.grpc_address,
                api_key=self._config.api_key,
                use_tls=self._config.grpc_use_tls,
                root_certificates=self._config.grpc_root_certificates,
                timeout=self._config.timeout,
            )

        return self._grpc

    def realtime(
        self,
        type: Literal["websocket", "sse"] = "websocket",
        auto_reconnect: bool = True,
        max_reconnect_attempts: int | None = None,
        reconnect_delay: float = 1.0,
        max_reconnect_delay: float = 30.0,
        retry_first_connect: bool = False,
    ) -> SpooledRealtime:
        """
        Create a unified realtime client.

        The realtime client provides a common interface for both WebSocket
        and SSE connections, matching the Node.js SDK API.

        Args:
            type: Connection type ('websocket' or 'sse')
            auto_reconnect: Whether to automatically reconnect on disconnect
            max_reconnect_attempts: Failed attempts in a row after which the client
                gives up. By default it goes on until ``disconnect()``
            reconnect_delay: Base delay between reconnection attempts (seconds)
            max_reconnect_delay: Maximum delay between reconnection attempts
            retry_first_connect: Go on trying in the background when the first
                ``connect()`` fails. Otherwise it raises and the client stops

        Returns:
            SpooledRealtime client instance

        Example:
            >>> realtime = client.realtime(type="websocket")
            >>>
            >>> @realtime.on("job.created")
            ... def on_job_created(data):
            ...     print(f"Job created: {data}")
            >>>
            >>> realtime.connect()
            >>> realtime.subscribe(SubscriptionFilter(queue="emails"))
        """
        try:
            from spooled.realtime._core import is_final
            from spooled.realtime.unified import (
                SpooledRealtime,
                SpooledRealtimeOptions,
            )
        except ImportError as e:
            raise ImportError(
                'Realtime packages required. Install with: pip install "spooled[realtime]"'
            ) from e

        # Get an initial JWT (fails fast on auth errors at call time).
        # With ``retry_first_connect`` an API that is away is no reason to fail:
        # the connection asks for the token again on every attempt.
        try:
            token = self.get_jwt_token()
        except Exception as e:
            if not retry_first_connect or is_final(e):
                raise
            token = ""

        options = SpooledRealtimeOptions(
            base_url=self._config.base_url,
            ws_url=self._config.ws_url,
            token=token,
            type=type,
            auto_reconnect=auto_reconnect,
            max_reconnect_attempts=max_reconnect_attempts,
            reconnect_delay=reconnect_delay,
            max_reconnect_delay=max_reconnect_delay,
            retry_first_connect=retry_first_connect,
            debug=self._config.debug_fn,
            # Each (re)connect mints a token via the cached exchange rather than
            # reusing the short-lived one captured above, so long-lived streams
            # survive token expiry without re-logging-in on every reconnect.
            token_provider=self.get_jwt_token,
            on_token_refused=lambda: self.get_jwt_token(force_refresh=True),
        )

        return SpooledRealtime(options)

    def with_options(
        self,
        *,
        api_key: str | None = None,
        access_token: str | None = None,
        refresh_token: str | None = None,
        admin_key: str | None = None,
        base_url: str | None = None,
        timeout: float | None = None,
        debug: bool | None = None,
        **kwargs: Any,
    ) -> SpooledClient:
        """
        Create a new client with modified options.

        Returns a new SpooledClient instance with the specified options
        merged with the current configuration.

        Args:
            api_key: Override API key. Replaces the current access and refresh token too
            access_token: Override access token. Replaces the current API key and
                refresh token too
            refresh_token: Override refresh token
            admin_key: Override admin key
            base_url: Override base URL
            timeout: Override timeout
            debug: Override debug flag
            **kwargs: Any other ``SpooledClientConfig`` field to override
                (``headers``, ``retry``, ``circuit_breaker``, ``ws_url``,
                ``grpc_address``, ``connect_timeout``, ``user_agent``, ...)

        Returns:
            New SpooledClient instance

        Example:
            >>> # Create client with debug enabled
            >>> debug_client = client.with_options(debug=True)
            >>>
            >>> # Create client with different API key
            >>> other_client = client.with_options(api_key="sp_live_other")
        """
        overrides: dict[str, Any] = {
            "api_key": api_key,
            "access_token": access_token,
            "refresh_token": refresh_token,
            "admin_key": admin_key,
            "base_url": base_url,
            "timeout": timeout,
            "debug": debug,
            **kwargs,
        }

        # Carry over the whole current configuration (headers, retry, circuit
        # breaker, user agent, timeouts, gRPC address, WebSocket URL), not just
        # the credentials: an allow-list here silently reset everything else.
        return SpooledClient(config=merge_client_config(self._config, overrides))

    # Token management

    def get_jwt_token(self, *, force_refresh: bool = False) -> str:
        """Get or acquire a JWT token for realtime connections.

        The token is for the realtime transport only: it is never installed as
        the REST client's bearer, so an API-key client keeps authenticating its
        REST calls with the key (a JWT swapped in here expired after 24 h with
        nothing to renew it).

        A statically configured ``access_token`` is returned as-is; when a
        ``refresh_token`` is also configured it is renewed shortly before it
        expires. When only an API key is available, the JWT obtained from
        ``/auth/login`` is cached and reused across (re)connects until it is
        near expiry (decoded from the token's ``exp`` claim, refreshed ~60s
        early). This keeps reconnect storms from repeatedly hitting the login
        rate limiter. Pass ``force_refresh=True`` to bypass the cache, e.g.
        after the server rejects the current token on a WebSocket handshake.
        """
        # A user-supplied access token is used as-is, renewed only when we can.
        if self._config.access_token:
            self._refresh_static_token_if_due(force=force_refresh)
            return self._config.access_token

        if not self._config.api_key:
            raise AuthenticationError("No authentication method available")

        with self._jwt_lock:
            if (
                not force_refresh
                and self._cached_jwt is not None
                and not jwt_needs_refresh(self._cached_jwt_exp, time.time())
            ):
                return self._cached_jwt

            response = self.auth.login({"api_key": self._config.api_key})
            self._cached_jwt = response.access_token
            self._cached_jwt_exp = decode_jwt_exp(response.access_token)
            return self._cached_jwt

    def _refresh_static_token_if_due(self, *, force: bool = False) -> None:
        """Renew a configured access token that is about to expire (needs a refresh token)."""
        config = self._config
        if not (config.access_token and config.refresh_token and config.auto_refresh_token):
            return
        exp = decode_jwt_exp(config.access_token)
        if force or (exp is not None and jwt_needs_refresh(exp, time.time())):
            self._http.refresh_now()

    def _refresh_access_token(self) -> str:
        """Refresh the access token."""
        if not self._config.refresh_token:
            raise AuthenticationError("No refresh token available")

        response = self.auth.refresh({"refresh_token": self._config.refresh_token})
        self._http.set_auth_token(response.access_token)
        self._config.access_token = response.access_token

        if self._config.debug_fn:
            self._config.debug_fn("Token refreshed successfully", None)

        return response.access_token

    # Configuration access

    def get_config(self) -> ResolvedConfig:
        """Get current configuration (read-only)."""
        return self._config

    def get_circuit_breaker_stats(self) -> dict[str, Any]:
        """Get circuit breaker statistics."""
        return self._circuit_breaker.get_stats()

    def reset_circuit_breaker(self) -> None:
        """Reset the circuit breaker."""
        self._circuit_breaker.reset()

    # Context manager

    def close(self) -> None:
        """Close the client and release resources."""
        self._http.close()

        # Close gRPC client if it was created
        if self._grpc is not None:
            self._grpc.close()
            self._grpc = None

    def __enter__(self) -> SpooledClient:
        return self

    def __exit__(self, *args: Any) -> None:
        self.close()


def create_client(
    api_key: str | None = None,
    **kwargs: Any,
) -> SpooledClient:
    """
    Create a new SpooledClient instance.

    Example:
        >>> from spooled import create_client
        >>> client = create_client(api_key="sp_live_...")
    """
    return SpooledClient(api_key=api_key, **kwargs)
