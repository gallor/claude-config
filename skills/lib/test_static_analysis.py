#!/usr/bin/env python3
"""Tests for static-analysis.py's `--worktree` mode (local-diff review).

Run: python3 -m pytest this file, or execute directly. Builds tiny synthetic git
repos and drives the script as a subprocess, as the review skill does. Only the
file-selection and the honest-coverage fields are asserted, so the tests do not
depend on ruff, bandit or griffe being installed.
"""

import json
import subprocess
import sys
import tempfile
from pathlib import Path

SCRIPT = Path(__file__).with_name("static-analysis.py")


def _git(repo, *args):
    subprocess.run(["git", *args], cwd=repo, check=True, capture_output=True, text=True)


def _analyze(uncommitted, *, worktree=True):
    """Return static-analysis.json for a repo whose only edits are uncommitted."""
    with tempfile.TemporaryDirectory() as repo, tempfile.TemporaryDirectory() as out:
        _git(repo, "init", "-q")
        _git(repo, "config", "user.email", "t@t")
        _git(repo, "config", "user.name", "t")
        Path(repo, "calc.py").write_text("def add(a, b):\n    return a + b\n")
        _git(repo, "add", "-A")
        _git(repo, "commit", "-q", "-m", "base")
        base_sha = subprocess.run(
            ["git", "rev-parse", "HEAD"], cwd=repo, capture_output=True, text=True
        ).stdout.strip()
        for path, content in uncommitted.items():
            Path(repo, path).write_text(content)
        argv = [sys.executable, str(SCRIPT), base_sha, repo, out]
        if worktree:
            argv.append("--worktree")
        subprocess.run(argv, check=True, capture_output=True, text=True)
        return json.loads(Path(out, "static-analysis.json").read_text())


def test_worktree_lists_an_uncommitted_edit():
    """The bug this flag fixes: an uncommitted edit was reported as 'no changed files'."""
    r = _analyze({"calc.py": "def add(a, b):\n    return a - b\n"})
    assert r["changed_py_files"] == ["calc.py"]


def test_worktree_lists_an_untracked_new_file():
    """A new module is untracked, so `git diff` alone never lists it."""
    r = _analyze({"new.py": "def f():\n    return 1\n"})
    assert r["changed_py_files"] == ["new.py"]


def test_worktree_marks_griffe_unavailable_not_clean():
    """Griffe reads git refs, so it cannot see uncommitted code: say so, not 'no breaks'."""
    r = _analyze({"calc.py": "def add(a, b):\n    return a - b\n"})
    assert r["griffe"] is not None
    assert r["griffe"]["skipped"] is True
    assert "uncommitted" in r["griffe"]["reason"]


def test_without_the_flag_an_uncommitted_edit_is_not_listed():
    """PR mode is unchanged: it diffs committed history only."""
    r = _analyze({"calc.py": "def add(a, b):\n    return a - b\n"}, worktree=False)
    assert r["changed_py_files"] == []


if __name__ == "__main__":
    sys.exit(subprocess.call([sys.executable, "-m", "pytest", "-q", __file__]))
