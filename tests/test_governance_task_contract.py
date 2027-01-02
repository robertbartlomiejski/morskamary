import shutil
import subprocess
from pathlib import Path

import pytest


REPO_ROOT = Path(__file__).resolve().parents[1]


def test_root_agents_declares_required_task_start_contract() -> None:
    content = (REPO_ROOT / "AGENTS.md").read_text(encoding="utf-8")

    for token in (
        ".github/copilot-instructions.md",
        "docs/AGENT_WORKING_AGREEMENT.md",
        "config/live_query_protocol.yml",
        "current branch and base SHA",
        "relevant open PRs and overlapping files",
        "validation commands",
        "live-research",
        "Never print `.env` contents.",
    ):
        assert token in content


def test_linked_competence_workflows_use_all_canonical_qmbd_axes() -> None:
    prompt = (REPO_ROOT / ".github" / "add-competence.prompt.md").read_text(
        encoding="utf-8"
    )
    skill = (REPO_ROOT / ".github" / "integrate-literature.skill.md").read_text(
        encoding="utf-8"
    )

    prompt_axis_rows = (
        "**MARINE** | M |",
        "**MARITIME** | T |",
        "**OCEANIC** | O |",
        "**HYDRONIZATION** | H |",
    )
    literature_axis_rows = (
        "**MARINE (M)**",
        "**MARITIME (T)**",
        "**OCEANIC (O)**",
        "**HYDRONIZATION (H)**",
    )

    for row in prompt_axis_rows:
        assert row in prompt
    for row in literature_axis_rows:
        assert row in skill

    assert "Tripartite Model of Blue Dynamics" not in prompt
    assert "Typical TMBD Axis" not in skill


@pytest.mark.parametrize(
    ("python_version", "py_version", "selected"),
    (
        ("3.9.19", "3.8.0", None),
        ("3.9.19", "3.12.1", "py"),
        ("3.10.0", "3.12.1", "python"),
        ("3.12.1", "3.8.0", "python"),
        ("4.0.0", "3.8.0", "python"),
    ),
)
def test_optional_setup_enforces_python_minimum(
    python_version: str, py_version: str, selected: str | None
) -> None:
    pwsh = shutil.which("pwsh")
    if not pwsh:
        pytest.skip("PowerShell is not installed")
    content = (REPO_ROOT / "Deploy-CopilotSynergy.ps1").read_text(encoding="utf-8")
    prerequisite = content.split("# ── Prerequisite: Python >=3.10", 1)[1]
    prerequisite = prerequisite.split("# ── Step 1/4:", 1)[0].split("\n", 1)[1]
    result = subprocess.run(
        [
            pwsh,
            "-NoProfile",
            "-Command",
            f"function python {{ $global:LASTEXITCODE = 0; 'Python {python_version}' }}\n"
            f"function py {{ $global:LASTEXITCODE = 0; 'Python {py_version}' }}\n"
            + prerequisite
            + '\nWrite-Output "Selected: $pythonCmd"',
        ],
        capture_output=True,
        text=True,
        check=False,
    )
    expected_exit = 1 if selected is None else 0
    assert result.returncode == expected_exit, result.stdout + result.stderr
    if selected is None:
        assert f"Python {py_version} detected via 'py', but >=3.10 is required." in result.stdout
    else:
        assert f"Selected: {selected}" in result.stdout.splitlines()


def test_optional_setup_troubleshooting_matches_python_requirement() -> None:
    guide = (REPO_ROOT / "COPILOT_MCP_SETUP.md").read_text(encoding="utf-8")
    assert "Python X.Y.Z detected, but >=3.10 is required." in guide
    assert "Python X.Y.Z detected, but >=3.9 is required." not in guide


def test_legacy_demonstrations_do_not_claim_four_axis_validation() -> None:
    readme = (REPO_ROOT / "README.md").read_text(encoding="utf-8")
    setup = (REPO_ROOT / "setup_one_click.ps1").read_text(encoding="utf-8")
    workspace = (REPO_ROOT / "demo_workspace_instructions.py").read_text(
        encoding="utf-8"
    )
    additional = (REPO_ROOT / "demo_additional_tasks.py").read_text(encoding="utf-8")
    assert "does not validate all four QMBD axes" in readme
    assert "does not validate all four QMBD axes" in setup
    assert "TMBD axes validated:" not in workspace
    assert "requires balance across all 3 TMBD axes" not in additional


def test_pr_template_requires_start_state_and_validation_reporting() -> None:
    content = (REPO_ROOT / ".github" / "PULL_REQUEST_TEMPLATE.md").read_text(
        encoding="utf-8"
    )

    for token in (
        "### Current branch / base SHA",
        "### Relevant open PRs / overlapping files",
        "### Paths in scope",
        "### Authoritative scientific/configuration source",
        "### Acceptance criteria",
        "### Validation commands",
        "Generated artifacts, manifests, and checksums remain complete where applicable",
        "A regression test demonstrates the previous failure mode",
        "This PR body states exactly what was and was not validated",
    ):
        assert token in content


def test_working_agreement_limits_tmbd_to_historical_context() -> None:
    text = (REPO_ROOT / "docs" / "AGENT_WORKING_AGREEMENT.md").read_text(
        encoding="utf-8"
    )
    mission = text.split("## 1) Shared mission lock", 1)[1].split("## 2)", 1)[0]
    qmbd_line = next(line for line in mission.splitlines() if "policy relevance" in line)
    assert "TMBD" not in qmbd_line
    assert "`HYDRONIZATION`/`H`" in qmbd_line
    assert (
        "- [ ] Mention TMBD only when describing legacy sources or the historical "
        "framework; it must not drive classification, hypothesis outcomes, "
        "policy claims or reproducible outputs."
    ) in " ".join(mission.split())
