"""Record gates: caller-verified override and ruling, live lint, open disputes, config blob."""

from __future__ import annotations

import dataclasses
from pathlib import Path
from typing import Any, NamedTuple

import pytest

from scripts.acceptance_gate import config, gates, record
from tests import acceptance_gate_helpers as h

_GATES = {"framing_lint": "pass", "findings": [], "intent_check": "ok", "note": ""}
_OVERRIDE = {"override_by": "owner", "comment_url": h.COMMENT_URL}
_DISPUTED = {"status": "disputed", "ruling": None, "ruled_by": None, "issue_comment_url": None}
_RULED = {
    "status": "ruled",
    "ruling": "owner ruling",
    "ruled_by": "owner",
    "issue_comment_url": h.COMMENT_URL,
}
_TRUSTED: dict[str, Any] = {
    "config_sha_known": True,
    "override_verified": True,
    "dispute_ruling_verified": True,
    "live_lint_errors": [],
}


def _load(tmp_path: Path, **overrides: Any) -> record.Record:
    return record.load_record(h.write_record(tmp_path, 9001, h.record_data(**overrides)), h.ROW_ID)


def _evaluate(rec: record.Record, **overrides: Any) -> list[str]:
    return gates.evaluate(rec, **{**_TRUSTED, **overrides})


def _has(errors: list[str], text: str) -> bool:
    return bool(errors) and text in errors[0]


def _with_gates(rec: record.Record, value: Any) -> record.Record:
    return dataclasses.replace(rec, gates=value)


def test_passing_gates(tmp_path: Path) -> None:
    assert _evaluate(_load(tmp_path)) == []


def test_failing_lint_without_override(tmp_path: Path) -> None:
    rec = _load(tmp_path, gates={**_GATES, "framing_lint": "fail"})
    assert _has(_evaluate(rec), "no owner override")


def test_unattainable_intent_with_a_verified_override_passes(tmp_path: Path) -> None:
    rec = _load(tmp_path, gates={**_GATES, "intent_check": "unattainable", "override": _OVERRIDE})
    assert _evaluate(rec) == []


def test_an_unverified_override_does_not_count(tmp_path: Path) -> None:
    rec = _load(tmp_path, gates={**_GATES, "framing_lint": "fail", "override": _OVERRIDE})
    assert _has(_evaluate(rec, override_verified=False), "no owner override")


def test_an_open_dispute_blocks(tmp_path: Path) -> None:
    errors = _evaluate(_load(tmp_path, rows=[h.row_data(dispute=_DISPUTED)]))
    assert _has(errors, "dispute is still open")


def test_an_open_dispute_blocks_even_with_an_override(tmp_path: Path) -> None:
    rec = _load(
        tmp_path,
        rows=[h.row_data(dispute=_DISPUTED)],
        gates={**_GATES, "framing_lint": "fail", "override": _OVERRIDE},
    )
    errors = _evaluate(rec)
    assert len(errors) == 1
    assert "dispute is still open" in errors[0]


def test_an_unknown_config_sha_blocks(tmp_path: Path) -> None:
    errors = _evaluate(_load(tmp_path), config_sha_known=False)
    assert _has(errors, "not on the integration branch")


def test_every_failure_is_reported(tmp_path: Path) -> None:
    rec = _load(
        tmp_path,
        rows=[h.row_data(dispute=_DISPUTED)],
        gates={**_GATES, "intent_check": "ill_posed"},
    )
    assert len(_evaluate(rec, config_sha_known=False)) == 3


def test_a_ruled_dispute_needs_a_verified_ruling(tmp_path: Path) -> None:
    rec = _load(tmp_path, rows=[h.row_data(dispute=_RULED)])
    assert _evaluate(rec) == []
    errors = _evaluate(rec, dispute_ruling_verified=False)
    assert _has(errors, "ruling not verified")


def test_the_defaults_fail_closed(tmp_path: Path) -> None:
    errors = gates.evaluate(_load(tmp_path), config_sha_known=True)
    assert errors == ["issue #9001: live lint not run"]


def test_the_default_override_flag_does_not_trust_the_record(tmp_path: Path) -> None:
    rec = _load(tmp_path, gates={**_GATES, "framing_lint": "fail", "override": _OVERRIDE})
    errors = gates.evaluate(rec, config_sha_known=True, live_lint_errors=[])
    assert _has(errors, "no owner override")


def test_the_default_ruling_flag_does_not_trust_the_record(tmp_path: Path) -> None:
    rec = _load(tmp_path, rows=[h.row_data(dispute=_RULED)])
    errors = gates.evaluate(rec, config_sha_known=True, live_lint_errors=[])
    assert _has(errors, "ruling not verified")


@pytest.mark.parametrize("bad", ["D1a: weak", b"D1a: weak", 5, {"D1a": "x"}, {"D1a: x"}])
def test_live_lint_errors_must_be_a_list_or_tuple(tmp_path: Path, bad: Any) -> None:
    errors = _evaluate(_load(tmp_path), live_lint_errors=bad)
    assert len(errors) == 1
    assert "live lint errors are not a list or tuple" in errors[0]


def test_a_tuple_of_live_lint_errors_is_accepted(tmp_path: Path) -> None:
    errors = _evaluate(_load(tmp_path), live_lint_errors=("D1a: x",))
    assert errors == ["issue #9001: live lint: D1a: x"]


@pytest.mark.parametrize("url", ["not a url", "https://example.com/x", h.COMMENT_URL + "\n"])
def test_an_override_url_that_is_not_a_comment_url_does_not_count(tmp_path: Path, url: str) -> None:
    rec = _load(tmp_path, gates={**_GATES, "framing_lint": "fail"})
    forged = _with_gates(rec, {**rec.gates, "override": {**_OVERRIDE, "comment_url": url}})
    assert _has(_evaluate(forged), "no owner override")


def test_live_lint_not_run_blocks(tmp_path: Path) -> None:
    errors = _evaluate(_load(tmp_path), live_lint_errors=None)
    assert errors == ["issue #9001: live lint not run"]


def test_live_lint_errors_block_even_when_the_record_says_pass(tmp_path: Path) -> None:
    errors = _evaluate(_load(tmp_path), live_lint_errors=["D1a: weak assertion"])
    assert _has(errors, "live lint")
    assert "D1a: weak assertion" in errors[0]


def test_live_lint_errors_are_not_waived_by_an_override(tmp_path: Path) -> None:
    rec = _load(tmp_path, gates={**_GATES, "intent_check": "unattainable", "override": _OVERRIDE})
    assert _has(_evaluate(rec, live_lint_errors=["D1a: x"]), "live lint")


@pytest.mark.parametrize("status", ["Disputed", "open", "", "NONE", "Ruled", None, 3])
def test_only_none_and_ruled_pass(tmp_path: Path, status: Any) -> None:
    rec = _load(tmp_path)
    row = dataclasses.replace(rec.rows[0], dispute_status=status)
    errors = _evaluate(dataclasses.replace(rec, rows=(row,)))
    assert errors
    assert "D1a" in errors[0]


@pytest.mark.parametrize(
    "override",
    [
        True,
        "owner",
        {"comment_url": h.COMMENT_URL},
        {"override_by": "owner"},
        {"override_by": "Owner", "comment_url": h.COMMENT_URL},
        {"override_by": "owner ", "comment_url": h.COMMENT_URL},
        {"override_by": "bot", "comment_url": h.COMMENT_URL},
        {"override_by": "owner", "comment_url": 5},
    ],
)
def test_a_malformed_override_does_not_count(tmp_path: Path, override: Any) -> None:
    rec = _load(tmp_path, gates={**_GATES, "framing_lint": "fail"})
    forged = _with_gates(rec, {**rec.gates, "override": override})
    assert _has(_evaluate(forged), "no owner override")


def test_a_malformed_gates_mapping_fails_closed(tmp_path: Path) -> None:
    broken = _with_gates(_load(tmp_path), {})
    assert _has(_evaluate(broken), "no owner override")


@pytest.mark.parametrize("value", [None, "pass", ["pass"], 7])
def test_a_non_mapping_gates_is_an_error(tmp_path: Path, value: Any) -> None:
    errors = _evaluate(_with_gates(_load(tmp_path), value))
    assert _has(errors, "gates is not a mapping")


@pytest.mark.parametrize("sha", [None, 7, b"abc"])
def test_a_non_string_config_sha_is_handled(tmp_path: Path, sha: Any) -> None:
    rec = dataclasses.replace(_load(tmp_path), config_sha=sha)
    assert _has(_evaluate(rec, config_sha_known=False), "not on the integration branch")


class _Repo(NamedTuple):
    root: Path
    older: str
    strict: str
    tip: str
    off: str


_MAIN = "refs/heads/main"


@pytest.fixture
def repo(tmp_path: Path) -> _Repo:
    root = h.init_repo(tmp_path / "repo")
    older = h.commit(root, {config.CONFIG_NAME: "lax\n", "a.txt": "a"}, "lax")
    strict = h.commit(root, {config.CONFIG_NAME: "strict\n"}, "strict")
    tip = h.commit(root, {"a.txt": "a2"}, "tip")
    h.git_run(root, "checkout", "-q", "-b", "side")
    off = h.commit(root, {"b.txt": "b"}, "side")
    h.git_run(root, "checkout", "-q", "main")
    return _Repo(root, older, strict, tip, off)


def test_a_sha_with_the_tip_config_is_known(repo: _Repo) -> None:
    assert gates.config_sha_known(repo.root, repo.tip, _MAIN) is True
    assert gates.config_sha_known(repo.root, repo.strict, _MAIN) is True


def test_an_older_ancestor_with_a_laxer_config_is_unknown(repo: _Repo) -> None:
    assert gates.config_sha_known(repo.root, repo.older, _MAIN) is False


def test_a_sha_off_the_integration_branch_is_unknown(repo: _Repo) -> None:
    assert gates.config_sha_known(repo.root, repo.off, _MAIN) is False


def test_an_abbreviated_sha_is_unknown(repo: _Repo) -> None:
    assert gates.config_sha_known(repo.root, repo.tip[:12], _MAIN) is False


def test_an_uppercase_sha_is_unknown(repo: _Repo) -> None:
    assert gates.config_sha_known(repo.root, repo.tip.upper(), _MAIN) is False


@pytest.mark.parametrize("sha", ["f" * 40, "--all", "abc123", "", "main"])
def test_a_missing_or_malformed_sha_is_unknown(repo: _Repo, sha: str) -> None:
    assert gates.config_sha_known(repo.root, sha, _MAIN) is False


@pytest.mark.parametrize("ref", ["main", "heads/main", "origin/main", "--all", "", "HEAD"])
def test_a_ref_that_is_not_a_full_ref_is_unknown(repo: _Repo, ref: str) -> None:
    assert gates.config_sha_known(repo.root, repo.tip, ref) is False


@pytest.mark.parametrize("sha", [None, 7, b"x"])
def test_a_non_string_sha_is_unknown(repo: _Repo, sha: Any) -> None:
    assert gates.config_sha_known(repo.root, sha, _MAIN) is False


@pytest.mark.parametrize("ref", [None, "refs/\x00"])
def test_a_non_string_or_nul_ref_is_unknown(repo: _Repo, ref: Any) -> None:
    assert gates.config_sha_known(repo.root, repo.tip, ref) is False


def test_a_missing_full_ref_is_unknown(repo: _Repo) -> None:
    assert gates.config_sha_known(repo.root, repo.tip, "refs/heads/nope") is False


def test_a_sha_without_a_config_blob_is_unknown(tmp_path: Path) -> None:
    root = h.init_repo(tmp_path / "bare")
    bare = h.commit(root, {"a.txt": "a"}, "no config")
    h.commit(root, {config.CONFIG_NAME: "x\n"}, "config")
    assert gates.config_sha_known(root, bare, _MAIN) is False


def test_an_integration_tip_without_a_config_blob_is_unknown(tmp_path: Path) -> None:
    root = h.init_repo(tmp_path / "noconf")
    sha = h.commit(root, {"a.txt": "a"}, "no config")
    assert gates.config_sha_known(root, sha, _MAIN) is False


def test_a_non_repository_is_unknown(tmp_path: Path) -> None:
    assert gates.config_sha_known(tmp_path / "nowhere", "a" * 40, _MAIN) is False
