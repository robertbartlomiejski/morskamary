"""Tests for scripts.changelog_guard."""

from __future__ import annotations

import subprocess
from pathlib import Path

import pytest

from scripts import changelog_guard


class TestRequiresChangelogForFile:
    """Unit tests for changelog trigger detection."""

    @pytest.mark.parametrize(
        ("path", "expected"),
        [
            ("scripts/generate_manifest.py", True),
            ("prompts/example.txt", True),
            ("templates/example.md", True),
            ("data/derived/table.json", True),
            ("folder/report.csv", True),
            ("folder/report.xlsx", True),
            ("folder/policy.pdf", True),
            ("CITATION.txt", True),
            ("DATA_GOVERNANCE.txt", True),
            ("LLM_CONTEXT_INSTRUCTION.txt", True),
            ("CHANGELOG.txt", False),
            ("README.md", False),
            ("docs/overview.md", False),
            ("src/core.py", False),
        ],
    )
    def test_trigger_matrix(self, path: str, expected: bool) -> None:
        """Only substantive tracked artifacts should trigger changelog enforcement."""
        assert changelog_guard.requires_changelog_for_file(path) is expected

    def test_normalizes_relative_and_windows_paths(self) -> None:
        """Normalization should keep git-style comparisons stable."""
        assert changelog_guard.normalize_changed_file("./scripts\\tool.py") == "scripts/tool.py"


class TestEvaluateChangedFiles:
    """Tests for aggregate changelog evaluation."""

    def test_only_changelog_update_does_not_require_guard(self) -> None:
        """A lone changelog edit should pass without extra triggers."""
        result = changelog_guard.evaluate_changed_files(["CHANGELOG.txt"])

        assert result.requires_changelog is False
        assert result.has_changelog_update is True
        assert result.missing_changelog is False
        assert result.triggering_files == ()

    def test_triggering_change_without_changelog_fails(self) -> None:
        """Substantive changes without CHANGELOG.txt should fail the guard."""
        result = changelog_guard.evaluate_changed_files(
            ["scripts/export_live_research_records.py", "tests/test_export_live_research_records.py"]
        )

        assert result.requires_changelog is True
        assert result.has_changelog_update is False
        assert result.missing_changelog is True
        assert result.triggering_files == ("scripts/export_live_research_records.py",)

    def test_triggering_change_with_changelog_passes(self) -> None:
        """Substantive changes plus CHANGELOG.txt should pass the guard."""
        result = changelog_guard.evaluate_changed_files(
            ["data/derived/example.csv", "CHANGELOG.txt"]
        )

        assert result.requires_changelog is True
        assert result.has_changelog_update is True
        assert result.missing_changelog is False

    def test_blank_entries_are_ignored(self) -> None:
        """Empty lines from git diff output should not affect the result."""
        result = changelog_guard.evaluate_changed_files(["", " ", "\n", "README.md"])

        assert result.changed_files == ("README.md",)
        assert result.requires_changelog is False


class TestDiffChangedFiles:
    """Tests for git diff integration."""

    @pytest.mark.parametrize("published", [False, True])
    def test_deepens_base_before_fetching_head(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch, published: bool
    ) -> None:
        """A locally available head does not have to be fetchable from origin."""
        remote = tmp_path / "remote"
        checkout = tmp_path / "checkout"
        remote.mkdir()
        checkout.mkdir()

        def git(repo: Path, *args: str) -> str:
            return subprocess.run(
                ["git", *args], cwd=repo, check=True, capture_output=True, text=True
            ).stdout.strip()

        git(remote, "init", "-q", "--initial-branch=main")
        git(remote, "config", "user.email", "test@example.invalid")
        git(remote, "config", "user.name", "Test")
        (remote / "CHANGELOG.txt").write_text("initial\n")
        git(remote, "add", ".")
        git(remote, "commit", "-qm", "initial")
        git(remote, "commit", "--allow-empty", "-qm", "base tip")
        git(checkout, "init", "-q")
        git(checkout, "config", "user.email", "test@example.invalid")
        git(checkout, "config", "user.name", "Test")
        git(checkout, "remote", "add", "origin", remote.as_uri())
        git(checkout, "fetch", "-q", "--depth=1", "origin", "main")
        git(checkout, "checkout", "-q", "--detach", "FETCH_HEAD")
        (checkout / "scripts").mkdir()
        (checkout / "scripts" / "tool.py").write_text("pass\n")
        git(checkout, "add", ".")
        git(checkout, "commit", "-qm", "local head")
        head = git(checkout, "rev-parse", "HEAD")
        git(remote, "commit", "--allow-empty", "-qm", "new base tip")
        git(checkout, "fetch", "-q", "--depth=1", "origin", "main")
        if published:
            git(remote, "fetch", "-q", checkout.as_uri(), "HEAD:refs/heads/feature")
        assert git(checkout, "rev-parse", "--is-shallow-repository") == "true"

        real_run = subprocess.run
        fetches: list[tuple[str, ...]] = []

        def record_fetches(*args, **kwargs):  # type: ignore[no-untyped-def]
            command = tuple(args[0])
            if command[:2] == ("git", "fetch"):
                fetches.append(command)
            return real_run(*args, **kwargs)

        monkeypatch.setattr(changelog_guard.subprocess, "run", record_fetches)
        assert changelog_guard.diff_changed_files("main", repo_root=checkout) == (
            "scripts/tool.py",
        )
        assert fetches == [(
            "git", "fetch", "--no-tags", "--deepen=200", "origin",
            "+refs/heads/main:refs/remotes/origin/main",
        )]
        assert git(checkout, "rev-parse", "HEAD") == head

    @pytest.mark.parametrize("base_state", ["missing", "stale"])
    @pytest.mark.parametrize("merge_tip", [False, True])
    def test_recovers_shallow_single_branch_history(
        self, tmp_path: Path, base_state: str, merge_tip: bool
    ) -> None:
        """Recover real shallow PR history and refresh an untracked base branch."""
        remote = tmp_path / "remote"
        checkout = tmp_path / "checkout"
        remote.mkdir()
        checkout.mkdir()

        def git(repo: Path, *args: str) -> str:
            return subprocess.run(
                ["git", *args], cwd=repo, check=True, capture_output=True, text=True
            ).stdout.strip()

        git(remote, "init", "-q", "--initial-branch=main")
        git(remote, "config", "user.email", "test@example.invalid")
        git(remote, "config", "user.name", "Test")
        (remote / "CHANGELOG.txt").write_text("initial\n")
        git(remote, "add", ".")
        git(remote, "commit", "-qm", "initial")
        initial = git(remote, "rev-parse", "HEAD")
        git(remote, "branch", "feature")
        (remote / "CHANGELOG.txt").write_text("base only\n")
        git(remote, "commit", "-qam", "base changelog")
        base_tip = git(remote, "rev-parse", "HEAD")
        git(remote, "checkout", "-q", "feature")
        (remote / "scripts").mkdir()
        (remote / "scripts" / "tool.py").write_text("pass\n")
        git(remote, "add", ".")
        git(remote, "commit", "-qm", "feature without changelog")
        if merge_tip:
            git(remote, "merge", "--no-ff", "-qm", "PR merge", "main")
        head_tip = git(remote, "rev-parse", "HEAD")

        git(checkout, "init", "-q")
        git(checkout, "remote", "add", "-t", "feature", "origin", remote.as_uri())
        git(checkout, "fetch", "-q", "--depth=1", "origin", "feature")
        git(checkout, "checkout", "-q", "--detach", "FETCH_HEAD")
        if base_state == "stale":
            git(checkout, "fetch", "-q", "--depth=1", "origin", initial)
            git(checkout, "update-ref", "refs/remotes/origin/main", initial)
        assert git(checkout, "rev-parse", "--is-shallow-repository") == "true"
        assert git(checkout, "config", "--get-all", "remote.origin.fetch") == (
            "+refs/heads/feature:refs/remotes/origin/feature"
        )

        assert changelog_guard.diff_changed_files("main", repo_root=checkout) == (
            "scripts/tool.py",
        )
        assert git(checkout, "rev-parse", "origin/main") == base_tip
        assert git(checkout, "rev-parse", "HEAD") == head_tip
        assert changelog_guard.main(
            ["--base-ref", "main", "--repo-root", str(checkout)]
        ) == 1

    def test_rejects_empty_base_ref(self) -> None:
        """An empty base ref should fail fast before running git."""
        with pytest.raises(ValueError, match="base_ref must not be empty"):
            changelog_guard.diff_changed_files(" ")

    def test_raises_when_git_merge_base_fails(
        self, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        """Unrecoverable merge-base failures should surface actionable context."""

        calls: list[tuple[str, ...]] = []

        def fake_run(*args, **kwargs):  # type: ignore[no-untyped-def]
            command = tuple(args[0])
            calls.append(command)

            class Result:
                returncode = 128
                stdout = ""
                stderr = "fatal: bad revision"

            if command == ("git", "rev-parse", "--is-shallow-repository"):
                Result.returncode = 0
                Result.stdout = "false\n"
                Result.stderr = ""

            return Result()

        monkeypatch.setattr(changelog_guard.subprocess, "run", fake_run)

        with pytest.raises(
            RuntimeError,
            match=r"git merge-base origin/main HEAD failed: fatal: bad revision",
        ):
            changelog_guard.diff_changed_files("main")
        assert calls == [
            ("git", "merge-base", "origin/main", "HEAD"),
            ("git", "rev-parse", "--is-shallow-repository"),
        ]

    def test_returns_normalized_changed_files(
        self, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        """git merge-base + diff output should be normalized and filtered."""

        class Result:
            def __init__(self, returncode: int, stdout: str, stderr: str) -> None:
                self.returncode = returncode
                self.stdout = stdout
                self.stderr = stderr

        def fake_run(*args, **kwargs):  # type: ignore[no-untyped-def]
            command = tuple(args[0])
            if command[:3] == ("git", "merge-base", "origin/main"):
                return Result(0, "abc123\n", "")
            if command == ("git", "diff", "--name-only", "abc123..HEAD"):
                return Result(0, "./scripts/tool.py\nCHANGELOG.txt\n\n", "")
            raise AssertionError(f"unexpected command: {command}")

        monkeypatch.setattr(changelog_guard.subprocess, "run", fake_run)

        assert changelog_guard.diff_changed_files("main") == (
            "scripts/tool.py",
            "CHANGELOG.txt",
        )

    def test_fails_closed_when_no_merge_base(
        self, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        """A missing ancestor must not use a misleading endpoint comparison."""

        class Result:
            def __init__(self, returncode: int, stdout: str, stderr: str) -> None:
                self.returncode = returncode
                self.stdout = stdout
                self.stderr = stderr

        calls: list[tuple[str, ...]] = []

        def fake_run(*args, **kwargs):  # type: ignore[no-untyped-def]
            command = tuple(args[0])
            calls.append(command)
            if command == ("git", "merge-base", "origin/main", "HEAD"):
                return Result(1, "", "")
            if command == ("git", "rev-parse", "--is-shallow-repository"):
                return Result(0, "false\n", "")
            raise AssertionError(f"unexpected command: {command}")

        monkeypatch.setattr(changelog_guard.subprocess, "run", fake_run)

        with pytest.raises(RuntimeError, match="no common ancestor found"):
            changelog_guard.diff_changed_files("main")
        assert calls == [
            ("git", "merge-base", "origin/main", "HEAD"),
            ("git", "rev-parse", "--is-shallow-repository"),
        ]

    @pytest.mark.parametrize("initial_status", [1, 128])
    def test_retries_fetch_for_shallow_history(
        self, monkeypatch: pytest.MonkeyPatch, initial_status: int
    ) -> None:
        """A successful retry recovers even after an initial fatal status."""

        class Result:
            def __init__(self, returncode: int, stdout: str, stderr: str) -> None:
                self.returncode = returncode
                self.stdout = stdout
                self.stderr = stderr

        calls: list[tuple[str, ...]] = []

        def fake_run(*args, **kwargs):  # type: ignore[no-untyped-def]
            command = tuple(args[0])
            calls.append(command)
            if command == ("git", "merge-base", "origin/main", "HEAD"):
                if calls.count(command) == 1:
                    return Result(initial_status, "", "")
                return Result(0, "def456\n", "")
            if command == ("git", "rev-parse", "--is-shallow-repository"):
                return Result(0, "true\n", "")
            if command == (
                "git", "fetch", "--no-tags", "--deepen=200", "origin",
                "+refs/heads/main:refs/remotes/origin/main",
            ):
                return Result(0, "", "")
            if command == ("git", "diff", "--name-only", "def456..HEAD"):
                return Result(0, "scripts/tool.py\nCHANGELOG.txt\n", "")
            raise AssertionError(f"unexpected command: {command}")

        monkeypatch.setattr(changelog_guard.subprocess, "run", fake_run)

        assert changelog_guard.diff_changed_files("main") == (
            "scripts/tool.py",
            "CHANGELOG.txt",
        )
        assert calls == [
            ("git", "merge-base", "origin/main", "HEAD"),
            ("git", "rev-parse", "--is-shallow-repository"),
            (
                "git", "fetch", "--no-tags", "--deepen=200", "origin",
                "+refs/heads/main:refs/remotes/origin/main",
            ),
            ("git", "merge-base", "origin/main", "HEAD"),
            ("git", "diff", "--name-only", "def456..HEAD"),
        ]

    def test_raises_when_fetch_fails(
        self, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        """A failed deepen cannot be hidden by a successful endpoint diff."""

        class Result:
            def __init__(self, returncode: int, stdout: str, stderr: str) -> None:
                self.returncode = returncode
                self.stdout = stdout
                self.stderr = stderr

        def fake_run(*args, **kwargs):  # type: ignore[no-untyped-def]
            command = tuple(args[0])
            if command == ("git", "merge-base", "origin/main", "HEAD"):
                return Result(1, "", "fatal: no merge base")
            if command == ("git", "rev-parse", "--is-shallow-repository"):
                return Result(0, "true\n", "")
            if command == (
                "git", "fetch", "--no-tags", "--deepen=200", "origin",
                "+refs/heads/main:refs/remotes/origin/main",
            ):
                return Result(1, "", "fatal: could not deepen history")
            raise AssertionError(f"unexpected command: {command}")

        monkeypatch.setattr(changelog_guard.subprocess, "run", fake_run)

        with pytest.raises(
            RuntimeError,
            match=(
                r"git fetch --no-tags --deepen=200 origin "
                r"\+refs/heads/main:refs/remotes/origin/main failed: fatal: could not deepen history"
            ),
        ):
            changelog_guard.diff_changed_files("main")

    @pytest.mark.parametrize("head_fetch_status", [0, 1])
    def test_fetches_head_only_after_base_retry_fails(
        self, monkeypatch: pytest.MonkeyPatch, head_fetch_status: int
    ) -> None:
        calls: list[tuple[str, ...]] = []
        merge_base = ("git", "merge-base", "origin/main", "HEAD")
        base_fetch = (
            "git", "fetch", "--no-tags", "--deepen=200", "origin",
            "+refs/heads/main:refs/remotes/origin/main",
        )
        head_fetch = ("git", "fetch", "--no-tags", "--deepen=200", "origin", "abc123")

        def fake_run(*args, **kwargs):  # type: ignore[no-untyped-def]
            command = tuple(args[0])
            calls.append(command)
            if command == merge_base:
                status = 0 if calls.count(merge_base) == 3 else 1
                return subprocess.CompletedProcess(command, status, "def456\n" if status == 0 else "", "")
            if command == ("git", "rev-parse", "--is-shallow-repository"):
                return subprocess.CompletedProcess(command, 0, "true\n", "")
            if command == base_fetch:
                return subprocess.CompletedProcess(command, 0, "", "")
            if command == ("git", "rev-parse", "--verify", "HEAD^{commit}"):
                return subprocess.CompletedProcess(command, 0, "abc123\n", "")
            if command == head_fetch:
                return subprocess.CompletedProcess(command, head_fetch_status, "", "head fetch failed")
            if command == ("git", "diff", "--name-only", "def456..HEAD"):
                return subprocess.CompletedProcess(command, 0, "scripts/tool.py\n", "")
            raise AssertionError(f"unexpected command: {command}")

        monkeypatch.setattr(changelog_guard.subprocess, "run", fake_run)
        if head_fetch_status:
            with pytest.raises(RuntimeError, match="head fetch failed"):
                changelog_guard.diff_changed_files("main")
        else:
            assert changelog_guard.diff_changed_files("main") == ("scripts/tool.py",)
        assert calls[:6] == [
            merge_base,
            ("git", "rev-parse", "--is-shallow-repository"),
            base_fetch,
            merge_base,
            ("git", "rev-parse", "--verify", "HEAD^{commit}"),
            head_fetch,
        ]
        assert calls.count(merge_base) == (2 if head_fetch_status else 3)

    @pytest.mark.parametrize("status,stdout", [(128, ""), (0, "")])
    def test_raises_before_fetch_when_head_cannot_be_resolved(
        self, monkeypatch: pytest.MonkeyPatch, status: int, stdout: str
    ) -> None:
        def fake_run(*args, **kwargs):  # type: ignore[no-untyped-def]
            command = tuple(args[0])
            if command[1] == "merge-base":
                return subprocess.CompletedProcess(command, 1, "", "")
            if command == ("git", "rev-parse", "--is-shallow-repository"):
                return subprocess.CompletedProcess(command, 0, "true\n", "")
            if command == (
                "git", "fetch", "--no-tags", "--deepen=200", "origin",
                "+refs/heads/main:refs/remotes/origin/main",
            ):
                return subprocess.CompletedProcess(command, 0, "", "")
            if command == ("git", "rev-parse", "--verify", "feature^{commit}"):
                return subprocess.CompletedProcess(command, status, stdout, "")
            raise AssertionError(f"unexpected command: {command}")

        monkeypatch.setattr(changelog_guard.subprocess, "run", fake_run)
        with pytest.raises(RuntimeError, match=r"git rev-parse --verify feature\^\{commit\} failed"):
            changelog_guard.diff_changed_files("main", head_ref="feature")

    @pytest.mark.parametrize(
        "status,stdout,stderr", [(128, "", "fatal: not a repository"), (0, "unknown\n", "")]
    )
    def test_raises_when_shallow_status_cannot_be_determined(
        self, monkeypatch: pytest.MonkeyPatch, status: int, stdout: str, stderr: str
    ) -> None:
        def fake_run(*args, **kwargs):  # type: ignore[no-untyped-def]
            command = tuple(args[0])
            if command[1] == "merge-base":
                return subprocess.CompletedProcess(command, 1, "", "")
            if command[1] == "rev-parse":
                return subprocess.CompletedProcess(command, status, stdout, stderr)
            raise AssertionError(f"unexpected command: {command}")

        monkeypatch.setattr(changelog_guard.subprocess, "run", fake_run)
        with pytest.raises(RuntimeError, match="git rev-parse --is-shallow-repository failed"):
            changelog_guard.diff_changed_files("main")

    @pytest.mark.parametrize(
        "initial_status,retry_status", [(1, 1), (1, 128), (128, 1), (128, 128)]
    )
    def test_raises_when_shallow_retry_cannot_find_merge_base(
        self, monkeypatch: pytest.MonkeyPatch, initial_status: int, retry_status: int
    ) -> None:
        """Neither missing ancestry nor fatal retry errors permit an endpoint diff."""
        calls: list[tuple[str, ...]] = []

        def fake_run(*args, **kwargs):  # type: ignore[no-untyped-def]
            command = tuple(args[0])
            calls.append(command)
            if command == ("git", "merge-base", "origin/main", "HEAD"):
                status = initial_status if calls.count(command) == 1 else retry_status
                return subprocess.CompletedProcess(command, status, "", "fatal retry" if status == 128 else "")
            if command == ("git", "rev-parse", "--is-shallow-repository"):
                return subprocess.CompletedProcess(command, 0, "true\n", "")
            if command == ("git", "rev-parse", "--verify", "HEAD^{commit}"):
                return subprocess.CompletedProcess(command, 0, "abc123\n", "")
            if command == (
                "git", "fetch", "--no-tags", "--deepen=200", "origin",
                "+refs/heads/main:refs/remotes/origin/main",
            ):
                return subprocess.CompletedProcess(command, 0, "", "")
            if command == (
                "git", "fetch", "--no-tags", "--deepen=200", "origin", "abc123",
            ):
                return subprocess.CompletedProcess(command, 0, "", "")
            raise AssertionError(f"unexpected command: {command}")

        monkeypatch.setattr(changelog_guard.subprocess, "run", fake_run)
        with pytest.raises(RuntimeError, match="fatal retry" if retry_status == 128 else "no common ancestor"):
            changelog_guard.diff_changed_files("main")

    def test_shallow_divergence_does_not_count_base_only_changelog(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        """Use real Git trees to show why endpoint comparison is not PR evidence."""
        def git(*args: str) -> str:
            return subprocess.run(
                ["git", *args], cwd=tmp_path, check=True, capture_output=True, text=True
            ).stdout.strip()

        git("init", "-q")
        git("config", "user.email", "test@example.invalid")
        git("config", "user.name", "Test")
        (tmp_path / "CHANGELOG.txt").write_text("initial\n")
        git("add", ".")
        git("commit", "-qm", "initial")
        git("branch", "feature")
        (tmp_path / "CHANGELOG.txt").write_text("base only\n")
        git("commit", "-qam", "base changelog")
        git("update-ref", "refs/remotes/origin/main", "HEAD")
        git("checkout", "-q", "feature")
        (tmp_path / "scripts").mkdir()
        (tmp_path / "scripts" / "tool.py").write_text("pass\n")
        git("add", ".")
        git("commit", "-qm", "feature without changelog")
        (tmp_path / ".git" / "shallow").write_text(git("rev-parse", "HEAD") + "\n")
        assert set(git("diff", "--name-only", "origin/main..HEAD").splitlines()) == {
            "CHANGELOG.txt", "scripts/tool.py"
        }

        real_run = subprocess.run

        def run_without_deepening(*args, **kwargs):  # type: ignore[no-untyped-def]
            if args[0][:2] == ["git", "fetch"]:
                return subprocess.CompletedProcess(args[0], 0, "", "")
            return real_run(*args, **kwargs)

        monkeypatch.setattr(changelog_guard.subprocess, "run", run_without_deepening)
        with pytest.raises(RuntimeError, match="no common ancestor found"):
            changelog_guard.main(["--base-ref", "main", "--repo-root", str(tmp_path)])


class TestMain:
    """CLI tests for the changelog guard."""

    def test_main_requires_input_source(self) -> None:
        """CLI should require either explicit files or a base ref."""
        with pytest.raises(SystemExit, match="2"):
            changelog_guard.main([])

    def test_main_returns_failure_for_missing_changelog(
        self, capsys: pytest.CaptureFixture[str]
    ) -> None:
        """CLI should fail when explicit changed files omit CHANGELOG.txt."""
        exit_code = changelog_guard.main(
            ["--changed-file", "scripts/generate_manifest.py"]
        )

        captured = capsys.readouterr()
        assert exit_code == 1
        assert "does not update CHANGELOG.txt" in captured.out
        assert "scripts/generate_manifest.py" in captured.out

    def test_main_returns_success_when_changelog_present(
        self, capsys: pytest.CaptureFixture[str]
    ) -> None:
        """CLI should pass when substantive changes include the changelog."""
        exit_code = changelog_guard.main(
            [
                "--changed-file",
                "scripts/generate_manifest.py",
                "--changed-file",
                "CHANGELOG.txt",
            ]
        )

        captured = capsys.readouterr()
        assert exit_code == 0
        assert "CHANGELOG enforcement passed." in captured.out

    def test_main_uses_base_ref_diff(
        self, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
    ) -> None:
        """CLI should delegate to git diff when a base ref is provided."""

        def fake_diff(base_ref: str, head_ref: str, repo_root):  # type: ignore[no-untyped-def]
            assert base_ref == "main"
            assert head_ref == "HEAD"
            assert str(repo_root) == "."
            return ("CHANGELOG.txt", "scripts/changelog_guard.py")

        monkeypatch.setattr(changelog_guard, "diff_changed_files", fake_diff)

        exit_code = changelog_guard.main(["--base-ref", "main"])

        captured = capsys.readouterr()
        assert exit_code == 0
        assert "CHANGELOG enforcement passed." in captured.out
