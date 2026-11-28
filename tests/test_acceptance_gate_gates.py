"""Record gates: lint pass and intent ok, or a recorded owner override; no open disputes."""

from __future__ import annotations

from pathlib import Path
from typing import Any

import pytest

from scripts.acceptance_gate import gates, record
from tests import acceptance_gate_helpers as h

_GATES = {"framing_lint": "pass", "findings": [], "intent_check": "ok", "note": ""}
_OVERRIDE = {"override_by": "owner", "comment_url": h.COMMENT_URL}


def _load(tmp_path: Path, **overrides: Any) -> record.Record:
    return record.load_record(h.write_record(tmp_path, 9001, h.record_data(**overrides)), h.ROW_ID)


def test_passing_gates(tmp_path: Path) -> None:
    assert gates.evaluate(_load(tmp_path), config_sha_known=True) == []


def test_failing_lint_without_override(tmp_path: Path) -> None:
    rec = _load(tmp_path, gates={**_GATES, "framing_lint": "fail"})
    assert "no owner override" in gates.evaluate(rec, config_sha_known=True)[0]


def test_unattainable_intent_with_override_passes(tmp_path: Path) -> None:
    rec = _load(tmp_path, gates={**_GATES, "intent_check": "unattainable", "override": _OVERRIDE})
    assert gates.evaluate(rec, config_sha_known=True) == []


def test_an_open_dispute_blocks(tmp_path: Path) -> None:
    row = h.row_data(
        dispute={"status": "disputed", "ruling": None, "ruled_by": None, "issue_comment_url": None}
    )
    errors = gates.evaluate(_load(tmp_path, rows=[row]), config_sha_known=True)
    assert "dispute is still open" in errors[0]


def test_an_open_dispute_blocks_even_with_an_override(tmp_path: Path) -> None:
    row = h.row_data(
        dispute={"status": "disputed", "ruling": None, "ruled_by": None, "issue_comment_url": None}
    )
    rec = _load(
        tmp_path, rows=[row], gates={**_GATES, "framing_lint": "fail", "override": _OVERRIDE}
    )
    errors = gates.evaluate(rec, config_sha_known=True)
    assert len(errors) == 1
    assert "dispute is still open" in errors[0]


def test_an_unknown_config_sha_blocks(tmp_path: Path) -> None:
    errors = gates.evaluate(_load(tmp_path), config_sha_known=False)
    assert "not on the integration branch" in errors[0]


def test_every_failure_is_reported(tmp_path: Path) -> None:
    row = h.row_data(
        dispute={"status": "disputed", "ruling": None, "ruled_by": None, "issue_comment_url": None}
    )
    rec = _load(tmp_path, rows=[row], gates={**_GATES, "intent_check": "ill_posed"})
    assert len(gates.evaluate(rec, config_sha_known=False)) == 3


def test_an_override_not_from_the_owner_does_not_count(tmp_path: Path) -> None:
    rec = _load(tmp_path, gates={**_GATES, "framing_lint": "fail", "override": _OVERRIDE})
    forged = record.Record(
        rec.path,
        rec.issue,
        rec.config_sha,
        {**rec.gates, "override": {"override_by": "bot"}},
        rec.rows,
    )
    assert "no owner override" in gates.evaluate(forged, config_sha_known=True)[0]


def test_a_malformed_gates_mapping_fails_closed(tmp_path: Path) -> None:
    rec = _load(tmp_path)
    broken = record.Record(rec.path, rec.issue, rec.config_sha, {}, rec.rows)
    assert "no owner override" in gates.evaluate(broken, config_sha_known=True)[0]


@pytest.fixture
def repo(tmp_path: Path) -> tuple[Path, str, str]:
    root = h.init_repo(tmp_path / "repo")
    on_main = h.commit(root, {"a.txt": "a"}, "main")
    h.git_run(root, "checkout", "-q", "-b", "side")
    off_main = h.commit(root, {"b.txt": "b"}, "side")
    h.git_run(root, "checkout", "-q", "main")
    return root, on_main, off_main


def test_a_sha_on_the_integration_branch_is_known(repo: tuple[Path, str, str]) -> None:
    root, on_main, _ = repo
    assert gates.config_sha_known(root, on_main, "main") is True


def test_a_sha_off_the_integration_branch_is_unknown(repo: tuple[Path, str, str]) -> None:
    root, _, off_main = repo
    assert gates.config_sha_known(root, off_main, "main") is False


@pytest.mark.parametrize("sha", ["f" * 40, "--all", "abc123", "", "A" * 40, "main"])
def test_a_missing_or_malformed_sha_is_unknown(repo: tuple[Path, str, str], sha: str) -> None:
    assert gates.config_sha_known(repo[0], sha, "main") is False


@pytest.mark.parametrize("ref", ["no-such-ref", "--all", ""])
def test_a_bad_integration_ref_is_unknown(repo: tuple[Path, str, str], ref: str) -> None:
    root, on_main, _ = repo
    assert gates.config_sha_known(root, on_main, ref) is False


def test_a_non_repository_is_unknown(tmp_path: Path) -> None:
    assert gates.config_sha_known(tmp_path / "nowhere", "a" * 40, "main") is False
