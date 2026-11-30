"""Record-first / immutable (spec 2026-11-27 Sec 5, Resolved N).

The derivation record is the first commit on accept/*, holding derivation files only. After
that it may change only in ruling commits that touch derivation files only and whose message
holds the owner's ruling comment URL.

Order comes from git ancestry only: the first-parent chain of base..HEAD, oldest first.
Author and committer dates are never read. Each commit owns the files it changes against its
first parent, so a merge (an "Update branch" merge, or any second parent) owns everything its
second parent brings in. Only a root commit is refused.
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
    at_base: Callable[[str], bool],
    is_derivation: Callable[[str], bool],
) -> list[str]:
    if not record_paths:
        return []
    if not commits:
        return [f"no commits on the branch, so {record_paths} cannot be the first commit"]
    roots = [sha for sha in commits if not parents_of(sha)]
    if roots:
        return [
            f"commit {sha[:12]} is a root commit; the branch must descend from the base"
            for sha in roots
        ]
    first = commits[0]
    errors: list[str] = []
    errors.extend(
        f"{path} already exists at the base; the record must be new on this branch"
        for path in record_paths
        if at_base(path)
    )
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
        for s in gitutil.git(
            repo, "rev-list", "--first-parent", "--topo-order", "--reverse", spec
        ).splitlines()
        if s
    ]


def _own_files(repo: Path, sha: str) -> list[str]:
    """Files a commit changes against its FIRST parent; a merge owns all its second parent brings."""
    return gitutil.diff_paths(repo, f"{gitutil.rev_parse(repo, sha)}^1", sha)


def _parents(repo: Path, sha: str) -> list[str]:
    return gitutil.git(repo, "rev-list", "--parents", "-n", "1", sha).split()[1:]


def check(repo: Path, cfg: Config, *, base: str, record_paths: list[str]) -> list[str]:
    return evaluate(
        _linear_commits(repo, base),
        record_paths,
        files_of=lambda sha: _own_files(repo, sha),
        message_of=lambda sha: gitutil.commit_message(repo, sha),
        parents_of=lambda sha: _parents(repo, sha),
        at_base=lambda path: gitutil.exists_at(repo, base, path),
        is_derivation=cfg.is_derivation,
    )
