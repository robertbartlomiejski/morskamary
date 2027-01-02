#!/usr/bin/env python3
"""Long-running HTTP service entrypoint for the container image."""

from __future__ import annotations

import json
import signal
import socket
import threading
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from typing import Any


class _HeaderState:
    def __init__(self) -> None:
        self.lock = threading.Lock()
        self.complete = False
        self.expired = False


class HealthHandler(BaseHTTPRequestHandler):
    """Return bounded JSON responses for health and root requests."""

    server_version = "morskamary-container"
    sys_version = ""
    header_timeout = 5.0

    def setup(self) -> None:
        super().setup()
        self.connection.settimeout(5)

    def handle_one_request(self) -> None:
        state = _HeaderState()
        self._header_state = state

        def expire_headers() -> None:
            with state.lock:
                if state.complete:
                    return
                state.expired = True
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
            with state.lock:
                state.complete = True
            self._header_timer.cancel()

    def parse_request(self) -> bool:
        state = self._header_state
        with state.lock:
            if state.expired:
                return False
        parsed = super().parse_request()
        with state.lock:
            if state.expired:
                return False
            state.complete = True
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
    # Keyed by the socket peer; relies on source-IP preservation
    # (Service externalTrafficPolicy: Local). X-Forwarded-For is not trusted.
    per_client_connection_limit = 4

    def __init__(self, server_address: tuple[str, int]) -> None:
        self._slots = threading.BoundedSemaphore(self.connection_limit)
        self._client_slots: dict[str, int] = {}
        self._client_slots_lock = threading.Lock()
        super().__init__(server_address, HealthHandler)

    def process_request(self, request: Any, client_address: Any) -> None:
        client = client_address[0]
        with self._client_slots_lock:
            client_slots = self._client_slots.get(client, 0)
            if client_slots >= self.per_client_connection_limit:
                self.shutdown_request(request)
                return
            self._client_slots[client] = client_slots + 1
        if not self._slots.acquire(blocking=False):
            self._release_client_slot(client)
            self.shutdown_request(request)
            return
        try:
            super().process_request(request, client_address)
        except BaseException:
            self._slots.release()
            self._release_client_slot(client)
            raise

    def _release_client_slot(self, client: str) -> None:
        with self._client_slots_lock:
            client_slots = self._client_slots[client] - 1
            if client_slots:
                self._client_slots[client] = client_slots
            else:
                del self._client_slots[client]

    def process_request_thread(self, request: Any, client_address: Any) -> None:
        try:
            super().process_request_thread(request, client_address)
        finally:
            self._slots.release()
            self._release_client_slot(client_address[0])


def main(port: int = 5001) -> None:
    def terminate(signum: int, frame: object) -> None:
        raise SystemExit(0)

    signal.signal(signal.SIGTERM, terminate)
    with HealthServer(("0.0.0.0", port)) as server:
        server.serve_forever()


if __name__ == "__main__":
    main()
