"""Thin git helpers for the acceptance gate (subprocess, no shell)."""

from __future__ import annotations

import subprocess
from pathlib import Path


def _run(repo: Path, *args: str) -> subprocess.CompletedProcess[str]:
    return subprocess.run(
        ["git", "-C", str(repo), *args], capture_output=True, text=True, check=False
    )


def git(repo: Path, *args: str) -> str:
    proc = _run(repo, *args)
    if proc.returncode != 0:
        raise RuntimeError(f"git {' '.join(args)} failed: {proc.stderr.strip()}")
    return proc.stdout


def _lines(text: str) -> list[str]:
    return [line for line in text.splitlines() if line]


def rev_parse(repo: Path, ref: str) -> str:
    return git(repo, "rev-parse", "--verify", f"{ref}^{{commit}}").strip()


def changed_paths(repo: Path, base: str, head: str = "HEAD") -> list[str]:
    """Paths changed on *head* since its merge base with *base* (three-dot diff)."""
    return _lines(git(repo, "diff", "--name-only", f"{base}...{head}"))


def diff_paths(repo: Path, old: str, new: str) -> list[str]:
    return _lines(git(repo, "diff", "--name-only", old, new))


def commits_since(repo: Path, base: str, head: str = "HEAD") -> list[str]:
    """Commits on *head* that are not on *base*, oldest first."""
    return _lines(git(repo, "rev-list", "--reverse", f"{base}..{head}"))


def commits_touching(repo: Path, base: str, head: str, path: str) -> list[str]:
    return _lines(git(repo, "log", "--reverse", "--format=%H", f"{base}..{head}", "--", path))


def files_in_commit(repo: Path, sha: str) -> list[str]:
    return _lines(git(repo, "diff-tree", "--no-commit-id", "--name-only", "-r", "--root", sha))


def commit_message(repo: Path, sha: str) -> str:
    return git(repo, "log", "-1", "--format=%B", sha)


def show(repo: Path, ref: str, path: str) -> str | None:
    proc = _run(repo, "show", f"{ref}:{path}")
    return proc.stdout if proc.returncode == 0 else None


def exists_at(repo: Path, ref: str, path: str) -> bool:
    return _run(repo, "cat-file", "-e", f"{ref}:{path}").returncode == 0


def is_ancestor(repo: Path, ancestor: str, ref: str) -> bool:
    return _run(repo, "merge-base", "--is-ancestor", ancestor, ref).returncode == 0
