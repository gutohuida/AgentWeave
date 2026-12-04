"""A client resetting during accept must not close the Hub's listening socket (Windows proactor).

Drives a real `asyncio.start_server` on a real proactor loop. The first accept is made to fail the
way `AcceptEx` does when the connecting client resets (WinError 64), then a real client connects:
without the retry, Python 3.11's serving loop has closed the listener and the client cannot reach
the server.
"""

import asyncio
import sys

import pytest

pytestmark = pytest.mark.skipif(sys.platform != "win32", reason="the proactor loop is Windows-only")


def _fails_once_with(winerror: int):
    from asyncio.windows_events import IocpProactor

    real = IocpProactor.accept
    calls = {"n": 0}

    def accept(self, listener):
        calls["n"] += 1
        if calls["n"] == 1:
            failed = self._loop.create_future()
            failed.set_exception(
                OSError(22, "The specified network name is no longer available", None, winerror)
            )
            return failed
        return real(self, listener)

    return accept, calls


async def _serve_and_connect(accept_impl) -> bytes:
    from asyncio.windows_events import IocpProactor

    async def echo(reader, writer):
        writer.write(await reader.readline())
        await writer.drain()
        writer.close()

    original = IocpProactor.accept
    IocpProactor.accept = accept_impl
    try:
        server = await asyncio.start_server(echo, "127.0.0.1", 0)
        port = server.sockets[0].getsockname()[1]
        await asyncio.sleep(0.05)  # the failed first accept is handled before anyone connects
        try:
            reader, writer = await asyncio.wait_for(
                asyncio.open_connection("127.0.0.1", port), timeout=3
            )
            writer.write(b"ping\n")
            await writer.drain()
            reply = await asyncio.wait_for(reader.readline(), timeout=3)
            writer.close()
            return reply
        finally:
            server.close()
    finally:
        IocpProactor.accept = original


def _run(coro):
    loop = asyncio.ProactorEventLoop()
    try:
        return loop.run_until_complete(coro)
    finally:
        loop.close()


@pytest.mark.parametrize("winerror", [64, 1236])
def test_the_server_still_accepts_after_a_client_went_away_during_accept(winerror):
    from hub.proactor_accept import retrying_accept

    failing, calls = _fails_once_with(winerror)
    assert _run(_serve_and_connect(retrying_accept(failing))) == b"ping\n"
    assert calls["n"] >= 2


def test_without_the_retry_the_listener_is_gone():
    """The defect itself, so this file keeps proving it is the seam that fails."""
    failing, _calls = _fails_once_with(64)
    with pytest.raises((OSError, asyncio.TimeoutError)):
        _run(_serve_and_connect(failing))


def test_another_accept_error_still_reaches_the_serving_loop():
    from hub.proactor_accept import client_gone

    assert client_gone(OSError(22, "x", None, 64))
    assert not client_gone(OSError(22, "x", None, 10024))  # too many open sockets is not a reset
    assert not client_gone(ValueError())


def test_install_is_idempotent():
    from asyncio.windows_events import IocpProactor

    from hub import proactor_accept

    original = IocpProactor.accept
    try:
        proactor_accept.install()
        once = IocpProactor.accept
        proactor_accept.install()
        assert IocpProactor.accept is once
    finally:
        IocpProactor.accept = original
