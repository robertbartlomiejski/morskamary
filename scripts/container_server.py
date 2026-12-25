#!/usr/bin/env python3
"""Long-running HTTP service entrypoint for the container image."""

from __future__ import annotations

import json
from http.server import BaseHTTPRequestHandler, HTTPServer


class HealthHandler(BaseHTTPRequestHandler):
    """Return bounded JSON responses for health and root requests."""

    server_version = "morskamary-container"
    sys_version = ""

    def _send_json(self, status: int, payload: dict[str, str]) -> None:
        body = json.dumps(payload, sort_keys=True).encode("utf-8")
        self.send_response(status)
        self.send_header("Content-Type", "application/json")
        self.send_header("Content-Length", str(len(body)))
        self.end_headers()
        self.wfile.write(body)

    def do_GET(self) -> None:
        if self.path in {"/", "/health"}:
            self._send_json(200, {"status": "ok", "service": "morskamary"})
            return
        self._send_json(404, {"error": "not found"})

    def log_message(self, format: str, *args: object) -> None:
        return


def main() -> None:
    HTTPServer(("0.0.0.0", 5001), HealthHandler).serve_forever()


if __name__ == "__main__":
    main()
