"""DEMO-ONLY fault helpers for the scenario runner. Nothing here is imported by the app.

Every fault is a real failure of a real dependency, switched on only while one scenario runs:

- ``DelayProxy``: a real HTTP proxy in front of Ollama that waits before forwarding each POST (real network latency).
- ``TableLock``: a second database session that holds ``LOCK TABLE items`` (the app's query really blocks) and can
  set a role-level ``statement_timeout`` (the database really cancels the statement). Both are undone afterwards.
- ``closed_port``: a local port nobody listens on (connection refused).
- ``env_override``: sets environment variables for one scenario and restores them.
"""

from __future__ import annotations

import asyncio
import contextlib
import os
import socket
import threading
import time
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from typing import Iterator, Optional
from urllib.parse import urlsplit

import asyncpg
import httpx


def closed_port() -> int:
    with socket.socket() as s:
        s.bind(("127.0.0.1", 0))
        return s.getsockname()[1]


@contextlib.contextmanager
def env_override(values: dict[str, Optional[str]]) -> Iterator[None]:
    saved = {k: os.environ.get(k) for k in values}
    try:
        for k, v in values.items():
            if v is None:
                os.environ.pop(k, None)
            else:
                os.environ[k] = v
        yield
    finally:
        for k, v in saved.items():
            if v is None:
                os.environ.pop(k, None)
            else:
                os.environ[k] = v


class DelayProxy:
    """HTTP proxy that sleeps ``delay`` seconds before forwarding each POST to ``target_endpoint``.

    ``target_endpoint`` is an OpenAI-compatible base URL such as ``http://host:11434/v1``; ``url`` is the same
    base URL on the proxy (use it as OLLAMA_CHAT_ENDPOINT or OLLAMA_EMBED_ENDPOINT).
    """

    HOP = {"connection", "keep-alive", "transfer-encoding", "te", "trailer", "upgrade", "proxy-authorization", "host"}

    def __init__(self, target_endpoint: str, delay: float):
        parts = urlsplit(target_endpoint)
        self.origin = f"{parts.scheme}://{parts.netloc}"
        self.prefix = parts.path.rstrip("/")
        self.delay = delay
        proxy = self

        class Handler(BaseHTTPRequestHandler):
            def log_message(self, *args):  # silence
                pass

            def _forward(self):
                length = int(self.headers.get("content-length") or 0)
                body = self.rfile.read(length) if length else b""
                if self.command == "POST":
                    time.sleep(proxy.delay)
                headers = {k: v for k, v in self.headers.items() if k.lower() not in proxy.HOP}
                with httpx.Client(timeout=600) as client:
                    with client.stream(self.command, proxy.origin + self.path, content=body, headers=headers) as r:
                        self.send_response(r.status_code)
                        for k, v in r.headers.items():
                            if k.lower() not in proxy.HOP and k.lower() != "content-length":
                                self.send_header(k, v)
                        self.send_header("Connection", "close")
                        self.end_headers()
                        for chunk in r.iter_raw():
                            self.wfile.write(chunk)
                            self.wfile.flush()

            do_POST = _forward
            do_GET = _forward

        self.server = ThreadingHTTPServer(("127.0.0.1", 0), Handler)
        self.server.daemon_threads = True
        self.thread = threading.Thread(target=self.server.serve_forever, daemon=True)

    @property
    def url(self) -> str:
        return f"http://127.0.0.1:{self.server.server_address[1]}{self.prefix}"

    def __enter__(self) -> "DelayProxy":
        self.thread.start()
        return self

    def __exit__(self, *exc) -> None:
        self.server.shutdown()
        self.server.server_close()


def _db_args() -> dict:
    host, _, port = os.environ["POSTGRES_HOST"].partition(":")
    return dict(
        host=host,
        port=int(port or 5432),
        user=os.environ["POSTGRES_USERNAME"],
        password=os.environ.get("POSTGRES_PASSWORD"),
        database=os.environ["POSTGRES_DATABASE"],
    )


def reset_role_timeout() -> None:
    """Remove a ``statement_timeout`` that an aborted earlier run could have left on the role."""

    async def go() -> None:
        conn = await asyncpg.connect(**_db_args())
        try:
            await conn.execute(f'ALTER ROLE "{os.environ["POSTGRES_USERNAME"]}" RESET statement_timeout')
        finally:
            await conn.close()

    asyncio.run(go())


class TableLock:
    """Hold ``ACCESS EXCLUSIVE`` on ``items`` for ``hold`` seconds in a separate session (a thread).

    With ``statement_timeout`` (for example ``"2s"``) the role's setting is changed first and reset at the end.
    ``acquired`` is set once the lock is held; the context manager waits for it.
    """

    def __init__(self, hold: float, statement_timeout: Optional[str] = None):
        self.hold = hold
        self.statement_timeout = statement_timeout
        self.acquired = threading.Event()
        self.error: Optional[BaseException] = None
        self.thread = threading.Thread(target=lambda: asyncio.run(self._main()), daemon=True)

    async def _main(self) -> None:
        role = os.environ["POSTGRES_USERNAME"]
        conn = None
        try:
            conn = await asyncpg.connect(**_db_args())
            if self.statement_timeout:
                await conn.execute(f'ALTER ROLE "{role}" SET statement_timeout = \'{self.statement_timeout}\'')
            tx = conn.transaction()
            await tx.start()
            await conn.execute("LOCK TABLE items IN ACCESS EXCLUSIVE MODE")
            self.acquired.set()
            await asyncio.sleep(self.hold)
            await tx.rollback()
        except BaseException as e:  # noqa: BLE001
            self.error = e
            self.acquired.set()
        finally:
            if conn is not None:
                with contextlib.suppress(Exception):
                    if self.statement_timeout:
                        await conn.execute(f'ALTER ROLE "{role}" RESET statement_timeout')
                await conn.close()

    def __enter__(self) -> "TableLock":
        self.thread.start()
        self.acquired.wait(30)
        if self.error:
            raise RuntimeError(f"could not take the table lock: {self.error}")
        return self

    def __exit__(self, *exc) -> None:
        self.thread.join(self.hold + 30)
