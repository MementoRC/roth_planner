"""Thin git helpers for the acceptance gate (subprocess, no shell)."""

from __future__ import annotations

import subprocess
from pathlib import Path

_TIMEOUT_SECONDS = 60


def _run(repo: Path, *args: str) -> subprocess.CompletedProcess[str]:
    try:
        return subprocess.run(
            ["git", "-C", str(repo), *args],
            capture_output=True,
            text=True,
            encoding="utf-8",
            errors="replace",
            timeout=_TIMEOUT_SECONDS,
            check=False,
        )
    except (OSError, subprocess.TimeoutExpired) as exc:
        raise RuntimeError(f"git {' '.join(args)} could not run: {exc}") from exc


def _ref(ref: str) -> str:
    if ref.startswith("-"):
        raise ValueError(f"refuse a ref that looks like an option: {ref!r}")
    return ref


def git(repo: Path, *args: str) -> str:
    proc = _run(repo, *args)
    if proc.returncode != 0:
        raise RuntimeError(f"git {' '.join(args)} failed: {proc.stderr.strip()}")
    return proc.stdout


def _lines(text: str) -> list[str]:
    return [line for line in text.splitlines() if line]


def _nul(text: str) -> list[str]:
    return [item for item in text.split("\0") if item]


def rev_parse(repo: Path, ref: str) -> str:
    return git(repo, "rev-parse", "--verify", f"{_ref(ref)}^{{commit}}").strip()


def changed_paths(repo: Path, base: str, head: str = "HEAD") -> list[str]:
    """Paths changed on *head* since its merge base with *base* (three-dot diff).

    Renames are not detected, so both the old and the new path are reported.
    """
    spec = f"{_ref(base)}...{_ref(head)}"
    return _nul(git(repo, "diff", "--name-only", "--no-renames", "-z", spec))


def diff_paths(repo: Path, old: str, new: str) -> list[str]:
    return _nul(git(repo, "diff", "--name-only", "--no-renames", "-z", _ref(old), _ref(new)))


def commits_since(repo: Path, base: str, head: str = "HEAD") -> list[str]:
    """Commits on *head* that are not on *base*, oldest first."""
    return _lines(git(repo, "rev-list", "--reverse", f"{_ref(base)}..{_ref(head)}"))


def commits_touching(repo: Path, base: str, head: str, path: str) -> list[str]:
    spec = f"{_ref(base)}..{_ref(head)}"
    return _lines(git(repo, "log", "--reverse", "--format=%H", spec, "--", path))


def files_in_commit(repo: Path, sha: str) -> list[str]:
    out = git(
        repo,
        "diff-tree",
        "--no-commit-id",
        "--name-only",
        "--no-renames",
        "-z",
        "-r",
        "--root",
        _ref(sha),
    )
    return _nul(out)


def commit_message(repo: Path, sha: str) -> str:
    return git(repo, "log", "-1", "--format=%B", _ref(sha))


def exists_at(repo: Path, ref: str, path: str) -> bool:
    rev_parse(repo, ref)
    if path.endswith("/"):
        return False
    for entry in _nul(git(repo, "ls-tree", "-z", "--full-tree", _ref(ref), "--", path)):
        meta, _, name = entry.partition("\t")
        fields = meta.split()
        # A symlink counts as a blob: it exists, and show returns the link target.
        if name == path and len(fields) >= 2 and fields[1] == "blob":
            return True
    return False


def blob_mode(repo: Path, ref: str, path: str) -> str | None:
    """The git mode of the exact-path entry at *ref* (``120000`` is a symlink), or None."""
    rev_parse(repo, ref)
    for entry in _nul(git(repo, "ls-tree", "-z", "--full-tree", _ref(ref), "--", path)):
        meta, _, name = entry.partition("\t")
        if name == path:
            return meta.split()[0]
    return None


def commit_exists(repo: Path, sha: str) -> bool:
    """True when *sha* names a commit present in the clone; False otherwise."""
    if sha.startswith("-"):
        return False
    git(repo, "rev-parse", "--git-dir")
    return _run(repo, "cat-file", "-e", f"{sha}^{{commit}}").returncode == 0


def show(repo: Path, ref: str, path: str) -> str | None:
    if not exists_at(repo, ref, path):
        return None
    return git(repo, "show", f"{_ref(ref)}:{path}")


def is_ancestor(repo: Path, ancestor: str, ref: str) -> bool:
    proc = _run(repo, "merge-base", "--is-ancestor", _ref(ancestor), _ref(ref))
    if proc.returncode in (0, 1):
        return proc.returncode == 0
    raise RuntimeError(f"git merge-base --is-ancestor failed: {proc.stderr.strip()}")
