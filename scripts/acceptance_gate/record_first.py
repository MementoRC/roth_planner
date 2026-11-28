"""Record-first / immutable (spec 2026-11-27 Sec 5, Resolved N).

The derivation record is the first commit on accept/*, holding derivation files only. After
that it may change only in ruling commits that touch derivation files only and whose message
holds the owner's ruling comment URL.

Order comes from git ancestry only: the range is a linear chain, so its position is the
order. Author and committer dates are never read. A merge commit in the range is refused,
because a merge can hide a spec commit from a path-filtered history.
"""

from __future__ import annotations

from collections.abc import Callable
from pathlib import Path

from scripts.acceptance_gate import gitutil
from scripts.acceptance_gate.config import Config
from scripts.acceptance_gate.record import COMMENT_URL_RE


def evaluate(
    commits: list[str],
    record_paths: list[str],
    *,
    files_of: Callable[[str], list[str]],
    message_of: Callable[[str], str],
    parents_of: Callable[[str], list[str]],
    is_derivation: Callable[[str], bool],
) -> list[str]:
    if not record_paths:
        return []
    if not commits:
        return [f"no commits on the branch, so {record_paths} cannot be the first commit"]
    merges = [sha for sha in commits if len(parents_of(sha)) != 1]
    if merges:
        return [
            f"commit {sha[:12]} is a merge commit or a root; the branch must be linear"
            for sha in merges
        ]
    first = commits[0]
    errors = []
    extra = [f for f in files_of(first) if not is_derivation(f)]
    if extra:
        errors.append(
            f"first commit {first[:12]} must add derivation files only; it also touches {extra}"
        )
    for path in record_paths:
        history = [sha for sha in commits if path in files_of(sha)]
        if not history or history[0] != first:
            errors.append(f"{path} is not added by the first commit {first[:12]}")
        for sha in history[1:]:
            if not COMMENT_URL_RE.search(message_of(sha)):
                errors.append(f"{path} changed in {sha[:12]} without a ruling comment URL")
            others = [f for f in files_of(sha) if not is_derivation(f)]
            if others:
                errors.append(f"ruling commit {sha[:12]} also touches {others}")
    return errors


def _linear_commits(repo: Path, base: str) -> list[str]:
    gitutil.rev_parse(repo, base)
    spec = f"{base}..HEAD"
    return [
        s
        for s in gitutil.git(repo, "rev-list", "--topo-order", "--reverse", spec).splitlines()
        if s
    ]


def _parents(repo: Path, sha: str) -> list[str]:
    return gitutil.git(repo, "rev-list", "--parents", "-n", "1", sha).split()[1:]


def check(repo: Path, cfg: Config, *, base: str, record_paths: list[str]) -> list[str]:
    return evaluate(
        _linear_commits(repo, base),
        record_paths,
        files_of=lambda sha: gitutil.files_in_commit(repo, sha),
        message_of=lambda sha: gitutil.commit_message(repo, sha),
        parents_of=lambda sha: _parents(repo, sha),
        is_derivation=cfg.is_derivation,
    )
