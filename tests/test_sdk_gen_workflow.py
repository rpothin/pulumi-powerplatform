import re
import subprocess
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parents[1]
WORKFLOW = ROOT / ".github" / "workflows" / "sdk-gen.yaml"
SCRIPT = ROOT / "scripts" / "create-sdk-patch.sh"
LANGUAGES = ("nodejs", "go", "dotnet", "java", "python")


def git(repo, *args):
    return subprocess.run(
        ["git", *args], cwd=repo, check=True, capture_output=True, text=True
    ).stdout


@pytest.fixture
def repo(tmp_path):
    git(tmp_path, "init", "-q")
    git(tmp_path, "config", "user.name", "Test")
    git(tmp_path, "config", "user.email", "test@example.com")
    git(tmp_path, "config", "core.autocrlf", "false")
    for language in LANGUAGES:
        directory = tmp_path / "sdk" / language
        directory.mkdir(parents=True)
        (directory / "existing.txt").write_text("original\n", encoding="utf-8")
    git(tmp_path, "add", ".")
    git(tmp_path, "commit", "-qm", "initial")
    return tmp_path


def test_workflow_runs_for_pr_updates_without_push_permissions():
    workflow = WORKFLOW.read_text(encoding="utf-8")
    triggers = workflow.split("\npermissions:", 1)[0]
    assert "types: [opened, synchronize, reopened, ready_for_review]" in triggers
    assert not re.search(r"^  push:", triggers, re.MULTILINE)
    assert "contents: read" in workflow
    assert "contents: write" not in workflow
    assert "ref: refs/pull/${{ github.event.pull_request.number }}/head" in workflow
    assert not re.search(r"^\s*git push\b", workflow, re.MULTILINE)
    assert "uses: actions/upload-artifact@v4" in workflow
    assert 'if: steps.sdk_diff.outputs.sdk_changed == \'true\'' in workflow


def test_patch_reports_clean_sdks(repo):
    subprocess.run(["bash", str(SCRIPT), "sdk.patch", "output"], cwd=repo, check=True)
    assert (repo / "output").read_text(encoding="utf-8") == "sdk_changed=false\n"
    assert not (repo / "sdk.patch").exists()


def test_patch_contains_only_all_sdk_changes_and_applies_to_head(repo, tmp_path_factory):
    (repo / "sdk" / "go" / "existing.txt").write_text("changed\n", encoding="utf-8")
    (repo / "sdk" / "nodejs" / "new.txt").write_text("new\n", encoding="utf-8")
    (repo / "sdk" / "java" / "existing.txt").unlink()
    (repo / "outside.txt").write_text("not an SDK\n", encoding="utf-8")

    subprocess.run(["bash", str(SCRIPT), "sdk.patch", "output"], cwd=repo, check=True)
    assert (repo / "output").read_text(encoding="utf-8") == "sdk_changed=true\n"
    patch = (repo / "sdk.patch").read_bytes()
    assert b"outside.txt" not in patch

    other = tmp_path_factory.mktemp("pr-head")
    git(other, "init", "-q")
    git(other, "config", "core.autocrlf", "false")
    git(other, "fetch", "-q", str(repo), "HEAD")
    git(other, "checkout", "-q", "FETCH_HEAD")
    subprocess.run(["git", "apply", "--index", str(repo / "sdk.patch")], cwd=other, check=True)
    assert (other / "sdk" / "go" / "existing.txt").read_text(encoding="utf-8") == "changed\n"
    assert (other / "sdk" / "nodejs" / "new.txt").read_text(encoding="utf-8") == "new\n"
    assert not (other / "sdk" / "java" / "existing.txt").exists()
