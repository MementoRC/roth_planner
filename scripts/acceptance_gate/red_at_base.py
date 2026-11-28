"""Red at base (spec 2026-11-27 Sec 5, Resolved P): check out the base SHA in a temp worktree,
overlay the PR head's acceptance paths, run each new row; each must fail on its assertion.

Every PR-supplied string (refs, SHAs, row ids) is untrusted: refs are resolved to a 40-hex
SHA and confirmed present (commit_exists) BEFORE the ancestry test (is_ancestor), nothing
reaches a shell, paths follow ``--`` and are taken literally (no pathspec magic), and any git
or run failure becomes an error (fail closed), never a pass.
"""

from __future__ import annotations

import re
from pathlib import Path

from scripts.acceptance_gate import gitutil
from scripts.acceptance_gate.config import Config
from scripts.acceptance_gate.record import Row
from scripts.acceptance_gate.runner import RowRun, run_row, worktree

_SHA = re.compile(r"[0-9a-f]{40}")


def _resolve(repo: Path, ref: str, label: str) -> tuple[str, str]:
    """(sha, "") or ("", error). A 40-hex ref must name a commit present in the clone."""
    try:
        if _SHA.fullmatch(ref) and not gitutil.commit_exists(repo, ref):
            return "", f"{label} commit {ref} is not present in the clone"
        sha = gitutil.rev_parse(repo, ref)
        if not _SHA.fullmatch(sha) or not gitutil.commit_exists(repo, sha):
            return "", f"{label} commit {sha!r} is not present in the clone"
    except (RuntimeError, ValueError) as exc:
        return "", f"cannot resolve {label} {ref!r}: {exc}"
    return sha, ""


def _resolve_pair(repo: Path, base_ref: str) -> tuple[str, str, str]:
    """(base_sha, head_sha, error); the base must be an ancestor of head."""
    base_sha, error = _resolve(repo, base_ref, "base")
    if error:
        return "", "", error
    head_sha, error = _resolve(repo, "HEAD", "head")
    if error:
        return "", "", error
    try:
        if not gitutil.is_ancestor(repo, base_sha, head_sha):
            return "", "", f"base {base_sha[:12]} is not an ancestor of head {head_sha[:12]}"
    except (RuntimeError, ValueError) as exc:
        return "", "", f"cannot compare base and head: {exc}"
    return base_sha, head_sha, ""


def _run_one(work: Path, cfg: Config, row: Row, scratch: Path) -> RowRun:
    try:
        return run_row(work, cfg.adapter, row.row_id, scratch)
    except (ValueError, OSError) as exc:  # unsafe row id, id not matching the adapter pattern
        return RowRun(row.row_id, "error", f"the row could not be run: {exc}")


def check(
    repo: Path, cfg: Config, *, base_ref: str, rows: list[Row], scratch: Path
) -> tuple[list[str], list[RowRun]]:
    if not rows:
        return [], []
    base_sha, head_sha, error = _resolve_pair(repo, base_ref)
    if error:
        return [error], []
    try:
        overlay = [p for p in cfg.overlay_paths if gitutil.exists_at(repo, head_sha, p)]
        with worktree(repo, base_sha, scratch) as work:
            if overlay:
                gitutil.git(work, "--literal-pathspecs", "checkout", head_sha, "--", *overlay)
            runs = [_run_one(work, cfg, row, scratch) for row in rows]
    except (RuntimeError, ValueError, OSError) as exc:
        return [f"red-at-base could not run at base {base_sha[:12]}: {exc}"], []
    errors = [
        f"{r.row_id}: at base {base_sha[:12]} the row must fail on its assertion, "
        f"got {r.kind}: {r.detail}"
        for r in runs
        if r.kind != "assertion"
    ]
    return errors, runs
