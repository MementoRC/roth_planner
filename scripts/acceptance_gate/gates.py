"""Record gates (spec 2026-11-27 Sec 4 Output, Resolved C/K/L).

A record is PR-editable, so nothing it says about itself is trusted. Its self-declared
override, dispute ruling and lint result count only when the CALLER confirms them. Task 16's
``cmd_gates`` must compute these inputs from GitHub in the trusted job:

- ``override_verified``: the override comment exists, its author is the owner login, and it
  sits on the right issue or PR.
- ``dispute_ruling_verified``: the same check for every ``ruled`` dispute's comment URL.
- ``live_lint_errors``: the framing lint re-run now on the PR's rows (``None`` = not run).

Task 16 must bind each verification flag to its own input: the config_sha, the override
comment_url, and each ruling URL are verified separately, and one verification is never reused
for another.

``gates.intent_check`` is a self-declared agent judgment. It is NOT independently verified and
relies on owner review; only the framing lint is re-run live.

Every default fails closed. Every failure is an error string; nothing raises on bad input.
"""

from __future__ import annotations

import re
from collections.abc import Sequence
from pathlib import Path
from typing import Any

from scripts.acceptance_gate import config, gitutil
from scripts.acceptance_gate.record import COMMENT_URL_RE, Record

_SHA = re.compile(r"[0-9a-f]{40}")
_FULL_REF = "refs/"


def _has_owner_override(gates: dict[str, Any]) -> bool:
    override = gates.get("override")
    return (
        isinstance(override, dict)
        and isinstance(override.get("override_by"), str)
        and override["override_by"] == "owner"
        and isinstance(override.get("comment_url"), str)
        and COMMENT_URL_RE.fullmatch(override["comment_url"]) is not None
    )


def _dispute_errors(rec: Record, *, ruling_verified: bool) -> list[str]:
    errors = []
    for row in rec.rows:
        status = row.dispute_status
        if status == "none":
            continue
        if status == "ruled":
            if not ruling_verified:
                errors.append(f"{row.row_id}: ruling not verified against the owner's comment")
        elif status == "disputed":
            errors.append(
                f"{row.row_id}: dispute is still open; the owner rules before the PR opens"
            )
        else:
            errors.append(f"{row.row_id}: unrecognised dispute status {status!r}; blocked")
    return errors


def _record_gate_errors(
    rec: Record, gates: dict[str, Any], *, override_verified: bool
) -> list[str]:
    passed = gates.get("framing_lint") == "pass" and gates.get("intent_check") == "ok"
    if passed or (override_verified and _has_owner_override(gates)):
        return []
    return [
        f"issue #{rec.issue}: framing_lint={gates.get('framing_lint')}, "
        f"intent_check={gates.get('intent_check')} and no owner override"
    ]


def _lint_errors(rec: Record, live_lint_errors: Sequence[str] | None) -> list[str]:
    if live_lint_errors is None:
        return [f"issue #{rec.issue}: live lint not run"]
    if not isinstance(live_lint_errors, (list, tuple)):
        return [f"issue #{rec.issue}: live lint errors are not a list or tuple"]
    return [f"issue #{rec.issue}: live lint: {error}" for error in live_lint_errors]


def evaluate(
    rec: Record,
    *,
    config_sha_known: bool,
    override_verified: bool = False,
    dispute_ruling_verified: bool = False,
    live_lint_errors: Sequence[str] | None = None,
) -> list[str]:
    errors = _lint_errors(rec, live_lint_errors)
    gates = rec.gates
    if isinstance(gates, dict):
        errors += _record_gate_errors(rec, gates, override_verified=override_verified)
    else:
        errors.append(f"issue #{rec.issue}: gates is not a mapping")
    errors += _dispute_errors(rec, ruling_verified=dispute_ruling_verified)
    if not config_sha_known:
        errors.append(
            f"issue #{rec.issue}: config_sha {str(rec.config_sha)[:12]} "
            "is not on the integration branch"
        )
    return errors


def _blob(repo: Path, commit: str) -> str:
    return gitutil.git(repo, "rev-parse", "--verify", f"{commit}:{config.CONFIG_NAME}").strip()


def config_sha_known(repo: Path, sha: str, integration_ref: str) -> bool:
    """True only when *sha* is a 40-hex commit on *integration_ref* with the tip's config.

    *integration_ref* must be an explicit full ref (``refs/...``). The config blob at *sha*
    must equal the blob at the ref's tip, so an older, laxer config cannot be replayed. The
    SHA and the ref are untrusted; any malformed value or git failure answers False.
    """
    if not (isinstance(sha, str) and _SHA.fullmatch(sha)):
        return False
    if not (isinstance(integration_ref, str) and integration_ref.startswith(_FULL_REF)):
        return False
    try:
        if not gitutil.commit_exists(repo, sha):
            return False
        tip = gitutil.rev_parse(repo, integration_ref)
        return gitutil.is_ancestor(repo, sha, tip) and _blob(repo, sha) == _blob(repo, tip)
    except (RuntimeError, ValueError):
        return False
