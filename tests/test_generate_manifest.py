"""Tests for scripts.generate_manifest module."""

import csv
import os
import shutil
import subprocess
import sys
import pytest
from scripts.generate_manifest import (
    classify,
    text_available,
    load_existing,
    scan_files,
    should_ignore_file,
    REPO_ROOT,
    MANIFEST_PATH,
)


class TestClassify:
    """Tests for file classification function"""

    def test_governance_files(self):
        """Test classification of governance documentation"""
        assert classify(REPO_ROOT / "README.md") == "governance"
        assert classify(REPO_ROOT / "CITATION.txt") == "governance"
        assert classify(REPO_ROOT / "DATA_GOVERNANCE.txt") == "governance"
        assert classify(REPO_ROOT / "CHANGELOG.txt") == "governance"

    def test_script_files(self):
        """Test classification of scripts"""
        assert classify(REPO_ROOT / "scripts" / "build_derived.py") == "script"
        assert classify(REPO_ROOT / "scripts" / "generate_manifest.py") == "script"
        assert classify(REPO_ROOT / "requirements.txt") == "script"

    def test_dataset_raw(self):
        """Test classification of raw datasets"""
        assert classify(REPO_ROOT / "data" / "raw" / "sample.xlsx") == "dataset_raw"
        assert classify(REPO_ROOT / "data" / "raw" / "data.xls") == "dataset_raw"

    def test_dataset_derived(self):
        """Test classification of derived datasets"""
        assert classify(REPO_ROOT / "data" / "derived" / "output.csv") == "dataset_derived"
        assert classify(REPO_ROOT / "data" / "derived" / "processed.csv") == "dataset_derived"
        assert (
            classify(REPO_ROOT / "outputs" / "research_sources" / "live_records.json")
            == "dataset_derived"
        )

    def test_policy_documents(self):
        """Test classification of policy documents"""
        assert classify(REPO_ROOT / "docs" / "policy" / "eu_policy.pdf") == "policy"

    def test_literature_documents(self):
        """Test classification of literature documents"""
        assert classify(REPO_ROOT / "docs" / "literature" / "paper.pdf") == "literature"

    def test_manuscripts(self):
        """Test classification of manuscript files"""
        assert classify(REPO_ROOT / "manuscripts" / "draft.docx") == "manuscript"

    def test_fallback_by_extension_csv(self):
        """Test fallback classification for CSV files"""
        assert classify(REPO_ROOT / "somewhere" / "data.csv") == "dataset_derived"

    def test_fallback_by_extension_xlsx(self):
        """Test fallback classification for Excel files"""
        assert classify(REPO_ROOT / "somewhere" / "data.xlsx") == "dataset_raw"

    def test_fallback_by_extension_pdf(self):
        """Test fallback classification for PDF files"""
        assert classify(REPO_ROOT / "somewhere" / "document.pdf") == "policy_or_literature"

    def test_fallback_by_extension_txt(self):
        """Test fallback classification for text files"""
        assert classify(REPO_ROOT / "somewhere" / "notes.txt") == "text"
        assert classify(REPO_ROOT / "somewhere" / "readme.md") == "text"
        assert classify(REPO_ROOT / "somewhere" / "script.py") == "script"

    def test_fallback_other(self):
        """Test fallback classification for unknown types"""
        assert classify(REPO_ROOT / "somewhere" / "file.unknown") == "other"


class TestTextAvailable:
    """Tests for text availability check function"""

    def test_text_files_available(self):
        """Text files should be marked as available"""
        # Create temporary test files
        txt_file = REPO_ROOT / "tests" / "fixtures" / "test.txt"
        md_file = REPO_ROOT / "tests" / "fixtures" / "test.md"
        csv_file = REPO_ROOT / "tests" / "fixtures" / "test.csv"
        json_file = REPO_ROOT / "tests" / "fixtures" / "test.json"
        py_file = REPO_ROOT / "tests" / "fixtures" / "test.py"

        assert text_available(txt_file) == "yes"
        assert text_available(md_file) == "yes"
        assert text_available(csv_file) == "yes"
        assert text_available(json_file) == "yes"
        assert text_available(py_file) == "yes"

    def test_pdf_without_sidecar(self):
        """PDF without sidecar text should be marked as not available"""
        pdf_file = REPO_ROOT / "tests" / "fixtures" / "nosidecar.pdf"
        assert text_available(pdf_file) == "no"

    def test_pdf_with_sidecar(self):
        """PDF with sidecar text should be marked as available"""
        # Create a temporary PDF and its sidecar
        pdf_file = REPO_ROOT / "tests" / "fixtures" / "withsidecar.pdf"
        sidecar_file = REPO_ROOT / "tests" / "fixtures" / "withsidecar.pdf.txt"

        # Create the sidecar
        sidecar_file.write_text("sidecar content")

        try:
            assert text_available(pdf_file) == "yes"
        finally:
            # Clean up
            if sidecar_file.exists():
                sidecar_file.unlink()

    def test_pdf_with_alternate_sidecar(self):
        """PDF with alternate sidecar (.txt instead of .pdf.txt)"""
        pdf_file = REPO_ROOT / "tests" / "fixtures" / "alternate.pdf"
        sidecar_file = REPO_ROOT / "tests" / "fixtures" / "alternate.txt"

        # Create the sidecar
        sidecar_file.write_text("sidecar content")

        try:
            assert text_available(pdf_file) == "yes"
        finally:
            # Clean up
            if sidecar_file.exists():
                sidecar_file.unlink()

    def test_excel_available(self):
        """Excel files should be marked as available (openable)"""
        xlsx_file = REPO_ROOT / "tests" / "fixtures" / "test.xlsx"
        xls_file = REPO_ROOT / "tests" / "fixtures" / "test.xls"

        assert text_available(xlsx_file) == "yes"
        assert text_available(xls_file) == "yes"

    def test_word_available(self):
        """Word files should be marked as available (openable)"""
        docx_file = REPO_ROOT / "tests" / "fixtures" / "test.docx"
        doc_file = REPO_ROOT / "tests" / "fixtures" / "test.doc"

        assert text_available(docx_file) == "yes"
        assert text_available(doc_file) == "yes"

    def test_unknown_format_not_available(self):
        """Unknown file formats should be marked as not available"""
        unknown_file = REPO_ROOT / "tests" / "fixtures" / "test.bin"
        assert text_available(unknown_file) == "no"


class TestLoadExisting:
    """Tests for loading existing manifest data"""

    def test_load_nonexistent_manifest(self, tmp_path, monkeypatch):
        """Test loading when manifest doesn't exist"""
        # Point MANIFEST_PATH to a non-existent path in isolated temp directory
        fake_manifest = tmp_path / "nonexistent_manifest.csv"
        monkeypatch.setattr("scripts.generate_manifest.MANIFEST_PATH", fake_manifest)

        result = load_existing()
        assert result == {}

    def test_load_existing_manifest(self):
        """Test loading data from existing manifest"""
        # Create a temporary manifest
        temp_manifest = REPO_ROOT / "tests" / "fixtures" / "temp_manifest.csv"
        temp_manifest.parent.mkdir(parents=True, exist_ok=True)

        with open(temp_manifest, "w", encoding="utf-8", newline="") as f:
            writer = csv.DictWriter(f, fieldnames=[
                "file_name", "file_type", "publisher_or_owner", "year",
                "version_or_identifier", "licence_or_rights_note",
                "summary_1_sentence", "preferred_citation_key", "text_available"
            ])
            writer.writeheader()
            writer.writerow({
                "file_name": "test.csv",
                "file_type": "dataset",
                "publisher_or_owner": "Test Org",
                "year": "2024",
                "version_or_identifier": "v1",
                "licence_or_rights_note": "CC-BY-4.0",
                "summary_1_sentence": "Test file",
                "preferred_citation_key": "test_2024",
                "text_available": "yes"
            })

        try:
            # Monkey-patch MANIFEST_PATH for this test
            import scripts.generate_manifest as gm
            original_path = gm.MANIFEST_PATH
            gm.MANIFEST_PATH = temp_manifest

            result = load_existing()

            assert "test.csv" in result
            assert result["test.csv"]["file_type"] == "dataset"
            assert result["test.csv"]["year"] == "2024"

            # Restore
            gm.MANIFEST_PATH = original_path
        finally:
            if temp_manifest.exists():
                temp_manifest.unlink()


class TestScanFiles:
    """Tests for repository file scanning"""

    def test_scan_finds_files(self):
        """Test that scan_files finds repository files"""
        files = scan_files()

        # Should find at least some Python files
        py_files = [f for f in files if f.suffix == ".py"]
        assert len(py_files) > 0

        # Should find some CSV files
        csv_files = [f for f in files if f.suffix == ".csv"]
        assert len(csv_files) > 0

    def test_scan_excludes_ignored_dirs(self):
        """Test that ignored directories are excluded"""
        files = scan_files()

        # Should not include files from .git, __pycache__, etc.
        for f in files:
            rel_path = f.relative_to(REPO_ROOT)
            assert ".git" not in rel_path.parts
            assert "__pycache__" not in rel_path.parts
            assert ".pytest_cache" not in rel_path.parts

    def test_scan_excludes_manifest_itself(self):
        """Test that the manifest file itself is excluded"""
        files = scan_files()

        # Manifest should not be in the list
        manifest_in_list = any(
            f.resolve() == MANIFEST_PATH.resolve() for f in files
        )
        assert not manifest_in_list

    def test_scan_results_are_sorted(self):
        """Test that scan results are sorted"""
        files = scan_files()

        # Convert to relative paths for comparison
        rel_paths = [f.relative_to(REPO_ROOT).as_posix().lower() for f in files]

        # Check that it's sorted
        assert rel_paths == sorted(rel_paths)

    def test_scan_excludes_root_git_file_in_worktree(self, tmp_path, monkeypatch):
        """Root .git file (Git worktree pointer) should be ignored."""
        import scripts.generate_manifest as gm

        (tmp_path / ".git").write_text("gitdir: /tmp/worktrees/repo")
        (tmp_path / "keep.py").touch()

        monkeypatch.setattr(gm, "REPO_ROOT", tmp_path)
        monkeypatch.setattr(gm, "MANIFEST_PATH", tmp_path / "MANIFEST_SOURCES.csv")

        files = gm.scan_files()
        rel_paths = [f.relative_to(tmp_path).as_posix() for f in files]

        assert ".git" not in rel_paths
        assert "keep.py" in rel_paths

    def test_coverage_files_are_ignored(self):
        """Transient coverage artefacts should be ignored during scanning."""
        assert should_ignore_file(REPO_ROOT / ".coverage")
        assert should_ignore_file(REPO_ROOT / ".coverage.local")
        assert should_ignore_file(REPO_ROOT / "coverage.json")
        assert should_ignore_file(REPO_ROOT / ".allai" / "workspace.db")
        assert not should_ignore_file(REPO_ROOT / "coverage.xml")


class TestMainFunction:
    """Tests for main() and CLI execution paths"""

    @pytest.mark.parametrize("require_tracked", ["true", "false"])
    def test_host_worktree_conflict_preserves_manifest(self, tmp_path, require_tracked):
        repository = tmp_path / "repository"
        repository.mkdir()
        (repository / "scripts").mkdir()
        shutil.copyfile(REPO_ROOT / "scripts" / "generate_manifest.py",
                        repository / "scripts" / "generate_manifest.py")
        (repository / "tracked.txt").write_text("tracked\n", encoding="utf-8")
        subprocess.run(["git", "init", "-q", str(repository)], check=True)
        subprocess.run(["git", "-C", str(repository), "add", "."], check=True)
        subprocess.run(
            ["git", "-C", str(repository), "-c", "user.name=Test", "-c",
             "user.email=test@example.invalid", "commit", "-qm", "Initial"],
            check=True,
        )
        worktree = tmp_path / "worktree"
        subprocess.run(
            ["git", "-C", str(repository), "worktree", "add", "--detach", str(worktree)],
            check=True, capture_output=True,
        )
        manifest = worktree / "MANIFEST_SOURCES.csv"
        manifest.write_text("unchanged\n", encoding="utf-8")
        blob = subprocess.run(
            ["git", "-C", str(worktree), "hash-object", "-w", "--stdin"],
            input="conflict\n", text=True, capture_output=True, check=True,
        ).stdout.strip()
        subprocess.run(
            ["git", "-C", str(worktree), "update-index", "--force-remove", "tracked.txt"],
            check=True,
        )
        subprocess.run(
            ["git", "-C", str(worktree), "update-index", "--index-info"],
            input=f"100644 {blob} 1\ttracked.txt\n100644 {blob} 2\ttracked.txt\n"
                  f"100644 {blob} 3\ttracked.txt\n",
            text=True, check=True,
        )
        env = dict(os.environ, REQUIRE_TRACKED_MANIFEST=require_tracked)
        command = [sys.executable, str(worktree / "scripts" / "generate_manifest.py")]
        failed = subprocess.run(command, cwd=worktree, env=env, capture_output=True, text=True)
        assert failed.returncode != 0
        assert "Resolve and stage merge conflicts" in failed.stderr
        assert manifest.read_text(encoding="utf-8") == "unchanged\n"

        subprocess.run(["git", "-C", str(worktree), "add", "tracked.txt"], check=True)
        subprocess.run(command, cwd=worktree, env=env, capture_output=True, text=True, check=True)
        with manifest.open(encoding="utf-8", newline="") as stream:
            names = [row["file_name"] for row in csv.DictReader(stream)]
        assert names.count("tracked.txt") == 1

    def test_required_git_failure_preserves_existing_manifest(self, tmp_path, monkeypatch):
        import scripts.generate_manifest as gm

        manifest_path = tmp_path / "MANIFEST_SOURCES.csv"
        manifest_path.write_text("unchanged\n", encoding="utf-8")
        (tmp_path / "untracked.txt").touch()
        monkeypatch.setattr(gm, "REPO_ROOT", tmp_path)
        monkeypatch.setattr(gm, "MANIFEST_PATH", manifest_path)
        monkeypatch.setattr(gm, "_git_tracked_files", lambda: None)
        monkeypatch.setenv("REQUIRE_TRACKED_MANIFEST", "true")
        with pytest.raises(RuntimeError, match="Cannot list tracked files"):
            gm.main()
        assert manifest_path.read_text(encoding="utf-8") == "unchanged\n"

    def test_main_runs_in_an_isolated_workspace(self, tmp_path, monkeypatch, capsys):
        """Calling main must not rewrite the repository manifest."""
        import scripts.generate_manifest as gm

        (tmp_path / "example.py").write_text("print('example')\n", encoding="utf-8")
        manifest_path = tmp_path / "MANIFEST_SOURCES.csv"
        monkeypatch.setattr(gm, "REPO_ROOT", tmp_path)
        monkeypatch.setattr(gm, "MANIFEST_PATH", manifest_path)

        result = gm.main()

        assert result is None
        assert manifest_path.is_file()
        assert "Wrote" in capsys.readouterr().out


if __name__ == "__main__":
    pytest.main([__file__, "-v"])
