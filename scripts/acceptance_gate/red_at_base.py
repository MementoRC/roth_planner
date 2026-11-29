"""Red at base (spec 2026-11-27 Sec 5, Resolved P): check out the code the PR is diffed
against in a temp worktree, overlay the PR head's acceptance paths, run each new row; each
must fail on its assertion.

*cfg* must be loaded with ``ref=<integration branch>`` (the trusted copy): the overlay list and
the acceptance-path rules come from it, never from the PR.

"The code the PR is diffed against" is the merge-base of the base ref and HEAD, not the base
tip, so a PR that is behind a moved base is judged against its own fork point.

Every PR-supplied string (refs, SHAs, paths, row ids) is untrusted: refs are resolved to a
40-hex SHA and confirmed present (commit_exists) before the merge-base is computed, nothing
reaches a shell, paths follow ``--`` and are taken literally (no pathspec magic), overlay
entries are expanded to the blobs under them at head (regular files only), and any git or
run failure becomes an error (fail closed), never a pass.
"""

from __future__ import annotations

import re
from pathlib import Path

from scripts.acceptance_gate import gitutil
from scripts.acceptance_gate.config import Config, normalize
from scripts.acceptance_gate.record import Row
from scripts.acceptance_gate.runner import RowRun, run_row, worktree

_SHA = re.compile(r"[0-9a-f]{40}")
_REGULAR_MODES = frozenset({"100644", "100755"})
_GLOB_CHARS = "*?["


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


def _merge_base_of(repo: Path, base_sha: str, head_sha: str) -> tuple[str, str]:
    missing = f"no merge base between base {base_sha[:12]} and head {head_sha[:12]}"
    try:
        found = gitutil.git(repo, "merge-base", base_sha, head_sha).strip()
    except RuntimeError:
        return "", missing
    return (found, "") if _SHA.fullmatch(found) else ("", missing)


def _resolve_pair(repo: Path, base_ref: str) -> tuple[str, str, str]:
    """(merge_base_sha, head_sha, error), both refs checked present before the merge-base."""
    base_sha, error = _resolve(repo, base_ref, "base")
    if error:
        return "", "", error
    head_sha, error = _resolve(repo, "HEAD", "head")
    if error:
        return "", "", error
    found, error = _merge_base_of(repo, base_sha, head_sha)
    return found, head_sha, error


def merge_base(repo: Path, base_ref: str) -> tuple[str, str]:
    """(merge-base of base_ref and HEAD, "") or ("", error): the commit red-at-base runs at."""
    found, _head, error = _resolve_pair(repo, base_ref)
    return found, error


def _prefixes(cfg: Config) -> list[str]:
    """The derivations dir, plus the directory of each spec/glue glob whose ONLY wildcard is
    in its final segment (``a/b/*.feature`` gives ``a/b``). A glob with ``**`` or a wildcard
    in a directory segment gives no prefix: its directory part is not a fixed location."""
    out = [cfg.derivations_dir]
    for pattern in (*cfg.spec_paths, *cfg.glue_paths):
        *dirs, final = pattern.split("/")
        if (
            dirs
            and "**" not in pattern
            and any(c in final for c in _GLOB_CHARS)
            and not any(c in part for part in dirs for c in _GLOB_CHARS)
        ):
            out.append("/".join(dirs))
    return out


def _is_acceptance_path(cfg: Config, path: str) -> bool:
    if cfg.is_spec(path) or cfg.is_glue(path) or cfg.is_derivation(path):
        return True
    return any(path == p or path.startswith(p + "/") for p in _prefixes(cfg))


def _blobs_under(repo: Path, head_sha: str, entry: str) -> list[tuple[str, str]]:
    """(mode, name) of every tree entry at head equal to *entry* or under ``entry/``."""
    out = gitutil.git(repo, "ls-tree", "-r", "-z", "--full-tree", head_sha, "--", entry)
    found: list[tuple[str, str]] = []
    for item in out.split("\0"):
        meta, _, name = item.partition("\t")
        if name and (name == entry or name.startswith(entry + "/")):
            found.append((meta.split()[0], name))
    return found


def _expand_overlay(repo: Path, cfg: Config, head_sha: str) -> tuple[list[str], str]:
    """(files to overlay, "") or ([], error). Directory entries become their blobs at head."""
    files: list[str] = []
    for raw in cfg.overlay_paths:
        entry = normalize(raw)
        if not _is_acceptance_path(cfg, entry):
            return [], f"overlay entry {raw!r} is not an acceptance path"
        found = _blobs_under(repo, head_sha, entry)
        if not found:
            return [], f"overlay entry {raw!r} is missing at head {head_sha[:12]}"
        for mode, name in found:
            if not _is_acceptance_path(cfg, name):
                return [], f"overlay file {name!r} is not an acceptance path"
            if mode not in _REGULAR_MODES:
                return [], f"overlay file {name!r} has mode {mode}; only regular files are copied"
            files.append(name)
    return files, ""


def _stale_overlay(repo: Path, cfg: Config, base_sha: str, keep: list[str]) -> list[str]:
    """Base-only files under an overlay entry: the PR deleted or renamed them, so the
    red-at-base tree must not keep them (a stale conftest or step file could still resolve)."""
    kept = set(keep)
    stale: set[str] = set()
    for raw in cfg.overlay_paths:
        for _mode, name in _blobs_under(repo, base_sha, normalize(raw)):
            if name not in kept and _is_acceptance_path(cfg, name):
                stale.add(name)
    return sorted(stale)


def _run_one(work: Path, cfg: Config, row: Row, scratch: Path) -> RowRun:
    try:
        return run_row(work, cfg.adapter, row.row_id, scratch)
    except Exception as exc:  # noqa: BLE001 - fail closed on any setup error
        # unsafe row id, id not matching the adapter pattern, a bad template in the adapter
        # (KeyError, IndexError, AttributeError, ValueError, ...); BaseException still propagates
        return RowRun(row.row_id, "error", f"the row could not be run: {exc!r}")


def check(
    repo: Path, cfg: Config, *, base_ref: str, rows: list[Row], scratch: Path
) -> tuple[list[str], list[RowRun]]:
    if not rows:
        return [], []
    base_sha, head_sha, error = _resolve_pair(repo, base_ref)
    if error:
        return [error], []
    try:
        overlay, error = _expand_overlay(repo, cfg, head_sha)
        if error:
            return [error], []
        stale = _stale_overlay(repo, cfg, base_sha, overlay)
        with worktree(repo, base_sha, scratch) as work:
            if stale:
                gitutil.git(work, "--literal-pathspecs", "rm", "-q", "-f", "--", *stale)
            gitutil.git(work, "--literal-pathspecs", "checkout", head_sha, "--", *overlay)
            runs = [_run_one(work, cfg, row, scratch) for row in rows]
    except (RuntimeError, ValueError, OSError) as exc:
        return [f"red-at-base could not run at merge-base {base_sha[:12]}: {exc}"], []
    errors = [
        f"{r.row_id}: at merge-base {base_sha[:12]} the row must fail on its assertion, "
        f"got {r.kind}: {r.detail}"
        for r in runs
        if r.kind != "assertion"
    ]
    return errors, runs
