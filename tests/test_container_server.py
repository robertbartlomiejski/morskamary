"""Regression tests for the container HTTP service entrypoint."""

from __future__ import annotations

import os
import subprocess
import threading
from http.server import HTTPServer
from pathlib import Path
from urllib.request import urlopen

import pytest
import yaml

from scripts.container_server import HealthHandler


def test_dockerfile_installs_after_project_copy_and_runs_service() -> None:
    repo_root = Path(__file__).resolve().parents[1]
    dockerfile = (repo_root / "Dockerfile").read_text(encoding="utf-8")
    project_copy = dockerfile.index("COPY pyproject.toml")
    requirements_install = dockerfile.index("RUN python -m pip install -r requirements.txt")
    rest_copy = dockerfile.index("COPY . .")
    service_entrypoint = dockerfile.index('CMD ["python", "scripts/container_server.py"]')
    assert project_copy < requirements_install < rest_copy < service_entrypoint


@pytest.mark.parametrize("main_sha,expected", [("a" * 40, 0), ("b" * 40, 1), ("", 1)])
def test_ibm_deployment_rejects_stale_ci(
    tmp_path: Path, main_sha: str, expected: int
) -> None:
    root = Path(__file__).resolve().parents[1]
    workflow = yaml.safe_load(
        (root / ".github/workflows/ibm.yml").read_text(encoding="utf-8")
    )
    job = workflow["jobs"]["setup-build-publish-deploy"]
    assert "github.event.workflow_run.event == 'push'" in job["if"]
    assert (
        "github.event.workflow_run.head_repository.full_name == github.repository"
        in job["if"]
    )
    steps = job["steps"]
    first = next(
        i for i, step in enumerate(steps)
        if step["name"] == "Verify current main before publishing"
    )
    second = next(
        i for i, step in enumerate(steps)
        if step["name"] == "Verify current main before deployment"
    )
    build = next(
        i for i, step in enumerate(steps) if step["name"] == "Build with Docker"
    )
    deploy = next(
        i for i, step in enumerate(steps) if step["name"] == "Deploy to IKS"
    )
    assert first < build < second < deploy
    gh = tmp_path / "gh"
    gh.write_text('#!/bin/sh\nprintf "%s\\n" "$FAKE_MAIN_SHA"\n', encoding="utf-8")
    gh.chmod(0o755)
    env = {
        "PATH": f"{tmp_path}:{os.environ['PATH']}",
        "GITHUB_REPOSITORY": "example/repository",
        "CI_HEAD_SHA": "a" * 40,
        "FAKE_MAIN_SHA": main_sha,
    }
    for index in (first, second):
        result = subprocess.run(
            ["bash", "-c", steps[index]["run"]],
            env=env,
            capture_output=True,
            text=True,
            check=False,
        )
        assert (result.returncode == 0) == (expected == 0)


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
