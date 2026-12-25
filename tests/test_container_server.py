"""Regression tests for the container HTTP service entrypoint."""

from __future__ import annotations

import os
import signal
import socket
import subprocess
import sys
import threading
import time
from http.server import ThreadingHTTPServer
from pathlib import Path
from urllib.request import urlopen

import pytest
import yaml

from scripts.container_server import HealthHandler, HealthServer


def test_dockerfile_only_copies_runtime_server() -> None:
    repo_root = Path(__file__).resolve().parents[1]
    dockerfile = (repo_root / "Dockerfile").read_text(encoding="utf-8")
    dockerignore = (repo_root / ".dockerignore").read_text(encoding="utf-8")
    assert "COPY scripts/container_server.py ./scripts/container_server.py" in dockerfile
    assert "COPY . ." not in dockerfile
    assert dockerignore.splitlines() == [
        "**",
        "!Dockerfile",
        "!scripts/",
        "!scripts/container_server.py",
    ]


@pytest.mark.parametrize("main_sha,expected", [("a" * 40, 0), ("b" * 40, 1), ("", 1)])
def test_ibm_deployment_rejects_stale_ci(
    tmp_path: Path, main_sha: str, expected: int
) -> None:
    root = Path(__file__).resolve().parents[1]
    workflow = yaml.safe_load(
        (root / ".github/workflows/ibm.yml").read_text(encoding="utf-8")
    )
    preflight = workflow["jobs"]["verify-main"]
    job = workflow["jobs"]["setup-build-publish-deploy"]
    assert "github.event.workflow_run.event == 'push'" in preflight["if"]
    assert (
        "github.event.workflow_run.head_repository.full_name == github.repository"
        in preflight["if"]
    )
    steps = job["steps"]
    first = preflight["steps"][0]["run"]
    push_step = next(step for step in steps if step["name"] == "Push the image to ICR")
    push = push_step["run"]
    deploy = next(step for step in steps if step["name"] == "Deploy to IKS")["run"]
    assert job["needs"] == "verify-main"
    assert push_step["env"]["GH_TOKEN"] == "${{ github.token }}"
    assert push_step["env"]["CI_HEAD_SHA"] == "${{ github.event.workflow_run.head_sha }}"
    assert push.index('current_sha=') < push.index("docker push")
    assert deploy.index('current_sha=') < deploy.index("kubectl apply")
    assert "${{ github.run_id }}" in job["env"]["IMAGE_TAG"]
    assert "${{ github.run_attempt }}" in job["env"]["IMAGE_TAG"]
    assert "${{ github.event.workflow_run.head_sha }}" in job["env"]["IMAGE_TAG"]
    for step in steps:
        if step["name"] in ("Build with Docker", "Push the image to ICR", "Deploy to IKS"):
            assert '"$IMAGE_TAG"' in step["run"]
    gh = tmp_path / "gh"
    gh.write_text('#!/bin/sh\nprintf "%s\\n" "$FAKE_MAIN_SHA"\n', encoding="utf-8")
    gh.chmod(0o755)
    for name in ("ibmcloud", "kubectl", "docker"):
        command = tmp_path / name
        command.write_text(
            '#!/bin/sh\nprintf "%s\\n" "$*" >> "$CALL_LOG"\n',
            encoding="utf-8",
        )
        command.chmod(0o755)
    env = {
        "PATH": f"{tmp_path}:{os.environ['PATH']}",
        "GITHUB_REPOSITORY": "example/repository",
        "CI_HEAD_SHA": "a" * 40,
        "FAKE_MAIN_SHA": main_sha,
        "IKS_CLUSTER": "fixture",
        "DEPLOYMENT_NAME": "fixture",
        "REGISTRY_HOSTNAME": "fixture",
        "ICR_NAMESPACE": "fixture",
        "IMAGE_NAME": "fixture",
        "IMAGE_TAG": "fixture",
        "PORT": "5001",
        "CALL_LOG": str(tmp_path / "calls"),
    }
    for script in (first, push, deploy):
        result = subprocess.run(
            ["bash", "-c", script],
            cwd=tmp_path,
            env=env,
            capture_output=True,
            text=True,
            check=False,
        )
        assert (result.returncode == 0) == (expected == 0)
    calls = (tmp_path / "calls").read_text(encoding="utf-8")
    assert ("push fixture/fixture/fixture:fixture" in calls) == (expected == 0)
    assert ("apply -f deployment.yaml" in calls) == (expected == 0)


def test_container_server_health_and_not_found() -> None:
    server = ThreadingHTTPServer(("127.0.0.1", 0), HealthHandler)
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
        server.server_close()


def test_idle_client_does_not_block_health() -> None:
    server = ThreadingHTTPServer(("127.0.0.1", 0), HealthHandler)
    thread = threading.Thread(target=server.serve_forever, daemon=True)
    thread.start()
    try:
        with socket.create_connection(server.server_address, timeout=2) as idle:
            idle.sendall(b"GET /health HTTP/1.1\r\n")
            with urlopen(f"http://127.0.0.1:{server.server_port}/health", timeout=2) as response:
                assert response.status == 200
            idle.settimeout(7)
            assert idle.recv(1) == b""
    finally:
        server.shutdown()
        thread.join(timeout=2)
        server.server_close()


def test_slow_headers_release_connection_slot(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(HealthHandler, "header_timeout", 0.6, raising=False)
    worker_completed = threading.Event()

    class LimitedServer(HealthServer):
        connection_limit = 1

        def process_request_thread(
            self, request: socket.socket, client_address: tuple[str, int]
        ) -> None:
            super().process_request_thread(request, client_address)
            worker_completed.set()

    server = LimitedServer(("127.0.0.1", 0))
    thread = threading.Thread(target=server.serve_forever, daemon=True)
    thread.start()
    try:
        with socket.create_connection(server.server_address, timeout=2) as slow:
            slow.sendall(b"GET /health HTTP/1.1\r\nX-Slow: ")
            end = time.monotonic() + 1.2
            while time.monotonic() < end:
                try:
                    slow.sendall(b"x")
                except OSError:
                    break
                time.sleep(0.1)
            slow.settimeout(1)
            assert slow.recv(1) == b""
            assert worker_completed.wait(timeout=2), "slow request worker did not finish"
            with urlopen(f"http://127.0.0.1:{server.server_port}/health", timeout=2) as response:
                assert response.status == 200
    finally:
        server.shutdown()
        thread.join(timeout=2)
        server.server_close()


def test_expired_headers_reject_late_completion(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(HealthHandler, "header_timeout", 0.3, raising=False)
    server = HealthServer(("127.0.0.1", 0))
    thread = threading.Thread(target=server.serve_forever, daemon=True)
    thread.start()
    try:
        with socket.create_connection(server.server_address, timeout=2) as client:
            client.sendall(b"GET /health HTTP/1.1\r\nX-Slow: ")
            time.sleep(0.5)
            client.sendall(b"x\r\n\r\n")
            client.settimeout(1)
            assert client.recv(1) == b""
    finally:
        server.shutdown()
        thread.join(timeout=2)
        server.server_close()


def test_disconnect_before_response_does_not_raise() -> None:
    server = HealthServer(("127.0.0.1", 0))
    thread = threading.Thread(target=server.serve_forever, daemon=True)
    thread.start()
    try:
        client = socket.create_connection(server.server_address, timeout=2)
        client.sendall(b"GET /health HTTP/1.1\r\nHost: localhost\r\n\r\n")
        client.close()
        time.sleep(0.1)
    finally:
        server.shutdown()
        thread.join(timeout=2)
        server.server_close()


def test_server_rejects_connections_over_limit() -> None:
    class LimitedServer(HealthServer):
        connection_limit = 1

    server = LimitedServer(("127.0.0.1", 0))
    thread = threading.Thread(target=server.serve_forever, daemon=True)
    thread.start()
    try:
        with socket.create_connection(server.server_address, timeout=2) as idle:
            idle.sendall(b"GET /health HTTP/1.1\r\n")
            with socket.create_connection(server.server_address, timeout=2) as extra:
                extra.settimeout(2)
                assert extra.recv(1) == b""
    finally:
        server.shutdown()
        thread.join(timeout=2)
        server.server_close()


def test_sigterm_stops_service() -> None:
    with socket.socket() as reservation:
        reservation.bind(("127.0.0.1", 0))
        port = reservation.getsockname()[1]
    process = subprocess.Popen(
        [sys.executable, "-c", f"from scripts.container_server import main; main({port})"],
        stdout=subprocess.DEVNULL,
        stderr=subprocess.DEVNULL,
    )
    try:
        deadline = time.monotonic() + 5
        while True:
            try:
                with urlopen(f"http://127.0.0.1:{port}/health", timeout=0.5):
                    break
            except OSError:
                if process.poll() is not None or time.monotonic() >= deadline:
                    raise
                time.sleep(0.05)
        with socket.create_connection(("127.0.0.1", port), timeout=2) as idle:
            idle.sendall(b"GET /health HTTP/1.1\r\n")
            with urlopen(f"http://127.0.0.1:{port}/health", timeout=2) as response:
                assert response.status == 200
        process.send_signal(signal.SIGTERM)
        assert process.wait(timeout=2) == 0
    finally:
        if process.poll() is None:
            process.kill()
            process.wait()


def test_compose_keeps_manifest_batch_command() -> None:
    root = Path(__file__).resolve().parents[1]
    compose = yaml.safe_load((root / "compose.yaml").read_text(encoding="utf-8"))
    service = compose["services"]["morskamary"]
    assert service["image"] == "python:3.12-slim"
    assert service["volumes"] == [".:/app"]
    assert service["command"] == ["python", "scripts/generate_manifest.py"]
