"""Starting a thread where a signal may arrive."""

from __future__ import annotations

import sys
import threading


def start_thread(thread: threading.Thread) -> None:
    """``thread.start()`` that lets the exception of a signal handler through.

    ``start()`` waits until the new thread runs. When a signal handler raises in
    the middle of that wait (``sys.exit()``, Ctrl+C), the lock it held complains,
    and a ``RuntimeError`` takes the place of the exception. It looks like the one
    for "out of threads", although the new thread is running.
    """
    outer = sys.exc_info()[1]
    try:
        thread.start()
        return
    except RuntimeError as e:
        raised: BaseException | None = e
        while raised is not None and raised is not outer and type(raised) is RuntimeError:
            raised = raised.__context__
        if raised is None or raised is outer:
            raise
    raise raised
