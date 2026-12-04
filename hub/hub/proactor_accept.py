"""A client that goes away while the Hub accepts it must not stop the Hub listening (Windows).

On Windows the event loop is the proactor, and Python 3.11's serving loop
(`asyncio/proactor_events.py`, `_start_serving`) answers *any* `OSError` from an accept by closing
the listening socket for good. `AcceptEx` fails with `ERROR_NETNAME_DELETED` (WinError 64) whenever
the connecting client resets before the accept completes -- which the app window does on load, by
cancelling some of the many requests it opens at once. One such reset left the process alive and
holding its open connections, but with nothing listening on its port: the app loaded, then every
later request failed (measured on the operator's Hub, 2026-12-04).

The proactor's `accept` is wrapped so that an accept failing that way is simply issued again; the
serving loop only ever sees an accepted connection, a cancellation, or an error that is not about
the client. `install()` is idempotent and a no-op off Windows.
"""

import asyncio
import logging
import sys
from typing import Any, Callable

logger = logging.getLogger(__name__)

#: Accept failures that say only that this one client went away: `ERROR_NETNAME_DELETED` (64),
#: `ERROR_CONNECTION_ABORTED` (1236), `ERROR_OPERATION_ABORTED` (995) and `WSAECONNRESET` (10054).
CLIENT_GONE_WINERRORS = frozenset({64, 995, 1236, 10054})

_INSTALLED_MARK = "_agentweave_retries_client_gone"


def client_gone(exc: BaseException) -> bool:
    return isinstance(exc, OSError) and getattr(exc, "winerror", None) in CLIENT_GONE_WINERRORS


def retrying_accept(original: Callable[[Any, Any], "asyncio.Future"]) -> Callable[..., Any]:
    """`original` (an `IocpProactor.accept`) issued again for as long as it fails with
    `client_gone`. The returned future is the one the serving loop holds: cancelling it (the server
    closing) cancels the accept in flight."""

    def accept(self: Any, listener: Any) -> "asyncio.Future":
        outer: asyncio.Future = self._loop.create_future()
        current: list = [None]

        def attempt() -> None:
            inner = original(self, listener)
            current[0] = inner
            inner.add_done_callback(relay)

        def relay(inner: asyncio.Future) -> None:
            if outer.done():
                return
            if inner.cancelled():
                outer.cancel()
                return
            exc = inner.exception()
            if exc is None:
                outer.set_result(inner.result())
                return
            if client_gone(exc) and listener.fileno() != -1:
                logger.warning("A client went away during accept (%s); accepting again", exc)
                try:
                    attempt()
                except OSError as again:
                    outer.set_exception(again)
                return
            outer.set_exception(exc)

        def cancel_inner(fut: asyncio.Future) -> None:
            if fut.cancelled() and current[0] is not None:
                current[0].cancel()

        attempt()
        outer.add_done_callback(cancel_inner)
        return outer

    setattr(accept, _INSTALLED_MARK, True)
    return accept


def install() -> None:
    if sys.platform != "win32":
        return
    from asyncio.windows_events import IocpProactor

    if getattr(IocpProactor.accept, _INSTALLED_MARK, False):
        return
    IocpProactor.accept = retrying_accept(IocpProactor.accept)  # type: ignore[method-assign]
