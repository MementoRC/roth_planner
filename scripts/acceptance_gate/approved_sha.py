"""The acceptance-approved-sha commit status: set once, on the first code-owner approval."""

from __future__ import annotations

import re
from collections.abc import Callable, Iterable

from scripts.acceptance_gate import ghcli

STATUS_CONTEXT = "acceptance-approved-sha"
_FULL_SHA = re.compile(r"[0-9a-f]{40}")


def is_full_sha(value: object) -> bool:
    """True only for a full 40-character lowercase hex object name (no refs, no abbreviations)."""
    return isinstance(value, str) and _FULL_SHA.fullmatch(value) is not None


def _require_full_sha(sha: str) -> str:
    if not is_full_sha(sha):
        raise ValueError(f"expected a full 40-hex commit sha, got {sha!r}")
    return sha


def first_approved(commits: Iterable[str], has_status: Callable[[str], bool]) -> str | None:
    """The oldest commit (commits are oldest first) that carries the status, or None."""
    return next((sha for sha in commits if has_status(sha)), None)


def should_record(
    *,
    state: str,
    reviewer: str,
    owner: str,
    head_ref: str,
    accept_prefix: str,
    existing: str | None,
) -> tuple[bool, str]:
    if state.lower() != "approved":
        return False, "the review is not an approval"
    if reviewer != owner:
        return False, f"reviewer {reviewer} is not the code owner"
    if not head_ref.startswith(accept_prefix):
        return False, "not an acceptance PR"
    if existing:
        return False, f"the approved SHA is already recorded at {existing[:12]}; never overwritten"
    return True, "first code-owner approval"


def github_has_status(repo_slug: str) -> Callable[[str], bool]:
    def has_status(sha: str) -> bool:
        _require_full_sha(sha)
        # --paginate: a status hidden beyond page one must not make the rule record a second SHA.
        contexts = ghcli.gh(
            "api",
            "--paginate",
            f"repos/{repo_slug}/commits/{sha}/statuses?per_page=100",
            "--jq",
            ".[].context",
        ).splitlines()
        return STATUS_CONTEXT in contexts

    return has_status


def post_status(repo_slug: str, sha: str) -> None:
    _require_full_sha(sha)
    ghcli.gh(
        "api",
        "-X",
        "POST",
        f"repos/{repo_slug}/statuses/{sha}",
        "-f",
        "state=success",
        "-f",
        f"context={STATUS_CONTEXT}",
        "-f",
        f"description=First code-owner approval at {sha[:12]}",
    )
