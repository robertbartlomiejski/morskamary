"""Regression tests for the container HTTP service entrypoint."""

from __future__ import annotations

import hashlib
import json
import os
import queue
import shutil
import signal
import socket
import subprocess
import sys
import threading
import time
from contextlib import closing
from http.client import HTTPConnection
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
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


def test_missing_jq_skips_only_successful_deploy_cases(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(shutil, "which", lambda name: None)
    with pytest.raises(pytest.skip.Exception, match="jq is required"):
        test_ibm_deployment_rejects_stale_ci(
            tmp_path, "a" * 40, "a" * 40, 0, '["203.0.113.0/24"]', "deploy"
        )
    test_ibm_deployment_rejects_stale_ci(
        tmp_path, "a" * 40, "a" * 40, 0, '["203.0.113.0/24"]', "preflight"
    )


@pytest.mark.parametrize(
    "ci_sha,main_sha,expected",
    [("a" * 40, "a" * 40, 0), ("a" * 40, "b" * 40, 1),
     ("a" * 40, "", 1), ("", "a" * 40, 1), ("", "", 1)],
)
@pytest.mark.parametrize("stage", ["preflight", "job-start", "push", "deploy"])
@pytest.mark.parametrize(
    "cidrs",
    ['["203.0.113.0/24"]', '["203.0.113.0/24", "2001:db8::/32"]'],
)
def test_ibm_deployment_rejects_stale_ci(
    tmp_path: Path, ci_sha: str, main_sha: str, expected: int, cidrs: str, stage: str
) -> None:
    if stage == "deploy" and expected == 0 and not shutil.which("jq"):
        pytest.skip("jq is required for the deployment manifest test")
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
    assert job["if"] is False
    steps = job["steps"]
    assert job["concurrency"]["cancel-in-progress"] is False
    assert job["concurrency"]["queue"] == "max"
    first = preflight["steps"][0]["run"]
    start_step = steps[0]
    assert start_step["name"] == "Verify current main after queue"
    assert start_step["env"]["GH_TOKEN"] == "${{ github.token }}"
    assert start_step["env"]["CI_HEAD_SHA"] == "${{ github.event.workflow_run.head_sha }}"
    start = start_step["run"]
    push_step = next(step for step in steps if step["name"] == "Push the image to ICR")
    push = push_step["run"]
    deploy = next(step for step in steps if step["name"] == "Deploy to IKS")["run"]
    assert job["needs"] == "verify-main"
    assert job["timeout-minutes"] == 20
    assert push_step["env"]["GH_TOKEN"] == "${{ github.token }}"
    assert push_step["env"]["CI_HEAD_SHA"] == "${{ github.event.workflow_run.head_sha }}"
    assert push.index('current_sha=') < push.index("docker push")
    assert deploy.index('current_sha=') < deploy.index("kubectl apply")
    assert "${{ github.run_id }}" in job["env"]["IMAGE_TAG"]
    assert "${{ github.run_attempt }}" in job["env"]["IMAGE_TAG"]
    assert "${{ github.event.workflow_run.head_sha }}" in job["env"]["IMAGE_TAG"]
    assert '"$IMAGE_TAG"' in next(
        step for step in steps if step["name"] == "Build with Docker"
    )["run"]
    assert '"$IMAGE_TAG"' in push
    assert "$IMAGE_TAG" in deploy
    gh = tmp_path / "gh"
    gh.write_text('#!/bin/sh\nprintf "%s\\n" "$FAKE_MAIN_SHA"\n', encoding="utf-8")
    gh.chmod(0o755)
    for name in ("ibmcloud", "kubectl", "docker"):
        command = tmp_path / name
        if name == "kubectl":
            content = (
                "#!/bin/sh\n"
                'if [ "$1" = "create" ] && [ "$2" = "service" ]; then\n'
                "  printf '{\"spec\":{}}\\n'\n"
                "  exit 0\n"
                "fi\n"
                'if [ "$1" = "get" ] && [ "$3" = "-o" ]; then\n'
                '  printf "%s\\n" "$FAKE_LB_JSON"\n'
                "  exit 0\n"
                "fi\n"
                'if [ "$1" = "wait" ] && [ "${FAKE_WAIT_STATUS:-0}" != 0 ]; then\n'
                '  exit "$FAKE_WAIT_STATUS"\n'
                "fi\n"
                'printf "%s\\n" "$*" >> "$CALL_LOG"\n'
            )
        elif name == "ibmcloud":
            content = (
                '#!/bin/sh\n'
                'if [ "$1 $2 $3" = "ks cluster get" ]; then\n'
                '  printf \'{"provider":"classic"}\\n\'\n'
                '  exit 0\n'
                'fi\n'
                'printf "%s\\n" "$*" >> "$CALL_LOG"\n'
            )
        else:
            content = '#!/bin/sh\nprintf "%s\\n" "$*" >> "$CALL_LOG"\n'
        command.write_text(content, encoding="utf-8")
        command.chmod(0o755)
    env = {
        "PATH": f"{tmp_path}:{os.environ['PATH']}",
        "GITHUB_REPOSITORY": "example/repository",
        "CI_HEAD_SHA": ci_sha,
        "FAKE_MAIN_SHA": main_sha,
        "IKS_CLUSTER": "fixture",
        "IKS_ALLOWED_CIDRS_JSON": cidrs,
        "IKS_NODEPORT_POLICY_NAME": "fixture-nodeport-guard",
        "IKS_NODEPORT_POLICY_SPEC_SHA256": "a" * 64,
        "DEPLOYMENT_NAME": "fixture",
        "REGISTRY_HOSTNAME": "fixture",
        "ICR_NAMESPACE": "fixture",
        "IMAGE_NAME": "fixture",
        "IMAGE_TAG": "fixture",
        "CALL_LOG": str(tmp_path / "calls"),
        "FAKE_LB_JSON": '{"status":{"loadBalancer":{"ingress":[{"ip":"203.0.113.1"}]}}}',
    }
    script = {"preflight": first, "job-start": start, "push": push, "deploy": deploy}[stage]
    result = subprocess.run(
        ["bash", "-c", script],
        cwd=tmp_path,
        env=env,
        capture_output=True,
        text=True,
        check=False,
    )
    assert (result.returncode == 0) == (expected == 0)
    calls_path = tmp_path / "calls"
    calls = calls_path.read_text(encoding="utf-8") if calls_path.exists() else ""
    assert ("push fixture/fixture/fixture:fixture" in calls) == (
        stage == "push" and expected == 0
    )
    assert ("apply -f service.json" in calls) == (stage == "deploy" and expected == 0)
    assert ("apply -f deployment.json" in calls) == (stage == "deploy" and expected == 0)
    if stage == "deploy" and expected == 0:
        deployment = json.loads((tmp_path / "deployment.json").read_text(encoding="utf-8"))
        container = deployment["spec"]["template"]["spec"]["containers"][0]
        assert container["readinessProbe"]["httpGet"] == {
            "path": "/health",
            "port": 5001,
        }
        assert "--timeout=120s" in deploy
        assert "--timeout=600s" in deploy
        assert "--tcp=80:5001" in deploy
        assert deploy.index("kubectl apply -f service.json") < deploy.index(
            "kubectl apply -f deployment.json"
        ) < deploy.index("kubectl rollout status")
        assert "PORT" not in workflow["env"]
        service = json.loads((tmp_path / "service.json").read_text(encoding="utf-8"))
        assert service["spec"]["loadBalancerSourceRanges"] == json.loads(cidrs)
        assert service["spec"]["externalTrafficPolicy"] == "Local"


@pytest.mark.parametrize("group", ["", "default", "research group"])
def test_ibm_login_selects_optional_resource_group(tmp_path: Path, group: str) -> None:
    root = Path(__file__).resolve().parents[1]
    workflow = yaml.safe_load(
        (root / ".github/workflows/ibm.yml").read_text(encoding="utf-8")
    )
    step = next(
        step for step in workflow["jobs"]["setup-build-publish-deploy"]["steps"]
        if step["name"] == "Authenticate with IBM Cloud CLI"
    )
    assert step["env"]["IBM_CLOUD_RESOURCE_GROUP"] == "${{ vars.IBM_CLOUD_RESOURCE_GROUP }}"
    command = tmp_path / "ibmcloud"
    command.write_text(
        '#!/bin/sh\n'
        'if [ "$1" = "login" ]; then\n'
        '  shift\n'
        '  while [ "$#" -gt 0 ]; do\n'
        '    if [ "$1" = "--apikey" ]; then shift 2; continue; fi\n'
        '    printf "%s\\n" "$1" >> "$CALL_LOG"\n'
        '    shift\n'
        '  done\n'
        'fi\n',
        encoding="utf-8",
    )
    command.chmod(0o755)
    env = {
        "PATH": f"{tmp_path}:{os.environ['PATH']}",
        "IBM_CLOUD_API_KEY": "fixture",
        "IBM_CLOUD_REGION": "us-south",
        "IBM_CLOUD_RESOURCE_GROUP": group,
        "CALL_LOG": str(tmp_path / "calls"),
    }
    result = subprocess.run(
        ["bash", "-c", step["run"]], env=env, capture_output=True, text=True, check=False
    )
    assert result.returncode == 0
    assert (tmp_path / "calls").read_text(encoding="utf-8").splitlines() == (
        ["-r", "us-south"] + (["-g", group] if group else [])
    )


def test_ibm_login_failure_stops_registry_commands(tmp_path: Path) -> None:
    root = Path(__file__).resolve().parents[1]
    workflow = yaml.safe_load(
        (root / ".github/workflows/ibm.yml").read_text(encoding="utf-8")
    )
    script = next(
        step["run"]
        for step in workflow["jobs"]["setup-build-publish-deploy"]["steps"]
        if step["name"] == "Authenticate with IBM Cloud CLI"
    )
    command = tmp_path / "ibmcloud"
    command.write_text(
        '#!/bin/sh\nprintf "%s\\n" "$1" >> "$CALL_LOG"\nexit 1\n', encoding="utf-8"
    )
    command.chmod(0o755)
    env = {
        "PATH": f"{tmp_path}:{os.environ['PATH']}",
        "IBM_CLOUD_API_KEY": "fixture",
        "IBM_CLOUD_REGION": "us-south",
        "IBM_CLOUD_RESOURCE_GROUP": "",
        "CALL_LOG": str(tmp_path / "calls"),
    }
    result = subprocess.run(
        ["bash", "-c", script], env=env, capture_output=True, text=True, check=False
    )
    assert result.returncode != 0
    assert (tmp_path / "calls").read_text(encoding="utf-8").splitlines() == ["login"]


@pytest.mark.parametrize(
    "wait_status,ingress,success",
    [
        (0, [{"ip": "203.0.113.1"}], True),
        (0, [{"hostname": "fixture.example"}], True),
        (0, [], False),
        (0, [{}], False),
        (1, [{"ip": "203.0.113.1"}], False),
    ],
)
def test_ibm_service_requires_allocated_endpoint(
    tmp_path: Path, wait_status: int, ingress: list[dict[str, str]], success: bool
) -> None:
    if not shutil.which("jq"):
        pytest.skip("jq is required for the deployment manifest test")
    root = Path(__file__).resolve().parents[1]
    workflow = yaml.safe_load(
        (root / ".github/workflows/ibm.yml").read_text(encoding="utf-8")
    )
    script = next(
        step["run"]
        for step in workflow["jobs"]["setup-build-publish-deploy"]["steps"]
        if step["name"] == "Deploy to IKS"
    )
    assert script.index("kubectl rollout status") < script.index("kubectl wait")
    assert "--timeout=600s" in script[script.index("kubectl wait"):]
    kubectl = tmp_path / "kubectl"
    kubectl.write_text(
        '#!/bin/sh\n'
        'if [ "$1" = "wait" ]; then exit "$FAKE_WAIT_STATUS"; fi\n'
        'printf "%s\\n" "$FAKE_LB_JSON"\n',
        encoding="utf-8",
    )
    kubectl.chmod(0o755)
    env = {
        "PATH": f"{tmp_path}:{os.environ['PATH']}",
        "DEPLOYMENT_NAME": "fixture",
        "FAKE_WAIT_STATUS": str(wait_status),
        "FAKE_LB_JSON": json.dumps({"status": {"loadBalancer": {"ingress": ingress}}}),
    }
    result = subprocess.run(
        ["bash", "-c", "set -euo pipefail\n" + script[script.index("kubectl wait"):]],
        env=env, capture_output=True, text=True, check=False,
    )
    assert (result.returncode == 0) == success


@pytest.mark.parametrize(
    "cluster,cidrs",
    [
        ("", '["203.0.113.0/24"]'),
        ("example-cluster", '["203.0.113.0/24"]'),
        ("production", ""),
        ("production", "[]"),
        ("production", "[123]"),
        ("production", '["0.0.0.0/0"]'),
        ("production", '["::/0"]'),
        ("production", '["0.0.0.0/1", "128.0.0.0/1"]'),
        ("production", '["::/1", "8000::/1"]'),
        (
            "production",
            '["0.0.0.0/2", "64.0.0.0/2", "128.0.0.0/1", "2001:db8::/32"]',
        ),
        ("production", '["203.0.113.1/24"]'),
        ("production", '["203.0.113.0/255.255.255.0"]'),
        ("production", '["203.0.113.0/024"]'),
        ("production", '["not-a-cidr"]'),
    ],
)
def test_ibm_preflight_rejects_unsafe_deployment_configuration(
    tmp_path: Path, cluster: str, cidrs: str
) -> None:
    root = Path(__file__).resolve().parents[1]
    workflow = yaml.safe_load(
        (root / ".github/workflows/ibm.yml").read_text(encoding="utf-8")
    )
    preflight = workflow["jobs"]["verify-main"]
    deploy_job = workflow["jobs"]["setup-build-publish-deploy"]
    script = preflight["steps"][0]["run"]
    assert deploy_job["needs"] == "verify-main"
    assert "IKS_CLUSTER" in preflight["steps"][0]["env"]
    assert "IKS_ALLOWED_CIDRS_JSON" in preflight["steps"][0]["env"]
    deploy_script = next(
        step for step in deploy_job["steps"] if step["name"] == "Deploy to IKS"
    )["run"]
    assert deploy_script.index("python -c") < deploy_script.index("ibmcloud ks")

    calls = tmp_path / "calls"
    gh = tmp_path / "gh"
    gh.write_text(
        '#!/bin/sh\nprintf "called\\n" >> "$CALL_LOG"\nprintf "%s\\n" "$FAKE_MAIN_SHA"\n',
        encoding="utf-8",
    )
    gh.chmod(0o755)
    env = {
        "PATH": f"{tmp_path}:{os.environ['PATH']}",
        "GITHUB_REPOSITORY": "example/repository",
        "GH_TOKEN": "fixture",
        "CI_HEAD_SHA": "a" * 40,
        "FAKE_MAIN_SHA": "a" * 40,
        "IKS_CLUSTER": cluster,
        "IKS_ALLOWED_CIDRS_JSON": cidrs,
        "IKS_NODEPORT_POLICY_NAME": "fixture-nodeport-guard",
        "IKS_NODEPORT_POLICY_SPEC_SHA256": "a" * 64,
        "CALL_LOG": str(calls),
    }
    result = subprocess.run(
        ["bash", "-c", script],
        cwd=tmp_path,
        env=env,
        capture_output=True,
        text=True,
        check=False,
    )
    assert result.returncode != 0
    if not cluster or cluster.startswith("example-"):
        assert "IKS_CLUSTER repository variable is missing or is a placeholder" in result.stdout
    elif not cidrs:
        assert "IKS_ALLOWED_CIDRS_JSON repository variable is missing" in result.stdout
    else:
        assert "[ERROR] IKS_ALLOWED_CIDRS_JSON" in result.stderr
    assert not calls.exists()


@pytest.mark.parametrize(
    "cluster_response,cloud_status",
    [
        ('{"provider":"vpc-gen2"}', 0),
        ('{"provider":"vpc-classic"}', 0),
        ('{"provider":"satellite"}', 0),
        ('{}', 0),
        ('{"provider":null}', 0),
        ('{"provider":"vpc-gen2"}\n{"provider":"classic"}', 0),
        ('not-json', 0),
        ('{"provider":"classic"}', 1),
    ],
)
def test_ibm_deploy_rejects_unverified_infrastructure(
    tmp_path: Path, cluster_response: str, cloud_status: int
) -> None:
    if not shutil.which("jq"):
        pytest.skip("jq is required for cluster provider validation")
    root = Path(__file__).resolve().parents[1]
    workflow = yaml.safe_load(
        (root / ".github/workflows/ibm.yml").read_text(encoding="utf-8")
    )
    script = next(
        step["run"]
        for step in workflow["jobs"]["setup-build-publish-deploy"]["steps"]
        if step["name"] == "Deploy to IKS"
    )
    cloud = tmp_path / "ibmcloud"
    cloud.write_text(
        '#!/bin/sh\nprintf "%s\\n" "$CLUSTER_RESPONSE"\nexit "$CLOUD_STATUS"\n',
        encoding="utf-8",
    )
    cloud.chmod(0o755)
    kubectl = tmp_path / "kubectl"
    kubectl.write_text('#!/bin/sh\ntouch "$CALL_LOG"\n', encoding="utf-8")
    kubectl.chmod(0o755)
    env = {
        "PATH": f"{tmp_path}:{os.environ['PATH']}",
        "IKS_CLUSTER": "fixture",
        "IKS_ALLOWED_CIDRS_JSON": '["203.0.113.0/24"]',
        "CLUSTER_RESPONSE": cluster_response,
        "CLOUD_STATUS": str(cloud_status),
        "CALL_LOG": str(tmp_path / "kubectl-called"),
    }
    result = subprocess.run(
        ["bash", "-c", script],
        cwd=tmp_path,
        env=env,
        capture_output=True,
        text=True,
        check=False,
    )
    assert result.returncode != 0
    assert not (tmp_path / "kubectl-called").exists()


@pytest.mark.parametrize(
    "cidrs",
    ["[]", '["0.0.0.0/1", "128.0.0.0/1"]', '["::/1", "8000::/1"]'],
)
def test_ibm_deploy_rejects_changed_cidr_configuration_before_cluster_access(
    tmp_path: Path, cidrs: str
) -> None:
    root = Path(__file__).resolve().parents[1]
    workflow = yaml.safe_load(
        (root / ".github/workflows/ibm.yml").read_text(encoding="utf-8")
    )
    deploy_script = next(
        step
        for step in workflow["jobs"]["setup-build-publish-deploy"]["steps"]
        if step["name"] == "Deploy to IKS"
    )["run"]
    calls = tmp_path / "calls"
    for name in ("ibmcloud", "kubectl"):
        command = tmp_path / name
        command.write_text(
            '#!/bin/sh\nprintf "%s\\n" "$*" >> "$CALL_LOG"\n',
            encoding="utf-8",
        )
        command.chmod(0o755)
    env = {
        "PATH": f"{tmp_path}:{os.environ['PATH']}",
        "IKS_CLUSTER": "fixture",
        "IKS_ALLOWED_CIDRS_JSON": cidrs,
        "CALL_LOG": str(calls),
    }
    result = subprocess.run(
        ["bash", "-c", deploy_script],
        cwd=tmp_path,
        env=env,
        capture_output=True,
        text=True,
        check=False,
    )
    assert result.returncode != 0
    assert not calls.exists()


@pytest.mark.parametrize("stage", ["verify-main", "deploy"])
@pytest.mark.parametrize(
    "cidrs,reason",
    [
        ("not-json", "valid JSON"),
        ("[]", "non-empty list"),
        ('[123]', "CIDR strings"),
        ('["203.0.113.1/24"]', "valid network CIDRs"),
        ('["203.0.113.0/024"]', "canonical prefix lengths"),
        ('["0.0.0.0/1", "128.0.0.0/1"]', "entire IP address family"),
        ('["::/1", "8000::/1"]', "entire IP address family"),
    ],
)
def test_ibm_cidr_validation_reports_errors_with_optimized_python(
    tmp_path: Path, stage: str, cidrs: str, reason: str
) -> None:
    root = Path(__file__).resolve().parents[1]
    workflow = yaml.safe_load(
        (root / ".github/workflows/ibm.yml").read_text(encoding="utf-8")
    )
    if stage == "verify-main":
        script = workflow["jobs"]["verify-main"]["steps"][0]["run"]
    else:
        script = next(
            step["run"]
            for step in workflow["jobs"]["setup-build-publish-deploy"]["steps"]
            if step["name"] == "Deploy to IKS"
        )
    env = {
        "PATH": os.environ["PATH"],
        "PYTHONOPTIMIZE": "1",
        "IKS_CLUSTER": "fixture",
        "IKS_ALLOWED_CIDRS_JSON": cidrs,
        "IKS_NODEPORT_POLICY_NAME": "fixture-nodeport-guard",
        "IKS_NODEPORT_POLICY_SPEC_SHA256": "a" * 64,
    }
    result = subprocess.run(
        ["bash", "-c", script],
        cwd=tmp_path,
        env=env,
        capture_output=True,
        text=True,
        check=False,
    )
    assert result.returncode != 0
    assert "IKS_ALLOWED_CIDRS_JSON" in result.stderr
    assert reason in result.stderr
    assert "Traceback" not in result.stderr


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
    dispatched: list[str] = []
    worker_completed = threading.Event()

    class TrackingHandler(HealthHandler):
        def do_GET(self) -> None:
            dispatched.append(self.path)
            super().do_GET()

    class TrackingServer(HealthServer):
        def __init__(self) -> None:
            super().__init__(("127.0.0.1", 0))
            self.RequestHandlerClass = TrackingHandler

        def process_request_thread(
            self, request: socket.socket, client_address: tuple[str, int]
        ) -> None:
            try:
                super().process_request_thread(request, client_address)
            finally:
                worker_completed.set()

    server = TrackingServer()
    thread = threading.Thread(target=server.serve_forever, daemon=True)
    thread.start()
    try:
        with socket.create_connection(server.server_address, timeout=2) as client:
            client.sendall(b"GET /health HTTP/1.1\r\nX-Slow: ")
            time.sleep(0.5)
            client.sendall(b"x\r\n\r\n")
            client.settimeout(1)
            assert client.recv(1) == b""
            assert worker_completed.wait(timeout=2), "expired request worker did not finish"
        assert dispatched == []
    finally:
        server.shutdown()
        thread.join(timeout=2)
        server.server_close()


@pytest.fixture
def started_header_timers(monkeypatch: pytest.MonkeyPatch):
    timers: queue.Queue = queue.Queue()
    all_timers = []

    class StartedTimer:
        def __init__(self, interval, callback):
            self.callback = callback
            self.release = threading.Event()
            self.finished = threading.Event()
            self.daemon = False
            self.thread = threading.Thread(target=self._run, daemon=True)
            all_timers.append(self)

        def _run(self):
            timers.put(self)
            self.release.wait()
            try:
                self.callback()
            finally:
                self.finished.set()

        def start(self):
            self.thread.start()

        def cancel(self):
            pass

        def fire(self):
            self.release.set()
            assert self.finished.wait(timeout=2)

    monkeypatch.setattr(threading, "Timer", StartedTimer)
    yield timers
    for timer in all_timers:
        timer.release.set()
        timer.thread.join(timeout=2)


def test_started_timer_cannot_close_completed_or_later_request(started_header_timers) -> None:
    dispatched = []

    class KeepAliveHandler(HealthHandler):
        protocol_version = "HTTP/1.1"

        def do_GET(self) -> None:
            dispatched.append(self.path)
            super().do_GET()

    server = ThreadingHTTPServer(("127.0.0.1", 0), KeepAliveHandler)
    thread = threading.Thread(target=server.serve_forever, daemon=True)
    thread.start()
    try:
        with closing(HTTPConnection(*server.server_address, timeout=2)) as client:
            client.request("GET", "/health")
            first_timer = started_header_timers.get(timeout=2)
            response = client.getresponse()
            assert response.status == 200
            response.read()

            second_timer = started_header_timers.get(timeout=2)
            client.putrequest("GET", "/health")
            client.putheader("X-Test", "pending")
            first_timer.fire()
            client.endheaders()
            response = client.getresponse()
            assert response.status == 200
            response.read()

            third_timer = started_header_timers.get(timeout=2)
            second_timer.fire()
            client.send(b"GET /health HTTP/1.1\r\nX-Slow: ")
            third_timer.fire()
            assert client.sock.recv(1) == b""
        assert dispatched == ["/health", "/health"]
    finally:
        server.shutdown()
        thread.join(timeout=2)
        server.server_close()


def test_started_timer_is_inert_after_request_exception(
    monkeypatch: pytest.MonkeyPatch, started_header_timers
) -> None:
    class Connection:
        def __init__(self) -> None:
            self.shutdown_called = False

        def shutdown(self, how: int) -> None:
            self.shutdown_called = True

    def fail_request(self) -> None:
        raise ValueError("request failure")

    monkeypatch.setattr(BaseHTTPRequestHandler, "handle_one_request", fail_request)
    handler = HealthHandler.__new__(HealthHandler)
    handler.connection = Connection()
    with pytest.raises(ValueError, match="request failure"):
        handler.handle_one_request()
    started_header_timers.get(timeout=2).fire()
    assert not handler.connection.shutdown_called


def _tracked_server() -> tuple[HealthServer, threading.Event, list[object]]:
    worker_completed = threading.Event()
    errors: list[object] = []

    class TrackedServer(HealthServer):
        def handle_error(self, request: object, client_address: object) -> None:
            errors.append(client_address)
            super().handle_error(request, client_address)

        def process_request_thread(
            self, request: socket.socket, client_address: tuple[str, int]
        ) -> None:
            try:
                super().process_request_thread(request, client_address)
            finally:
                worker_completed.set()

    return TrackedServer(("127.0.0.1", 0)), worker_completed, errors


def test_disconnect_before_response_does_not_raise() -> None:
    server, worker_completed, errors = _tracked_server()
    thread = threading.Thread(target=server.serve_forever, daemon=True)
    thread.start()
    try:
        client = socket.create_connection(server.server_address, timeout=2)
        client.sendall(b"GET /health HTTP/1.1\r\nHost: localhost\r\n\r\n")
        client.close()
        assert worker_completed.wait(timeout=2), "request worker did not finish"
        assert errors == []
    finally:
        server.shutdown()
        thread.join(timeout=2)
        server.server_close()


def test_inherited_post_error_does_not_raise_on_disconnect() -> None:
    server, worker_completed, errors = _tracked_server()
    thread = threading.Thread(target=server.serve_forever, daemon=True)
    thread.start()
    try:
        client = socket.create_connection(server.server_address, timeout=2)
        client.sendall(b"POST /health HTTP/1.1\r\nHost: localhost\r\n\r\n")
        client.close()
        assert worker_completed.wait(timeout=2), "request worker did not finish"
        assert errors == []
    finally:
        server.shutdown()
        thread.join(timeout=2)
        server.server_close()


def test_response_write_suppresses_only_expected_disconnect_errors() -> None:
    class Writer:
        def __init__(self, error: Exception) -> None:
            self.error = error

        def write(self, body: bytes) -> None:
            raise self.error

    class Response:
        def __init__(self, error: Exception) -> None:
            self.wfile = Writer(error)

        def send_response(self, status: int) -> None:
            return

        def send_header(self, name: str, value: str) -> None:
            return

        def end_headers(self) -> None:
            return

    for error in (BrokenPipeError(), ConnectionResetError(), ConnectionAbortedError()):
        HealthHandler._send_json(Response(error), 200, {"status": "ok"})
    with pytest.raises(TimeoutError):
        HealthHandler._send_json(Response(TimeoutError()), 200, {"status": "ok"})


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


def test_server_limits_connections_per_client() -> None:
    class LimitedServer(HealthServer):
        connection_limit = 2
        per_client_connection_limit = 1

        def __init__(self) -> None:
            self._accepted_connections = 0
            super().__init__(("127.0.0.1", 0))

        def get_request(self):
            request, client_address = super().get_request()
            self._accepted_connections += 1
            client = "client-a" if self._accepted_connections < 3 else "client-b"
            return request, (client, client_address[1])

    server = LimitedServer()
    thread = threading.Thread(target=server.serve_forever, daemon=True)
    thread.start()
    try:
        with socket.create_connection(("127.0.0.1", server.server_port), timeout=2) as idle:
            idle.sendall(b"GET /health HTTP/1.1\r\n")
            with socket.create_connection(
                ("127.0.0.1", server.server_port), timeout=2
            ) as rejected:
                rejected.settimeout(2)
                assert rejected.recv(1) == b""

            with closing(HTTPConnection("127.0.0.1", server.server_port, timeout=2)) as other_client:
                other_client.request("GET", "/health")
                response = other_client.getresponse()
                assert response.status == 200
                assert json.loads(response.read()) == {
                    "service": "morskamary",
                    "status": "ok",
                }
        assert server._accepted_connections == 3
    finally:
        server.shutdown()
        thread.join(timeout=2)
        server.server_close()


@pytest.mark.skipif(not shutil.which("jq"), reason="jq is required for policy validation")
def test_nodeport_guard_policy_fails_closed_and_accepts_verified_policy(
    tmp_path: Path,
) -> None:
    root = Path(__file__).resolve().parents[1]
    workflow = yaml.safe_load(
        (root / ".github/workflows/ibm.yml").read_text(encoding="utf-8")
    )
    job = workflow["jobs"]["setup-build-publish-deploy"]
    policy_check = next(
        step for step in job["steps"] if step["name"] == "Verify NodePort guard policy"
    )["run"]
    command = tmp_path / "kubectl"
    command.write_text(
        "#!/bin/sh\n"
        'if [ "$1" = "config" ]; then exit 0; fi\n'
        'if [ "$1" = "get" ]; then cat "$POLICY_FILE"; exit 0; fi\n'
        'exit 1\n',
        encoding="utf-8",
    )
    command.chmod(0o755)
    ibmcloud = tmp_path / "ibmcloud"
    ibmcloud.write_text("#!/bin/sh\nexit 0\n", encoding="utf-8")
    ibmcloud.chmod(0o755)
    env = {
        "PATH": f"{tmp_path}:{os.environ['PATH']}",
        "IKS_CLUSTER": "fixture",
        "IKS_ALLOWED_CIDRS_JSON": '["203.0.113.0/24"]',
        "POLICY_FILE": str(tmp_path / "policy.json"),
    }

    missing = subprocess.run(
        ["bash", "-c", policy_check], env=env, capture_output=True, text=True, check=False,
    )
    assert missing.returncode != 0
    assert "NodePort guard policy name and approved spec SHA-256 are required" in missing.stdout

    spec = {
        "order": 10,
        "selector": "has(kubernetes-host)",
        "preDNAT": True,
        "applyOnForward": True,
        "types": ["Ingress"],
        "ingress": [
            {"action": "Allow", "source": {"nets": ["203.0.113.0/24"]}},
            {"action": "Deny"},
        ],
    }
    policy = {
        "apiVersion": "projectcalico.org/v3",
        "kind": "GlobalNetworkPolicy",
        "metadata": {"name": "fixture-nodeport-guard"},
        "spec": spec,
    }
    (tmp_path / "policy.json").write_text(json.dumps(policy), encoding="utf-8")
    env.update(
        IKS_NODEPORT_POLICY_NAME="fixture-nodeport-guard",
        IKS_NODEPORT_POLICY_SPEC_SHA256=hashlib.sha256(
            json.dumps(spec, sort_keys=True, separators=(",", ":")).encode("utf-8")
        ).hexdigest(),
    )
    verified = subprocess.run(
        ["bash", "-c", policy_check], env=env, capture_output=True, text=True, check=False,
    )
    assert verified.returncode == 0, verified.stderr

    for mutation in ("hash", "allowlist", "deny", "prednat", "forward", "name"):
        changed = json.loads(json.dumps(policy))
        if mutation == "allowlist":
            changed["spec"]["ingress"][0]["source"]["nets"] = ["198.51.100.0/24"]
        elif mutation == "deny":
            changed["spec"]["ingress"][1]["action"] = "Allow"
        elif mutation == "prednat":
            changed["spec"]["preDNAT"] = False
        elif mutation == "forward":
            changed["spec"]["applyOnForward"] = False
        elif mutation == "name":
            changed["metadata"]["name"] = "other-policy"
        (tmp_path / "policy.json").write_text(json.dumps(changed), encoding="utf-8")
        env["IKS_NODEPORT_POLICY_SPEC_SHA256"] = hashlib.sha256(
            json.dumps(changed["spec"], sort_keys=True, separators=(",", ":")).encode("utf-8")
        ).hexdigest()
        if mutation == "hash":
            env["IKS_NODEPORT_POLICY_SPEC_SHA256"] = "0" * 64
        rejected = subprocess.run(
            ["bash", "-c", policy_check], env=env, capture_output=True, text=True, check=False,
        )
        assert rejected.returncode != 0, mutation
        expected = "does not match" if mutation == "hash" else "not the approved"
        assert expected in rejected.stdout, mutation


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


def test_default_per_client_limit_rejects_fifth_connection_and_reuses_slots() -> None:
    assert HealthServer.per_client_connection_limit == 4
    assert HealthServer.connection_limit == 32
    server = HealthServer(("127.0.0.1", 0))
    thread = threading.Thread(target=server.serve_forever, daemon=True)
    thread.start()
    address = ("127.0.0.1", server.server_port)

    def wait_for_slots(expected: int) -> None:
        deadline = time.monotonic() + 5
        while server._client_slots.get("127.0.0.1", 0) != expected:
            assert time.monotonic() < deadline
            time.sleep(0.01)

    try:
        idle = [socket.create_connection(address, timeout=2) for _ in range(4)]
        try:
            for conn in idle:
                conn.sendall(b"GET /health HTTP/1.1\r\n")
            wait_for_slots(4)
            with socket.create_connection(address, timeout=2) as fifth:
                fifth.settimeout(2)
                assert fifth.recv(1) == b""
        finally:
            for conn in idle:
                conn.close()
        wait_for_slots(0)
        with closing(HTTPConnection(*address, timeout=2)) as reused:
            reused.request("GET", "/health")
            assert reused.getresponse().status == 200
    finally:
        server.shutdown()
        thread.join(timeout=2)
        server.server_close()


def test_compose_keeps_manifest_batch_command() -> None:
    root = Path(__file__).resolve().parents[1]
    compose = yaml.safe_load((root / "compose.yaml").read_text(encoding="utf-8"))
    service = compose["services"]["morskamary"]
    assert service["image"] == "python:3.12"
    assert service["volumes"] == [".:/app"]
    assert service["command"] == [
        "sh", "-c", "unmerged=$(git ls-files --unmerged) && "
        "if [ -n \"$$unmerged\" ]; then echo '[ERROR] Resolve and stage merge conflicts "
        "before generating the manifest' >&2; exit 1; fi && "
        "exec python scripts/generate_manifest.py"
    ]
    assert service["environment"] == {
        "GIT_CONFIG_COUNT": "1",
        "GIT_CONFIG_KEY_0": "safe.directory",
        "GIT_CONFIG_VALUE_0": "/app",
        "REQUIRE_TRACKED_MANIFEST": "true",
    }


@pytest.mark.skipif(
    os.environ.get("RUN_COMPOSE_INTEGRATION") != "true",
    reason="set RUN_COMPOSE_INTEGRATION=true to run the Docker Compose integration",
)
def test_compose_manifest_excludes_untracked_files(tmp_path: Path) -> None:
    root = Path(__file__).resolve().parents[1]
    shutil.copyfile(root / "compose.yaml", tmp_path / "compose.yaml")
    (tmp_path / "scripts").mkdir()
    shutil.copyfile(
        root / "scripts/generate_manifest.py", tmp_path / "scripts/generate_manifest.py"
    )
    (tmp_path / ".gitignore").write_text("ignored.txt\n", encoding="utf-8")
    (tmp_path / "tracked.txt").write_text("tracked\n", encoding="utf-8")
    subprocess.run(["git", "init", "-q", str(tmp_path)], check=True)
    subprocess.run(
        ["git", "-C", str(tmp_path), "add", "compose.yaml", "scripts", ".gitignore",
         "tracked.txt"],
        check=True,
    )
    (tmp_path / "untracked.txt").write_text("untracked\n", encoding="utf-8")
    (tmp_path / "ignored.txt").write_text("ignored\n", encoding="utf-8")
    subprocess.run(
        ["docker", "compose", "-f", str(tmp_path / "compose.yaml"), "run", "--rm",
         "--no-deps", "morskamary"],
        check=True, capture_output=True, text=True,
    )
    import csv

    with (tmp_path / "MANIFEST_SOURCES.csv").open(encoding="utf-8", newline="") as stream:
        names = {row["file_name"] for row in csv.DictReader(stream)}
    assert "tracked.txt" in names
    assert "untracked.txt" not in names
    assert "ignored.txt" not in names
    before = (tmp_path / "MANIFEST_SOURCES.csv").read_bytes()
    blob = subprocess.run(
        ["git", "-C", str(tmp_path), "hash-object", "-w", "--stdin"],
        input="conflict\n", check=True, capture_output=True, text=True,
    ).stdout.strip()
    subprocess.run(
        ["git", "-C", str(tmp_path), "update-index", "--force-remove", "tracked.txt"],
        check=True,
    )
    subprocess.run(
        ["git", "-C", str(tmp_path), "update-index", "--index-info"],
        input=f"100644 {blob} 1\ttracked.txt\n100644 {blob} 2\ttracked.txt\n"
              f"100644 {blob} 3\ttracked.txt\n",
        check=True, text=True,
    )
    conflicted = subprocess.run(
        ["docker", "compose", "-f", str(tmp_path / "compose.yaml"), "run", "--rm",
         "--no-deps", "morskamary"],
        check=False, capture_output=True, text=True,
    )
    assert conflicted.returncode != 0
    assert "Resolve and stage merge conflicts" in conflicted.stderr
    assert (tmp_path / "MANIFEST_SOURCES.csv").read_bytes() == before
    (tmp_path / "tracked.txt").write_text("resolved\n", encoding="utf-8")
    subprocess.run(
        ["git", "-C", str(tmp_path), "add", "tracked.txt"],
        check=True,
    )
    resolved = subprocess.run(
        ["docker", "compose", "-f", str(tmp_path / "compose.yaml"), "run", "--rm",
         "--no-deps", "morskamary"],
        check=False, capture_output=True, text=True,
    )
    assert resolved.returncode == 0, resolved.stderr
    assert (tmp_path / "MANIFEST_SOURCES.csv").read_bytes() == before
    shutil.rmtree(tmp_path / ".git")
    failed = subprocess.run(
        ["docker", "compose", "-f", str(tmp_path / "compose.yaml"), "run", "--rm",
         "--no-deps", "morskamary"],
        check=False, capture_output=True, text=True,
    )
    assert failed.returncode != 0
    assert (tmp_path / "MANIFEST_SOURCES.csv").read_bytes() == before
