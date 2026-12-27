#!/usr/bin/env python3
"""Long-running HTTP service entrypoint for the container image."""

from __future__ import annotations

import json
import signal
import socket
import threading
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from typing import Any


class HealthHandler(BaseHTTPRequestHandler):
    """Return bounded JSON responses for health and root requests."""

    server_version = "morskamary-container"
    sys_version = ""
    header_timeout = 5.0

    def setup(self) -> None:
        super().setup()
        self.connection.settimeout(5)
        self._headers_expired = False
        self._header_timer: threading.Timer | None = None

    def handle_one_request(self) -> None:
        def expire_headers() -> None:
            self._headers_expired = True
            try:
                self.connection.shutdown(socket.SHUT_RDWR)
            except OSError:
                pass

        self._header_timer = threading.Timer(self.header_timeout, expire_headers)
        self._header_timer.daemon = True
        self._header_timer.start()
        try:
            super().handle_one_request()
        except (BrokenPipeError, ConnectionResetError, ConnectionAbortedError):
            return
        finally:
            self._header_timer.cancel()

    def parse_request(self) -> bool:
        if self._headers_expired:
            return False
        parsed = super().parse_request()
        if self._headers_expired:
            return False
        if self._header_timer is not None:
            self._header_timer.cancel()
        return parsed

    def _send_json(self, status: int, payload: dict[str, str]) -> None:
        body = json.dumps(payload, sort_keys=True).encode("utf-8")
        try:
            self.send_response(status)
            self.send_header("Content-Type", "application/json")
            self.send_header("Content-Length", str(len(body)))
            self.end_headers()
            self.wfile.write(body)
        except (BrokenPipeError, ConnectionResetError, ConnectionAbortedError):
            return

    def do_GET(self) -> None:
        if self.path in {"/", "/health"}:
            self._send_json(200, {"status": "ok", "service": "morskamary"})
            return
        self._send_json(404, {"error": "not found"})

    def log_message(self, format: str, *args: object) -> None:
        return


class HealthServer(ThreadingHTTPServer):
    connection_limit = 32

    def __init__(self, server_address: tuple[str, int]) -> None:
        self._slots = threading.BoundedSemaphore(self.connection_limit)
        super().__init__(server_address, HealthHandler)

    def process_request(self, request: Any, client_address: Any) -> None:
        if not self._slots.acquire(blocking=False):
            self.shutdown_request(request)
            return
        try:
            super().process_request(request, client_address)
        except BaseException:
            self._slots.release()
            raise

    def process_request_thread(self, request: Any, client_address: Any) -> None:
        try:
            super().process_request_thread(request, client_address)
        finally:
            self._slots.release()


def main(port: int = 5001) -> None:
    def terminate(signum: int, frame: object) -> None:
        raise SystemExit(0)

    signal.signal(signal.SIGTERM, terminate)
    with HealthServer(("0.0.0.0", port)) as server:
        server.serve_forever()


if __name__ == "__main__":
    main()
