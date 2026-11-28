"""Path guard: guarded paths change only on accept/* and never after the approved SHA."""

from __future__ import annotations

import json
import os
from pathlib import Path

import pytest
import yaml

from scripts.acceptance_gate import approved_sha, config, ghcli, gitutil, path_guard
from tests import acceptance_gate_helpers as h

CFG = h.demo_config()
SHA = "b" * 40
SAME: dict[str, object] = {"head_is_same_repo": True, "base_ref": "main"}


def _evaluate(
    head_ref: str,
    changed: list[str],
    sha: str | None = None,
    since: list[str] | None = None,
    ancestor: bool = True,
    cfg: object = CFG,
    same_repo: bool = True,
    base_ref: str = "main",
) -> list[str]:
    return path_guard.evaluate(
        head_ref=head_ref,
        head_is_same_repo=same_repo,
        base_ref=base_ref,
        cfg=cfg,
        changed_vs_base=changed,
        approved_sha=sha,
        changed_since_approved=since or [],
        approved_is_ancestor=ancestor,
    )


def _fix_branch(tmp_path: Path) -> Path:
    """A repo whose main holds the demo project plus a record; HEAD is on fix/9001."""
    repo = h.init_repo(tmp_path / "repo")
    h.commit(
        repo,
        {**h.demo_files(), "derivations/9001.yaml": h.record_yaml(h.record_data())},
        "base",
    )
    h.git_run(repo, "checkout", "-q", "-b", "fix/9001")
    return repo


def _guard(repo: Path, approved: str | None = None, head_ref: str = "fix/9001") -> list[str]:
    return path_guard.check(
        repo, CFG, base="main", head_ref=head_ref, approved_sha=approved, **SAME
    )


def _commit_staged(repo: Path, message: str) -> None:
    h.git_run(repo, "add", "-A")
    h.git_run(repo, "commit", "-q", "-m", message)


def test_a_non_accept_branch_may_not_change_spec() -> None:
    errors = _evaluate("fix/1-x", ["demo.feature", "engine_demo.py"])
    assert len(errors) == 1
    assert "demo.feature" in errors[0]


def test_accept_branch_and_promotion_may_change_spec() -> None:
    assert _evaluate("accept/9001-demo", ["demo.feature", "derivations/9001.yaml"]) == []
    assert _evaluate("main", ["demo.feature"]) == []


def test_changes_after_the_approved_sha_are_rejected() -> None:
    errors = _evaluate(
        "accept/9001-demo", ["demo.feature"], SHA, ["test_demo.py", "engine_demo.py"]
    )
    assert len(errors) == 1
    assert "test_demo.py" in errors[0]
    assert "engine_demo.py" not in errors[0]


def test_an_approved_sha_outside_history_is_rejected() -> None:
    errors = _evaluate("accept/9001-demo", [], SHA, ancestor=False)
    assert "not in this PR's history" in errors[0]


def test_check_against_a_real_history(tmp_path: Path) -> None:
    repo = h.init_repo(tmp_path / "repo")
    h.commit(repo, h.demo_files(), "base")
    h.git_run(repo, "checkout", "-q", "-b", "accept/9001-demo")
    h.commit(repo, {"derivations/9001.yaml": h.record_yaml(h.record_data())}, "record")
    approved = h.commit(repo, {"demo.feature": h.DEMO_FEATURE + "\n"}, "rows")
    h.commit(repo, {"engine_demo.py": h.ENGINE_RIGHT + "\n"}, "fix")
    assert _guard(repo, approved, head_ref="accept/9001-demo") == []
    h.commit(repo, {"test_demo.py": h.WEAK_STEPS}, "weaken glue")
    errors = _guard(repo, approved, head_ref="accept/9001-demo")
    assert "test_demo.py" in errors[0]


def test_first_approved_is_the_oldest_commit_with_the_status() -> None:
    marked = {"c2", "c3"}
    assert approved_sha.first_approved(["c1", "c2", "c3"], marked.__contains__) == "c2"
    assert approved_sha.first_approved(["c1"], marked.__contains__) is None


@pytest.mark.parametrize(
    ("state", "reviewer", "head_ref", "existing", "record"),
    [
        ("approved", "gate-owner", "accept/9001-demo", None, True),
        ("approved", "gate-owner", "accept/9001-demo", "c1", False),
        ("approved", "someone-else", "accept/9001-demo", None, False),
        ("commented", "gate-owner", "accept/9001-demo", None, False),
        ("approved", "gate-owner", "fix/9001", None, False),
    ],
)
def test_only_the_first_owner_approval_is_recorded(
    state: str, reviewer: str, head_ref: str, existing: str | None, record: bool
) -> None:
    decision, _ = approved_sha.should_record(
        state=state,
        reviewer=reviewer,
        owner="gate-owner",
        head_ref=head_ref,
        accept_prefix="accept/",
        existing=existing,
    )
    assert decision is record


# --- additions: the core security properties -------------------------------------------------


def test_deleting_a_guarded_path_is_caught(tmp_path: Path) -> None:
    repo = _fix_branch(tmp_path)
    (repo / "demo.feature").unlink()
    (repo / "derivations" / "9001.yaml").unlink()
    _commit_staged(repo, "delete")
    errors = _guard(repo)
    assert "demo.feature" in errors[0]
    assert "derivations/9001.yaml" in errors[0]


def test_a_mode_change_of_a_guarded_path_is_caught(tmp_path: Path) -> None:
    repo = _fix_branch(tmp_path)
    h.git_run(repo, "update-index", "--chmod=+x", "test_demo.py")
    h.git_run(repo, "commit", "-q", "-m", "chmod")
    assert "test_demo.py" in _guard(repo)[0]


def test_renaming_a_guarded_path_reports_the_old_name(tmp_path: Path) -> None:
    repo = _fix_branch(tmp_path)
    h.git_run(repo, "mv", "demo.feature", "renamed.txt")
    h.git_run(repo, "commit", "-q", "-m", "rename")
    assert "demo.feature" in _guard(repo)[0]


def test_replacing_a_guarded_file_with_a_symlink_is_caught(tmp_path: Path) -> None:
    repo = _fix_branch(tmp_path)
    (repo / "test_demo.py").unlink()
    os.symlink("engine_demo.py", repo / "test_demo.py")
    _commit_staged(repo, "symlink")
    assert "test_demo.py" in _guard(repo)[0]


def test_replacing_a_guarded_directory_with_a_symlink_is_caught(tmp_path: Path) -> None:
    repo = _fix_branch(tmp_path)
    for child in (repo / "derivations").iterdir():
        child.unlink()
    (repo / "derivations").rmdir()
    os.symlink(".", repo / "derivations")
    _commit_staged(repo, "dir symlink")
    assert "derivations/9001.yaml" in _guard(repo)[0]


@pytest.mark.parametrize(
    "path",
    [
        "DEMO.feature",
        "Demo.Feature",
        "TEST_DEMO.PY",
        "Derivations/9001.yaml",
        "DERIVATIONS/new.yaml",
        "./demo.feature",
        "sub/../demo.feature",
        "derivations//9001.yaml",
        "derivations\\9001.yaml",
        "Sub/../Demo.feature",
    ],
)
def test_spelling_variants_cannot_dodge_a_guarded_pattern(path: str) -> None:
    errors = _evaluate("fix/1-x", [path])
    assert len(errors) == 1
    assert path in errors[0]


def test_spelling_variants_are_caught_after_the_approved_sha_too() -> None:
    errors = _evaluate("accept/9001-demo", [], SHA, ["TEST_DEMO.PY", "./derivations/x.yaml"])
    assert "TEST_DEMO.PY" in errors[0]
    assert "x.yaml" in errors[0]


def test_unguarded_paths_stay_unguarded() -> None:
    assert _evaluate("fix/1-x", ["engine_demo.py", "src/demo.featured", "xderivations/a"]) == []


def test_the_guard_uses_the_integration_branch_config_not_the_prs(tmp_path: Path) -> None:
    repo = _fix_branch(tmp_path)
    weakened = h.config_data(
        spec={"format": "gherkin", "paths": ["nothing.feature"]},
        glue={"paths": ["nothing.py"]},
        protected={"paths": ["nothing"]},
    )
    h.commit(
        repo,
        {
            ".acceptance.yml": yaml.safe_dump(weakened, sort_keys=False),
            "demo.feature": h.DEMO_FEATURE + "\n",
        },
        "weaken the config and edit the spec",
    )
    # The PR's own config no longer guards demo.feature, so trusting it would pass.
    assert _guard(repo) != []
    own = path_guard.check(
        repo,
        config.load(repo, bootstrap=True),
        base="main",
        head_ref="fix/9001",
        approved_sha=None,
        **SAME,
    )
    assert "demo.feature" not in " ".join(own)
    errors = path_guard.check_trusted(
        repo, integration_ref="main", base="main", head_ref="fix/9001", approved_sha=None, **SAME
    )
    assert "demo.feature" in errors[0]


def test_the_trusted_config_decides_the_exempt_branch(tmp_path: Path) -> None:
    repo = _fix_branch(tmp_path)
    h.commit(repo, {"demo.feature": h.DEMO_FEATURE + "\n"}, "edit spec")
    assert (
        path_guard.check_trusted(
            repo, integration_ref="main", base="main", head_ref="main", approved_sha=None, **SAME
        )
        == []
    )
    assert path_guard.check_trusted(
        repo, integration_ref="main", base="main", head_ref="fix/9001", approved_sha=None, **SAME
    )


def test_a_missing_integration_ref_fails_closed(tmp_path: Path) -> None:
    repo = _fix_branch(tmp_path)
    with pytest.raises(config.ConfigError):
        path_guard.check_trusted(
            repo,
            integration_ref="origin/nope",
            base="main",
            head_ref="fix/9001",
            approved_sha=None,
            **SAME,
        )


@pytest.mark.parametrize(
    "bad",
    ["", "abc123", "b" * 39, "b" * 41, "g" * 40, "B" * 40, "--all", "HEAD", "main", SHA + "\n"],
)
def test_an_approved_sha_must_be_a_full_lowercase_hex_sha(
    bad: str, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    repo = _fix_branch(tmp_path)

    def boom(*_: object) -> bool:
        raise AssertionError("ancestry tested for a malformed sha")

    monkeypatch.setattr(gitutil, "is_ancestor", boom)
    errors = _guard(repo, bad, head_ref="accept/9001-demo")
    assert len(errors) == 1
    assert "approved SHA" in errors[0]
    assert _evaluate("accept/9001-demo", [], bad)  # the pure core refuses it too


def test_an_unknown_approved_sha_is_checked_before_any_ancestry_test(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    repo = _fix_branch(tmp_path)

    def boom(*_: object) -> bool:
        raise AssertionError("ancestry tested for an unknown commit")

    monkeypatch.setattr(gitutil, "is_ancestor", boom)
    errors = _guard(repo, SHA, head_ref="accept/9001-demo")
    assert "not in this PR's history" in errors[0]


def test_a_sha_that_is_not_an_ancestor_is_rejected(tmp_path: Path) -> None:
    repo = _fix_branch(tmp_path)
    h.git_run(repo, "checkout", "-q", "-b", "other", "main")
    other = h.commit(repo, {"x.txt": "x"}, "elsewhere")
    h.git_run(repo, "checkout", "-q", "fix/9001")
    assert "not in this PR's history" in _guard(repo, other, head_ref="accept/9001-demo")[0]


def test_deleting_a_guarded_path_after_the_approved_sha_is_caught(tmp_path: Path) -> None:
    repo = _fix_branch(tmp_path)
    approved = h.commit(repo, {"demo.feature": h.DEMO_FEATURE + "\n"}, "rows")
    assert _guard(repo, approved, head_ref="accept/9001-demo") == []
    (repo / "test_demo.py").unlink()
    _commit_staged(repo, "drop glue")
    assert "test_demo.py" in _guard(repo, approved, head_ref="accept/9001-demo")[0]


def test_git_errors_fail_closed(tmp_path: Path) -> None:
    repo = _fix_branch(tmp_path)
    with pytest.raises(RuntimeError):
        path_guard.check(
            repo, CFG, base="no-such-base", head_ref="fix/9001", approved_sha=None, **SAME
        )
    with pytest.raises(RuntimeError):
        path_guard.check(
            tmp_path / "not-a-repo",
            CFG,
            base="main",
            head_ref="fix/9001",
            approved_sha=None,
            **SAME,
        )
    with pytest.raises(ValueError, match="option"):
        path_guard.check(
            repo, CFG, base="--output=x", head_ref="fix/9001", approved_sha=None, **SAME
        )


@pytest.mark.parametrize("bad", ["", "abc", "b" * 39, "../x", "b" * 40 + "/../x", "B" * 40])
def test_is_full_sha_rejects_everything_but_forty_lowercase_hex(bad: str) -> None:
    assert approved_sha.is_full_sha(bad) is False


def test_is_full_sha_accepts_a_real_sha_and_rejects_non_strings() -> None:
    assert approved_sha.is_full_sha("0123456789abcdef" * 2 + "01234567") is True
    assert approved_sha.is_full_sha(None) is False
    assert approved_sha.is_full_sha(12345) is False


def test_status_lookups_refuse_a_malformed_sha_without_calling_gh(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    calls: list[tuple[str, ...]] = []
    monkeypatch.setattr(ghcli, "gh", lambda *a: calls.append(a) or "")
    with pytest.raises(ValueError, match="full 40"):
        approved_sha.github_has_status("o/r", allowed_creators=BOT)("../../x")
    with pytest.raises(ValueError, match="full 40"):
        approved_sha.post_status("o/r", "main")
    assert calls == []


def test_status_lookup_reads_every_page_and_fails_closed_on_gh_errors(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    calls: list[tuple[str, ...]] = []

    def fake(*args: str) -> str:
        calls.append(args)
        return _statuses(("success", "ci-bot", approved_sha.STATUS_CONTEXT))

    monkeypatch.setattr(ghcli, "gh", fake)
    assert _has_status(SHA) is True
    assert "--paginate" in calls[0]

    def failing(*_: str) -> str:
        raise RuntimeError("gh api failed")

    monkeypatch.setattr(ghcli, "gh", failing)
    with pytest.raises(RuntimeError):
        _has_status(SHA)


BOT = frozenset({"ci-bot"})


def _statuses(*rows: tuple[str, str, str]) -> str:
    """gh --jq '.[]' output: one compact JSON status per line, newest first (GitHub's order)."""
    return "\n".join(
        json.dumps({"state": state, "context": ctx, "creator": {"login": login}})
        for state, login, ctx in rows
    )


def _has_status(sha: str) -> bool:
    return approved_sha.github_has_status("o/r", allowed_creators=BOT)(sha)


C = approved_sha.STATUS_CONTEXT


@pytest.mark.parametrize(
    ("rows", "expected"),
    [
        ([("success", "ci-bot", C)], True),
        ([("failure", "ci-bot", C)], False),
        ([("pending", "ci-bot", C)], False),
        ([("success", "someone-else", C)], False),
        ([("success", "ci-bot", "other-context")], False),
        ([("failure", "ci-bot", C), ("success", "ci-bot", C)], False),  # newest first: failure wins
        ([("success", "ci-bot", C), ("failure", "ci-bot", C)], True),  # older failure superseded
        ([("failure", "someone-else", C), ("success", "ci-bot", C)], True),  # outsider can't veto
        ([("success", "someone-else", C), ("failure", "ci-bot", C)], False),
        ([], False),
    ],
)
def test_only_the_latest_allowed_success_status_counts(
    rows: list[tuple[str, str, str]], expected: bool, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(ghcli, "gh", lambda *a: _statuses(*rows))
    assert _has_status(SHA) is expected


def test_a_malformed_status_payload_fails_closed(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(ghcli, "gh", lambda *a: "not json")
    with pytest.raises(ValueError, match="Expecting value"):
        _has_status(SHA)


def test_a_creator_less_status_does_not_count(monkeypatch: pytest.MonkeyPatch) -> None:
    line = json.dumps({"state": "success", "context": C, "creator": None})
    monkeypatch.setattr(ghcli, "gh", lambda *a: line)
    assert _has_status(SHA) is False


# --- review round 2: exemption and history shapes ---------------------------------------------

DEV = h.demo_config(integration_branch="development")


@pytest.mark.parametrize(
    ("head_ref", "same_repo", "base_ref", "exempt"),
    [
        ("development", True, "main", True),
        ("development", False, "main", False),  # fork branch named like the integration branch
        ("development", True, "development", False),  # wrong base
        ("development", True, "fix/other", False),
        ("fix/1-x", True, "main", False),
    ],
)
def test_the_promotion_exemption_needs_same_repo_and_the_release_base(
    head_ref: str, same_repo: bool, base_ref: str, exempt: bool
) -> None:
    errors = _evaluate(head_ref, ["demo.feature"], cfg=DEV, same_repo=same_repo, base_ref=base_ref)
    assert (errors == []) is exempt


def test_a_fork_accept_branch_gets_no_accept_allowance() -> None:
    fork = _evaluate("accept/x", ["demo.feature"], same_repo=False)
    assert len(fork) == 1
    assert "demo.feature" in fork[0]
    assert _evaluate("accept/x", ["demo.feature"], same_repo=True) == []


@pytest.mark.parametrize("line", ["null", "[]", "[1]", "42", '"text"', "true"])
def test_a_non_object_status_line_is_rejected(line: str, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(ghcli, "gh", lambda *a: line)
    with pytest.raises(ValueError, match="not a JSON object"):
        _has_status(SHA)


def _page(*rows: tuple[str, str, str]) -> str:
    return _statuses(*rows) + "\n"


@pytest.mark.parametrize(
    ("newest_page", "older_page", "expected"),
    [
        ([("failure", "ci-bot", C)], [("success", "ci-bot", C)], False),
        ([("success", "ci-bot", C)], [("failure", "ci-bot", C)], True),
        ([("success", "someone-else", C)], [("success", "ci-bot", C)], True),
    ],
)
def test_latest_wins_across_a_page_boundary(
    newest_page: list[tuple[str, str, str]],
    older_page: list[tuple[str, str, str]],
    expected: bool,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    # gh --paginate concatenates the pages in order, newest page first.
    monkeypatch.setattr(ghcli, "gh", lambda *a: _page(*newest_page) + _page(*older_page))
    assert _has_status(SHA) is expected


def test_a_guarded_change_in_a_middle_commit_is_caught(tmp_path: Path) -> None:
    repo = _fix_branch(tmp_path)
    h.commit(repo, {"demo.feature": h.DEMO_FEATURE + "\n"}, "middle: edit spec")
    h.commit(repo, {"engine_demo.py": h.ENGINE_RIGHT + "\n"}, "innocuous head")
    assert "demo.feature" in _guard(repo)[0]


def test_a_merge_commit_bringing_a_guarded_change_is_caught(tmp_path: Path) -> None:
    repo = _fix_branch(tmp_path)
    h.git_run(repo, "checkout", "-q", "-b", "side", "main")
    h.commit(repo, {"demo.feature": h.DEMO_FEATURE + "\n"}, "side edit")
    h.git_run(repo, "checkout", "-q", "fix/9001")
    h.commit(repo, {"engine_demo.py": h.ENGINE_RIGHT + "\n"}, "own work")
    h.git_run(repo, "merge", "-q", "--no-ff", "-m", "merge side", "side")
    assert "demo.feature" in _guard(repo)[0]


def test_a_guarded_file_changed_and_restored_after_approval_is_accepted(tmp_path: Path) -> None:
    repo = _fix_branch(tmp_path)
    approved = h.commit(repo, {"demo.feature": h.DEMO_FEATURE + "\n"}, "rows")
    h.commit(repo, {"test_demo.py": h.WEAK_STEPS}, "B")
    h.commit(repo, {"test_demo.py": h.DEMO_STEPS}, "A again")
    assert _guard(repo, approved, head_ref="accept/9001-demo") == []
