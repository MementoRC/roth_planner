"""gh helper: subprocess is always mocked, never the real gh or network."""

from __future__ import annotations

import subprocess
from typing import Any

import pytest

from scripts.acceptance_gate import ghcli


def test_gh_nonzero_exit_raises(monkeypatch: pytest.MonkeyPatch) -> None:
    def fake(*_a: Any, **_k: Any) -> subprocess.CompletedProcess[str]:
        return subprocess.CompletedProcess([], 1, "", "boom")

    monkeypatch.setattr(ghcli.subprocess, "run", fake)
    with pytest.raises(RuntimeError, match="boom"):
        ghcli.gh("api", "x")


def test_gh_success_returns_stdout_with_timeout(monkeypatch: pytest.MonkeyPatch) -> None:
    seen: dict[str, Any] = {}

    def fake(*_a: Any, **kwargs: Any) -> subprocess.CompletedProcess[str]:
        seen.update(kwargs)
        return subprocess.CompletedProcess([], 0, "ok", "")

    monkeypatch.setattr(ghcli.subprocess, "run", fake)
    assert ghcli.gh("api", "x") == "ok"
    assert seen["timeout"] == 60
    assert seen["encoding"] == "utf-8"
    assert seen["errors"] == "replace"


@pytest.mark.parametrize("exc", [FileNotFoundError("gh"), subprocess.TimeoutExpired("gh", 60)])
def test_gh_subprocess_failures_become_runtime_errors(
    monkeypatch: pytest.MonkeyPatch, exc: Exception
) -> None:
    def boom(*_a: Any, **_k: Any) -> Any:
        raise exc

    monkeypatch.setattr(ghcli.subprocess, "run", boom)
    with pytest.raises(RuntimeError):
        ghcli.gh("api", "x")


def test_repo_slug(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("GITHUB_REPOSITORY", "example/repo")
    assert ghcli.repo_slug() == "example/repo"
    monkeypatch.delenv("GITHUB_REPOSITORY")
    with pytest.raises(RuntimeError, match="GITHUB_REPOSITORY"):
        ghcli.repo_slug()
