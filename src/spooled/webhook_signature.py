"""Checking that a webhook really comes from Spooled."""

from __future__ import annotations

import hashlib
import hmac
import time
from collections.abc import Mapping

DEFAULT_TOLERANCE_SECONDS = 300


def verify_webhook_signature(
    body: bytes | bytearray | memoryview | str,
    headers: Mapping[str, str],
    secret: str,
    *,
    tolerance: float = DEFAULT_TOLERANCE_SECONDS,
) -> bool:
    """Whether a delivery of an outgoing webhook was signed with ``secret``.

    The signature in ``X-Spooled-Signature`` is ``sha256=`` and the hex
    HMAC-SHA256 of ``"<X-Spooled-Timestamp>.<raw body>"``. A delivery whose
    timestamp is more than ``tolerance`` seconds away from now is refused, so
    that a captured one cannot be sent again later.

    Args:
        body: The request body exactly as it arrived. Not the parsed JSON:
            encoding that again gives other bytes.
        headers: The request headers, in any spelling of upper and lower case.
        secret: The secret of the webhook. An empty one never matches.
        tolerance: Allowed age in seconds, in both directions.

    Whatever a sender can put into the request gives ``False``, never an
    exception.

    Example (Flask):
        >>> @app.post("/hooks/spooled")
        ... def hook():
        ...     if not verify_webhook_signature(request.get_data(), request.headers, SECRET):
        ...         abort(401)
        ...     event = request.get_json()
    """
    if isinstance(body, str):
        body = body.encode("utf-8", "surrogateescape")
    elif not isinstance(body, (bytes, bytearray, memoryview)):
        raise TypeError("body must be the raw request body, not the parsed JSON")

    values = {str(name).lower(): value for name, value in headers.items()}
    timestamp = str(values.get("x-spooled-timestamp") or "").strip()
    scheme, _, signature = str(values.get("x-spooled-signature") or "").strip().partition("=")
    if not secret or scheme != "sha256" or not timestamp.isascii() or not timestamp.isdigit():
        return False
    # Longer than any real time, and int() refuses thousands of digits.
    if len(timestamp) > 15 or abs(time.time() - int(timestamp)) > tolerance:
        return False
    try:
        given = bytes.fromhex(signature)
    except ValueError:
        return False
    signed = hmac.new(secret.encode(), timestamp.encode() + b"." + bytes(body), hashlib.sha256)
    return hmac.compare_digest(given, signed.digest())
