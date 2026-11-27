"""git helpers against a synthetic repo."""

from __future__ import annotations

import subprocess
from pathlib import Path
from typing import Any

import pytest

from scripts.acceptance_gate import gitutil
from tests import acceptance_gate_helpers as h


def test_history_queries(tmp_path: Path) -> None:
    repo = h.init_repo(tmp_path / "repo")
    base = h.commit(repo, {"a.txt": "1"}, "base")
    h.git_run(repo, "checkout", "-q", "-b", "feature")
    one = h.commit(repo, {"b.txt": "1"}, "one")
    two = h.commit(repo, {"a.txt": "2"}, "two")
    h.git_run(repo, "checkout", "-q", "main")
    main_tip = h.commit(repo, {"c.txt": "1"}, "main moves on")
    h.git_run(repo, "checkout", "-q", "feature")

    assert gitutil.rev_parse(repo, "main") == main_tip
    assert gitutil.changed_paths(repo, "main") == ["a.txt", "b.txt"]
    assert gitutil.diff_paths(repo, one, two) == ["a.txt"]
    assert gitutil.commits_since(repo, "main") == [one, two]
    assert gitutil.commits_touching(repo, "main", "HEAD", "a.txt") == [two]
    assert gitutil.files_in_commit(repo, one) == ["b.txt"]
    assert gitutil.files_in_commit(repo, base) == ["a.txt"]
    assert gitutil.commit_message(repo, two).strip() == "two"
    assert gitutil.show(repo, base, "a.txt") == "1"
    assert gitutil.show(repo, base, "missing.txt") is None
    assert gitutil.exists_at(repo, "HEAD", "b.txt")
    assert not gitutil.exists_at(repo, base, "b.txt")
    assert gitutil.is_ancestor(repo, base, "HEAD")
    assert not gitutil.is_ancestor(repo, two, base)


def test_rename_reports_old_and_new_paths(tmp_path: Path) -> None:
    repo = h.init_repo(tmp_path / "repo")
    h.commit(repo, {"guarded/spec.txt": "line\n" * 20}, "base")
    h.git_run(repo, "checkout", "-q", "-b", "feature")
    h.git_run(repo, "mv", "guarded/spec.txt", "elsewhere.txt")
    h.git_run(repo, "commit", "-q", "-m", "rename")
    renamed = h.git_run(repo, "rev-parse", "HEAD").strip()

    assert gitutil.changed_paths(repo, "main") == ["elsewhere.txt", "guarded/spec.txt"]
    assert gitutil.files_in_commit(repo, renamed) == ["elsewhere.txt", "guarded/spec.txt"]


def test_non_ascii_paths_come_back_unquoted(tmp_path: Path) -> None:
    repo = h.init_repo(tmp_path / "repo")
    h.commit(repo, {"a.txt": "1"}, "base")
    h.git_run(repo, "checkout", "-q", "-b", "feature")
    sha = h.commit(repo, {"café.txt": "1"}, "accent")

    assert gitutil.changed_paths(repo, "main") == ["café.txt"]
    assert gitutil.files_in_commit(repo, sha) == ["café.txt"]


def test_git_errors_raise_instead_of_answering(tmp_path: Path) -> None:
    repo = h.init_repo(tmp_path / "repo")
    h.commit(repo, {"a.txt": "1"}, "base")

    with pytest.raises(RuntimeError):
        gitutil.rev_parse(repo, "no-such-ref")
    with pytest.raises(RuntimeError):
        gitutil.git(repo, "no-such-subcommand")
    with pytest.raises(RuntimeError):
        gitutil.is_ancestor(repo, "no-such-ref", "HEAD")
    with pytest.raises(RuntimeError):
        gitutil.exists_at(repo, "no-such-ref", "a.txt")
    with pytest.raises(RuntimeError):
        gitutil.show(repo, "no-such-ref", "a.txt")


def test_commit_exists(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    repo = h.init_repo(tmp_path / "repo")
    sha = h.commit(repo, {"a.txt": "1"}, "base")
    blob = h.git_run(repo, "rev-parse", "HEAD:a.txt").strip()

    assert gitutil.commit_exists(repo, sha)
    assert not gitutil.commit_exists(repo, "f" * 40)
    assert not gitutil.commit_exists(repo, blob)
    assert not gitutil.commit_exists(repo, "-x")

    def boom(*_a: Any, **_k: Any) -> Any:
        raise FileNotFoundError("git")

    monkeypatch.setattr(gitutil.subprocess, "run", boom)
    with pytest.raises(RuntimeError):
        gitutil.commit_exists(repo, sha)


def test_only_blobs_count_as_existing_paths(tmp_path: Path) -> None:
    repo = h.init_repo(tmp_path / "repo")
    sha = h.commit(repo, {"a.txt": "1", "d/x.txt": "2"}, "base")

    assert gitutil.exists_at(repo, sha, "d/x.txt")
    assert gitutil.show(repo, sha, "d/x.txt") == "2"
    assert not gitutil.exists_at(repo, sha, "d")
    assert gitutil.show(repo, sha, "d") is None
    assert not gitutil.exists_at(repo, sha, "a.txt/")
    assert gitutil.show(repo, sha, "a.txt/") is None
    assert not gitutil.exists_at(repo, sha, "d/")
    assert gitutil.show(repo, sha, "d/") is None


def test_exists_at_and_show_agree_from_a_subdirectory(tmp_path: Path) -> None:
    repo = h.init_repo(tmp_path / "repo")
    sha = h.commit(repo, {"a.txt": "1", "d/x.txt": "2"}, "base")
    sub = repo / "d"

    assert gitutil.show(sub, sha, "d/x.txt") == "2"
    assert gitutil.exists_at(sub, sha, "d/x.txt")
    assert gitutil.show(sub, sha, "a.txt") == "1"
    assert gitutil.exists_at(sub, sha, "a.txt")
    assert not gitutil.exists_at(sub, sha, "x.txt")
    assert gitutil.show(sub, sha, "x.txt") is None


def test_commit_exists_rejects_a_non_repo(tmp_path: Path) -> None:
    plain = tmp_path / "plain"
    plain.mkdir()
    with pytest.raises(RuntimeError):
        gitutil.commit_exists(plain, "a" * 40)
    with pytest.raises(RuntimeError):
        gitutil.commit_exists(tmp_path / "missing", "a" * 40)


def test_refs_starting_with_dash_are_rejected(tmp_path: Path) -> None:
    repo = h.init_repo(tmp_path / "repo")
    h.commit(repo, {"a.txt": "1"}, "base")

    m = "looks like an option"
    with pytest.raises(ValueError, match=m):
        gitutil.rev_parse(repo, "--output=x")
    with pytest.raises(ValueError, match=m):
        gitutil.changed_paths(repo, "-x")
    with pytest.raises(ValueError, match=m):
        gitutil.diff_paths(repo, "HEAD", "--x")
    with pytest.raises(ValueError, match=m):
        gitutil.commits_since(repo, "HEAD", "-x")
    with pytest.raises(ValueError, match=m):
        gitutil.commits_touching(repo, "-x", "HEAD", "a.txt")
    with pytest.raises(ValueError, match=m):
        gitutil.files_in_commit(repo, "-x")
    with pytest.raises(ValueError, match=m):
        gitutil.commit_message(repo, "-x")
    with pytest.raises(ValueError, match=m):
        gitutil.show(repo, "-x", "a.txt")
    with pytest.raises(ValueError, match=m):
        gitutil.exists_at(repo, "-x", "a.txt")
    with pytest.raises(ValueError, match=m):
        gitutil.is_ancestor(repo, "-x", "HEAD")


@pytest.mark.parametrize("exc", [FileNotFoundError("git"), subprocess.TimeoutExpired("git", 60)])
def test_subprocess_failures_become_runtime_errors(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, exc: Exception
) -> None:
    def boom(*_a: Any, **_k: Any) -> Any:
        raise exc

    monkeypatch.setattr(gitutil.subprocess, "run", boom)
    with pytest.raises(RuntimeError):
        gitutil.git(tmp_path, "status")


def test_subprocess_gets_timeout_and_utf8(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    seen: dict[str, Any] = {}

    def fake(*_a: Any, **kwargs: Any) -> subprocess.CompletedProcess[str]:
        seen.update(kwargs)
        return subprocess.CompletedProcess([], 0, "", "")

    monkeypatch.setattr(gitutil.subprocess, "run", fake)
    gitutil.git(tmp_path, "status")
    assert seen["timeout"] == 60
    assert seen["encoding"] == "utf-8"
    assert seen["errors"] == "replace"
