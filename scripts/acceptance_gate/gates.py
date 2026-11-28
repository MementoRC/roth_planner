"""Record gates (spec 2026-11-27 Sec 4 Output, Resolved C/K/L).

Fails unless gates.framing_lint == pass and gates.intent_check == ok, or the record holds an
owner override. Also fails on any open dispute, and when config_sha is not on the integration
branch. Every failure is an error string; nothing here raises on bad input.
"""

from __future__ import annotations

import re
from pathlib import Path

from scripts.acceptance_gate import gitutil
from scripts.acceptance_gate.record import Record

_SHA = re.compile(r"[0-9a-f]{40}")


def _has_owner_override(gates: dict[str, object]) -> bool:
    override = gates.get("override")
    return isinstance(override, dict) and override.get("override_by") == "owner"


def evaluate(rec: Record, *, config_sha_known: bool) -> list[str]:
    gates = rec.gates
    errors = []
    passed = gates.get("framing_lint") == "pass" and gates.get("intent_check") == "ok"
    if not passed and not _has_owner_override(gates):
        errors.append(
            f"issue #{rec.issue}: framing_lint={gates.get('framing_lint')}, "
            f"intent_check={gates.get('intent_check')} and no owner override"
        )
    errors += [
        f"{row.row_id}: dispute is still open; the owner rules before the PR opens"
        for row in rec.rows
        if row.dispute_status == "disputed"
    ]
    if not config_sha_known:
        errors.append(
            f"issue #{rec.issue}: config_sha {rec.config_sha[:12]} is not on the integration branch"
        )
    return errors


def config_sha_known(repo: Path, sha: str, integration_ref: str) -> bool:
    """True only when *sha* is a 40-hex commit that is an ancestor of *integration_ref*.

    The SHA and the ref are untrusted; any malformed value or git failure answers False.
    """
    if not _SHA.fullmatch(sha):
        return False
    try:
        return gitutil.commit_exists(repo, sha) and gitutil.is_ancestor(repo, sha, integration_ref)
    except (RuntimeError, ValueError):
        return False
