"""URL path segments.

An id that comes from outside (``client.jobs.get(request.args["id"])``) must not
be able to name another endpoint: ``../api-keys/K`` or ``x?delete_jobs=true``
would be sent with the application's own key. Every id and every name in a path
goes through here.
"""

from __future__ import annotations

import re
from typing import Any, NoReturn
from urllib.parse import quote

from spooled.errors import ValidationError

# Never part of an id the API issues or accepts. Escaping them is not enough: a
# proxy may decode ``%2F`` or ``%2e%2e`` again before it routes the request.
_NOT_IN_AN_ID = re.compile(r"[/\\?#%\x00-\x1f\x7f-\x9f]")


def _refuse(what: str, rule: str) -> NoReturn:
    # The value stays out of the message: it may come from an end user, and
    # error messages end up in responses and logs.
    raise ValidationError(
        f"Invalid {what}: {rule}", code="INVALID_PATH_PARAMETER", details={"parameter": what}
    )


def name_segment(value: Any, what: str) -> str:
    """Escape a name the caller chose (a queue name) as one path segment.

    The server decides which names exist, so any character is escaped, not
    refused. An empty name, ``.`` and ``..`` have no escaped form: URL parsers
    drop them.
    """
    text = "" if value is None else str(value)
    if not text:
        _refuse(what, "it must not be empty")
    if text in (".", ".."):
        _refuse(what, 'it must not be "." or ".."')
    try:
        return quote(text, safe="")
    except UnicodeEncodeError:
        _refuse(what, "it is not valid Unicode text")


def id_segment(value: Any, what: str) -> str:
    """Check an id and escape it as one path segment.

    An id that could name another route is refused before a request leaves.
    """
    if value is not None and _NOT_IN_AN_ID.search(str(value)):
        _refuse(what, "it must not contain a slash, a backslash, ?, #, % or a control character")
    return name_segment(value, what)
