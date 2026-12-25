"""Regression tests for the container HTTP service entrypoint."""

from __future__ import annotations

import threading
from http.server import HTTPServer
from pathlib import Path
from urllib.request import urlopen

from scripts.container_server import HealthHandler


def test_dockerfile_installs_after_project_copy_and_runs_service() -> None:
    repo_root = Path(__file__).resolve().parents[1]
    dockerfile = (repo_root / "Dockerfile").read_text(encoding="utf-8")
    project_copy = dockerfile.index("COPY pyproject.toml")
    requirements_install = dockerfile.index("RUN python -m pip install -r requirements.txt")
    rest_copy = dockerfile.index("COPY . .")
    service_entrypoint = dockerfile.index('CMD ["python", "scripts/container_server.py"]')
    assert project_copy < requirements_install < rest_copy < service_entrypoint


def test_container_server_health_and_not_found() -> None:
    server = HTTPServer(("127.0.0.1", 0), HealthHandler)
    thread = threading.Thread(target=server.serve_forever, daemon=True)
    thread.start()
    try:
        port = server.server_address[1]
        with urlopen(f"http://127.0.0.1:{port}/health", timeout=2) as response:
            assert response.status == 200
            assert b'"service": "morskamary"' in response.read()

        from urllib.error import HTTPError

        try:
            urlopen(f"http://127.0.0.1:{port}/missing", timeout=2)
        except HTTPError as error:
            assert error.code == 404
        else:
            raise AssertionError("missing route unexpectedly returned success")
    finally:
        server.shutdown()
        thread.join(timeout=2)
