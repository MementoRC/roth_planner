"""Path guard (spec 2026-11-27 Sec 5, Resolved E/G/M).

Guarded paths (spec, glue, derivations, protected) may change only on accept/* PRs (or on the
integration-branch promotion PR) and must be byte-identical between the first-approved SHA and
the PR head. Required check name: "Acceptance files unchanged since approved SHA".

Fail closed: a git error raises (the CLI turns it into a failing check), a malformed or unknown
approved SHA is a violation, and the rules come from the integration branch, never from the PR.
"""

from __future__ import annotations

from pathlib import Path

from scripts.acceptance_gate import approved_sha as approved
from scripts.acceptance_gate import config, gitutil
from scripts.acceptance_gate.config import Config

# The promotion PR is integration branch -> release branch. The config has no key for it.
RELEASE_BRANCH = "main"


def _fold(path: str) -> str:
    """Case- and separator-insensitive form: a case-insensitive checkout must not dodge a rule."""
    return config.normalize(path.replace("\\", "/")).casefold()


def _is_guarded(cfg: Config, path: str) -> bool:
    if cfg.is_guarded(path):
        return True
    folded = _fold(path)
    patterns = (*cfg.protected_paths, *cfg.spec_paths, *cfg.glue_paths)
    return config.matches(folded, [p.casefold() for p in patterns]) or folded.startswith(
        cfg.derivations_dir.casefold() + "/"
    )


def evaluate(
    *,
    head_ref: str,
    cfg: Config,
    changed_vs_base: list[str],
    approved_sha: str | None,
    changed_since_approved: list[str],
    approved_is_ancestor: bool,
    head_is_same_repo: bool,
    base_ref: str,
) -> list[str]:
    errors = []
    guarded = sorted(p for p in changed_vs_base if _is_guarded(cfg, p))
    is_promotion = (
        head_ref == cfg.integration_branch and head_is_same_repo and base_ref == RELEASE_BRANCH
    )
    is_accept = head_ref.startswith(cfg.accept_prefix) and head_is_same_repo
    may_change = is_accept or is_promotion
    if guarded and not may_change:
        errors.append(
            f"acceptance paths may change only on {cfg.accept_prefix}* PRs; "
            f"{head_ref} changes: {', '.join(guarded)}"
        )
    if approved_sha is None:
        return errors
    if not approved.is_full_sha(approved_sha):
        errors.append(f"approved SHA {approved_sha[:12]!r} is not a full 40-hex commit sha")
        return errors
    if not approved_is_ancestor:
        errors.append(f"approved SHA {approved_sha[:12]} is not in this PR's history (force-push?)")
    since = sorted(p for p in changed_since_approved if _is_guarded(cfg, p))
    if since:
        errors.append(
            f"acceptance paths changed since the approved SHA {approved_sha[:12]}: {', '.join(since)}"
        )
    return errors


def check(
    repo: Path,
    cfg: Config,
    *,
    base: str,
    head_ref: str,
    head_is_same_repo: bool,
    base_ref: str,
    approved_sha: str | None,
) -> list[str]:
    """Run the guard on *repo* (HEAD is the PR head). Git failures raise; they never pass."""
    # Validate and confirm the commit exists before any ancestry test (the SHA is untrusted).
    known = (
        approved_sha is not None
        and approved.is_full_sha(approved_sha)
        and gitutil.commit_exists(repo, approved_sha)
    )
    ancestor = known and gitutil.is_ancestor(repo, approved_sha or "", "HEAD")
    return evaluate(
        head_ref=head_ref,
        head_is_same_repo=head_is_same_repo,
        base_ref=base_ref,
        cfg=cfg,
        changed_vs_base=gitutil.changed_paths(repo, base),
        approved_sha=approved_sha,
        changed_since_approved=(
            gitutil.diff_paths(repo, approved_sha or "", "HEAD") if ancestor else []
        ),
        approved_is_ancestor=ancestor,
    )


def check_trusted(
    repo: Path,
    *,
    integration_ref: str,
    base: str,
    head_ref: str,
    head_is_same_repo: bool,
    base_ref: str,
    approved_sha: str | None,
) -> list[str]:
    """Like check, but the rules come from .acceptance.yml at *integration_ref*, never the PR's."""
    cfg = config.load(repo, integration_ref)
    return check(
        repo,
        cfg,
        base=base,
        head_ref=head_ref,
        head_is_same_repo=head_is_same_repo,
        base_ref=base_ref,
        approved_sha=approved_sha,
    )
