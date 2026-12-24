"""
Auth resource for Spooled SDK.
"""

from __future__ import annotations

from typing import Any

from spooled.resources.base import AsyncBaseResource, BaseResource
from spooled.types.auth import (
    CheckEmailResponse,
    LoginParams,
    LoginResponse,
    MeResponse,
    RefreshParams,
    RefreshResponse,
    StartEmailLoginResponse,
    ValidateParams,
    ValidateResponse,
    VerifyEmailLoginResponse,
)


def _logout_body(http: Any, refresh_token: str | None) -> dict[str, str] | None:
    """POST /auth/logout needs refresh_token in the body or /auth/refresh survives."""
    token = refresh_token or getattr(getattr(http, "config", None), "refresh_token", None)
    if token:
        return {"refresh_token": token}
    return None


class AuthResource(BaseResource):
    """Auth resource (sync)."""

    def login(self, params: LoginParams | dict[str, Any]) -> LoginResponse:
        """Exchange API key for JWT tokens."""
        if isinstance(params, dict):
            params = LoginParams.model_validate(params)
        data = self._http.post("/auth/login", params.model_dump(exclude_none=True))
        return LoginResponse.model_validate(data)

    def refresh(self, params: RefreshParams | dict[str, Any]) -> RefreshResponse:
        """Refresh access token."""
        if isinstance(params, dict):
            params = RefreshParams.model_validate(params)
        data = self._http.post("/auth/refresh", params.model_dump(exclude_none=True))
        return RefreshResponse.model_validate(data)

    def logout(self, refresh_token: str | None = None) -> None:
        """Invalidate the access token and, when supplied, the refresh token.

        POST /auth/logout blacklists the access token from Authorization.
        Without ``refresh_token`` in the body, ``/auth/refresh`` still mints a
        new pair. The client's stored refresh token is sent when omitted.
        """
        self._http.post("/auth/logout", _logout_body(self._http, refresh_token))

    def me(self) -> MeResponse:
        """Get current user info."""
        data = self._http.get("/auth/me")
        return MeResponse.model_validate(data)

    def validate(self, params: ValidateParams | dict[str, Any]) -> ValidateResponse:
        """Validate a token."""
        if isinstance(params, dict):
            params = ValidateParams.model_validate(params)
        data = self._http.post("/auth/validate", params.model_dump(exclude_none=True))
        return ValidateResponse.model_validate(data)

    def start_email_login(
        self, email: str, turnstile_token: str | None = None
    ) -> StartEmailLoginResponse:
        """Start email login flow: sends a 6-digit code to the address.

        ``turnstile_token`` is needed when the server checks visitors with
        Cloudflare Turnstile. Finish with :meth:`verify_email_login`.
        """
        body = {"email": email}
        if turnstile_token is not None:
            body["turnstile_token"] = turnstile_token
        data = self._http.post("/auth/email/start", body)
        return StartEmailLoginResponse.model_validate(data)

    def verify_email_login(self, email: str, code: str) -> VerifyEmailLoginResponse:
        """Finish email login with the code from the email."""
        data = self._http.post("/auth/email/verify", {"email": email, "code": code})
        return VerifyEmailLoginResponse.model_validate(data)

    def check_email(self, email: str) -> CheckEmailResponse:
        """Check whether email signup is open (GET /auth/check-email).

        Since backend 0.1.130, ``exists`` and ``available`` describe the address
        only for a request with the operator's admin key; otherwise they are
        always ``False`` and ``True``. Whether an address has an account is
        learned from ``POST /auth/email/verify`` (``type`` ``login`` or
        ``signup``), after the emailed code.
        """
        data = self._http.get("/auth/check-email", params={"email": email})
        return CheckEmailResponse.model_validate(data)


class AsyncAuthResource(AsyncBaseResource):
    """Auth resource (async)."""

    async def login(self, params: LoginParams | dict[str, Any]) -> LoginResponse:
        """Exchange API key for JWT tokens."""
        if isinstance(params, dict):
            params = LoginParams.model_validate(params)
        data = await self._http.post("/auth/login", params.model_dump(exclude_none=True))
        return LoginResponse.model_validate(data)

    async def refresh(self, params: RefreshParams | dict[str, Any]) -> RefreshResponse:
        """Refresh access token."""
        if isinstance(params, dict):
            params = RefreshParams.model_validate(params)
        data = await self._http.post("/auth/refresh", params.model_dump(exclude_none=True))
        return RefreshResponse.model_validate(data)

    async def logout(self, refresh_token: str | None = None) -> None:
        """Invalidate the access token and, when supplied, the refresh token.

        POST /auth/logout blacklists the access token from Authorization.
        Without ``refresh_token`` in the body, ``/auth/refresh`` still mints a
        new pair. The client's stored refresh token is sent when omitted.
        """
        await self._http.post("/auth/logout", _logout_body(self._http, refresh_token))

    async def me(self) -> MeResponse:
        """Get current user info."""
        data = await self._http.get("/auth/me")
        return MeResponse.model_validate(data)

    async def validate(self, params: ValidateParams | dict[str, Any]) -> ValidateResponse:
        """Validate a token."""
        if isinstance(params, dict):
            params = ValidateParams.model_validate(params)
        data = await self._http.post("/auth/validate", params.model_dump(exclude_none=True))
        return ValidateResponse.model_validate(data)

    async def start_email_login(
        self, email: str, turnstile_token: str | None = None
    ) -> StartEmailLoginResponse:
        """Start email login flow: sends a 6-digit code to the address.

        ``turnstile_token`` is needed when the server checks visitors with
        Cloudflare Turnstile. Finish with :meth:`verify_email_login`.
        """
        body = {"email": email}
        if turnstile_token is not None:
            body["turnstile_token"] = turnstile_token
        data = await self._http.post("/auth/email/start", body)
        return StartEmailLoginResponse.model_validate(data)

    async def verify_email_login(self, email: str, code: str) -> VerifyEmailLoginResponse:
        """Finish email login with the code from the email."""
        data = await self._http.post("/auth/email/verify", {"email": email, "code": code})
        return VerifyEmailLoginResponse.model_validate(data)

    async def check_email(self, email: str) -> CheckEmailResponse:
        """Check whether email signup is open (GET /auth/check-email).

        Since backend 0.1.130, ``exists`` and ``available`` describe the address
        only for a request with the operator's admin key; otherwise they are
        always ``False`` and ``True``. Whether an address has an account is
        learned from ``POST /auth/email/verify`` (``type`` ``login`` or
        ``signup``), after the emailed code.
        """
        data = await self._http.get("/auth/check-email", params={"email": email})
        return CheckEmailResponse.model_validate(data)
