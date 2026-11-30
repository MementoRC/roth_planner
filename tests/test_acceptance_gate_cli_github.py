"""CLI subcommands that read GitHub: gates, approved-sha and path-guard --lookup."""

from __future__ import annotations

import http.client
import json
import os
from pathlib import Path
from typing import Any

import pytest
import yaml

from scripts.acceptance_gate import __main__ as cli
from scripts.acceptance_gate import approved_sha, framing_lint
from scripts.acceptance_gate.__main__ import main
from tests import acceptance_gate_helpers as h
from tests.test_acceptance_gate_cli import GOOD_BODY, _accept_repo, _args, _guard_args

SLUG = "example/repo"
ISSUE_ROUTE = "/repos/example/repo/issues/9001"
URL_1 = "https://github.com/example/repo/issues/9001#issuecomment-1"
URL_2 = "https://github.com/example/repo/issues/9001#issuecomment-2"
URL_3 = "https://github.com/example/repo/issues/9001#issuecomment-3"
FAILED_LINT = {
    "framing_lint": "fail",
    "findings": [{"rule": "x"}],
    "intent_check": "ok",
    "note": "",
    "override": {"override_by": "owner", "comment_url": URL_1},
}
NOT_OWNER = "the comment author is not the owner"
NO_OVERRIDE = "::error::issue #9001: framing_lint=fail, intent_check=ok and no owner override\n"
BOT = "github-actions[bot]"


@pytest.fixture(autouse=True)
def _no_token(monkeypatch: pytest.MonkeyPatch) -> None:
    for name in cli.token_names(os.environ):
        monkeypatch.delenv(name, raising=False)


def _issue(body: str = GOOD_BODY, **fields: Any) -> dict[str, Any]:
    data = {"number": 9001, "body": body, "user": h.user("gate-owner"), **fields}
    return {ISSUE_ROUTE: data}


def _ruled(row_id: str, url: str) -> dict[str, Any]:
    dispute = {"status": "ruled", "ruling": "Owner ruled.", "ruled_by": "owner"}
    return h.row_data(id=row_id, dispute={**dispute, "issue_comment_url": url})


def _gates_repo(tmp_path: Path, *, with_ref: bool = True, **overrides: Any) -> tuple[Path, str]:
    repo = h.init_repo(tmp_path / "repo")
    sha = h.commit(repo, h.demo_files(), "base")
    if with_ref:
        h.git_run(repo, "update-ref", "refs/remotes/origin/main", sha)
    h.git_run(repo, "checkout", "-q", "-b", "accept/9001-demo")
    data = h.record_data(**{"config_sha": sha, **overrides})
    h.commit(repo, {"derivations/9001.yaml": h.record_yaml(data)}, "record")
    return repo, sha


def _gates(repo: Path, client: h.FakeGitHub | None, *extra: str) -> int:
    return main(_args("gates", repo, "--repo-slug", SLUG, *extra), github=client)


def test_gates_passes_when_every_input_verifies_and_looks_up_only_the_issue(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    repo, _sha = _gates_repo(tmp_path)
    client = h.FakeGitHub(_issue())
    assert _gates(repo, client) == 0
    assert capsys.readouterr().out == "record gates passed for 1 record(s)\n"
    assert client.calls == [ISSUE_ROUTE]


def test_gates_rejects_a_config_sha_that_is_not_on_the_integration_branch(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    repo, _sha = _gates_repo(tmp_path, config_sha="a" * 40)
    assert _gates(repo, h.FakeGitHub(_issue())) == 1
    assert capsys.readouterr().out == (
        "::error::issue #9001: config_sha aaaaaaaaaaaa is not on the integration branch\n"
    )


def test_gates_rejects_a_replayed_older_config(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    repo = h.init_repo(tmp_path / "repo")
    old = h.commit(repo, h.demo_files(), "base")
    files = {".acceptance.yml": yaml.safe_dump(h.config_data(domain_notes="newer"))}
    tip = h.commit(repo, files, "config changes")
    h.git_run(repo, "update-ref", "refs/remotes/origin/main", tip)
    h.git_run(repo, "checkout", "-q", "-b", "accept/9001-demo")
    data = h.record_data(config_sha=old)
    h.commit(repo, {"derivations/9001.yaml": h.record_yaml(data)}, "record")
    assert _gates(repo, h.FakeGitHub(_issue())) == 1
    assert capsys.readouterr().out == (
        f"::error::issue #9001: config_sha {old[:12]} is not on the integration branch\n"
    )


def test_gates_without_the_remote_tracking_ref_is_not_verified(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    repo, sha = _gates_repo(tmp_path, with_ref=False)
    assert _gates(repo, h.FakeGitHub(_issue())) == 1
    assert capsys.readouterr().out == (
        f"::error::issue #9001: config_sha {sha[:12]} is not on the integration branch\n"
    )


def test_gates_integration_ref_must_be_a_full_ref(tmp_path: Path) -> None:
    repo, _sha = _gates_repo(tmp_path)
    with pytest.raises(SystemExit) as caught:
        _gates(repo, h.FakeGitHub(_issue()), "--integration-ref", "main")
    assert caught.value.code == 2


def test_gates_honours_an_explicit_integration_ref(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    repo, sha = _gates_repo(tmp_path)
    h.git_run(repo, "update-ref", "refs/remotes/upstream/main", sha)
    args = ("--integration-ref", "refs/remotes/upstream/main")
    assert _gates(repo, h.FakeGitHub(_issue()), *args) == 0
    assert capsys.readouterr().out == "record gates passed for 1 record(s)\n"


def test_the_live_lint_is_authoritative_over_the_record(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    repo, _sha = _gates_repo(tmp_path)
    bad = GOOD_BODY.replace("it falls.", "it falls by $3,000.")
    assert _gates(repo, h.FakeGitHub(_issue(bad))) == 1
    expected = "".join(
        f"::error::issue #9001: live lint: {f.rule} (line {f.line}): {f.text}\n"
        for f in framing_lint.lint(bad)
    )
    assert expected
    assert capsys.readouterr().out == expected


def test_a_failed_issue_lookup_means_the_lint_did_not_run(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    repo, _sha = _gates_repo(tmp_path)
    assert _gates(repo, h.FakeGitHub()) == 1
    assert capsys.readouterr().out == (
        f"::warning::issue #9001: issue not verified: GitHub lookup failed: "
        f"GET {ISSUE_ROUTE} failed: 404\n"
        "::error::issue 9001 not authored by the owner\n"
        "::error::issue #9001: live lint not run\n"
    )


def test_an_issue_not_authored_by_the_owner_binds_nothing(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    rows = [_ruled("D1a", URL_2)]
    repo, _sha = _gates_repo(tmp_path, gates=FAILED_LINT, rows=rows)
    routes = {**_issue(user=h.user("intruder")), **h.issue_comment(1, "gate-owner", 9001)}
    routes.update(h.issue_comment(2, "gate-owner", 9001))
    client = h.FakeGitHub(routes)
    assert _gates(repo, client) == 1
    assert capsys.readouterr().out == (
        "::warning::issue #9001: issue not verified: the issue author is not the owner\n"
        "::error::issue 9001 not authored by the owner\n"
        "::error::issue #9001: live lint not run\n" + NO_OVERRIDE + ""
        "::error::D1a: ruling not verified against the owner's comment\n"
    )
    assert client.calls == [ISSUE_ROUTE]


def test_a_pull_request_number_is_not_an_issue(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    repo, _sha = _gates_repo(tmp_path)
    client = h.FakeGitHub(_issue(pull_request={"url": "x"}))
    assert _gates(repo, client) == 1
    assert capsys.readouterr().out == (
        "::warning::issue #9001: issue not verified: it is a pull request, not an issue\n"
        "::error::issue 9001 not authored by the owner\n"
        "::error::issue #9001: live lint not run\n"
    )


def test_the_owner_is_matched_by_id_when_the_config_has_owner_id(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    repo = h.init_repo(tmp_path / "repo")
    files = h.demo_files()
    files[".acceptance.yml"] = yaml.safe_dump(h.config_data(owner_id=7))
    sha = h.commit(repo, files, "base")
    h.git_run(repo, "update-ref", "refs/remotes/origin/main", sha)
    h.git_run(repo, "checkout", "-q", "-b", "accept/9001-demo")
    data = h.record_data(config_sha=sha)
    h.commit(repo, {"derivations/9001.yaml": h.record_yaml(data)}, "record")
    renamed = _issue(user=h.user("renamed-owner", user_id=7))
    assert _gates(repo, h.FakeGitHub(renamed)) == 0
    capsys.readouterr()
    taken = _issue(user=h.user("gate-owner", user_id=8))
    assert _gates(repo, h.FakeGitHub(taken)) == 1


def test_a_truncated_github_answer_is_an_expected_error(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    repo, _sha = _gates_repo(tmp_path)
    client = h.FakeGitHub({ISSUE_ROUTE: http.client.IncompleteRead(b"par")})
    assert _gates(repo, client) == 1
    assert capsys.readouterr().out == "::error::IncompleteRead: IncompleteRead(3 bytes read)\n"


def test_should_record_and_the_status_creator_compare_case_insensitively(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    decision = approved_sha.should_record(
        state="approved",
        reviewer="Gate-Owner",
        owner="gate-owner",
        head_ref="accept/1",
        accept_prefix="accept/",
        existing=None,
    )
    assert decision == (True, "first code-owner approval")
    line = json.dumps(
        {
            "context": "acceptance-approved-sha",
            "state": "success",
            "creator": {"login": "GitHub-Actions[bot]"},
        }
    )
    monkeypatch.setattr(approved_sha.ghcli, "gh", lambda *_a: line)
    has_status = approved_sha.github_has_status("o/r", allowed_creators=frozenset({BOT}))
    assert has_status("a" * 40) is True


def test_a_kelvin_sign_login_is_neither_the_owner_nor_an_allowed_creator(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    decision, _why = approved_sha.should_record(
        state="approved",
        reviewer="King",  # the Kelvin sign lowercases to "k"
        owner="king",
        head_ref="accept/1",
        accept_prefix="accept/",
        existing=None,
    )
    assert decision is False
    line = json.dumps(
        {
            "context": "acceptance-approved-sha",
            "state": "success",
            "creator": {"login": "King"},
        }
    )
    monkeypatch.setattr(approved_sha.ghcli, "gh", lambda *_a: line)
    has_status = approved_sha.github_has_status("o/r", allowed_creators=frozenset({"king"}))
    assert has_status("a" * 40) is False


def test_live_lint_text_cannot_open_a_workflow_command(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    repo, _sha = _gates_repo(tmp_path)
    bad = GOOD_BODY.replace(
        "Expected outcome: it falls.", "Expected outcome: ::add-mask::y $3,000."
    )
    assert _gates(repo, h.FakeGitHub(_issue(bad))) == 1
    out = capsys.readouterr().out
    assert "::add-mask" not in out
    assert all(row.startswith("::error::") for row in out.splitlines())


def test_a_verified_override_lets_a_failed_lint_through(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    repo, _sha = _gates_repo(tmp_path, gates=FAILED_LINT)
    client = h.FakeGitHub({**_issue(), **h.issue_comment(1, "gate-owner", 9001)})
    assert _gates(repo, client) == 0
    assert capsys.readouterr().out == "record gates passed for 1 record(s)\n"
    assert client.calls == [ISSUE_ROUTE, "/repos/example/repo/issues/comments/1"]


def test_an_override_comment_by_someone_else_does_not_count(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    repo, _sha = _gates_repo(tmp_path, gates=FAILED_LINT)
    client = h.FakeGitHub({**_issue(), **h.issue_comment(1, "intruder", 9001)})
    assert _gates(repo, client) == 1
    assert capsys.readouterr().out == (
        f"::warning::issue #9001: override comment not verified: {NOT_OWNER}\n{NO_OVERRIDE}"
    )


def test_a_verified_ruling_does_not_verify_the_override(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    repo, _sha = _gates_repo(tmp_path, gates=FAILED_LINT, rows=[_ruled("D1a", URL_2)])
    routes = {
        **_issue(),
        **h.issue_comment(1, "intruder", 9001),
        **h.issue_comment(2, "gate-owner", 9001),
    }
    assert _gates(repo, h.FakeGitHub(routes)) == 1
    assert capsys.readouterr().out == (
        f"::warning::issue #9001: override comment not verified: {NOT_OWNER}\n{NO_OVERRIDE}"
    )


def test_a_verified_override_does_not_verify_a_ruling(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    repo, _sha = _gates_repo(tmp_path, gates=FAILED_LINT, rows=[_ruled("D1a", URL_2)])
    routes = {
        **_issue(),
        **h.issue_comment(1, "gate-owner", 9001),
        **h.issue_comment(2, "intruder", 9001),
    }
    assert _gates(repo, h.FakeGitHub(routes)) == 1
    assert capsys.readouterr().out == (
        f"::warning::issue #9001: ruling comment for D1a not verified: {NOT_OWNER}\n"
        "::error::D1a: ruling not verified against the owner's comment\n"
    )


def test_every_ruling_url_is_verified_separately_and_all_must_pass(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    rows = [_ruled("D1a", URL_2), _ruled("D1b", URL_3)]
    repo, _sha = _gates_repo(tmp_path, rows=rows)
    routes = {
        **_issue(),
        **h.issue_comment(2, "gate-owner", 9001),
        **h.issue_comment(3, "intruder", 9001),
    }
    client = h.FakeGitHub(routes)
    assert _gates(repo, client) == 1
    assert capsys.readouterr().out == (
        f"::warning::issue #9001: ruling comment for D1b not verified: {NOT_OWNER}\n"
        "::error::D1a: ruling not verified against the owner's comment\n"
        "::error::D1b: ruling not verified against the owner's comment\n"
    )
    assert client.calls == [
        ISSUE_ROUTE,
        "/repos/example/repo/issues/comments/2",
        "/repos/example/repo/issues/comments/3",
    ]


def test_all_rulings_verified_passes(tmp_path: Path, capsys: pytest.CaptureFixture[str]) -> None:
    rows = [_ruled("D1a", URL_2), _ruled("D1b", URL_3)]
    repo, _sha = _gates_repo(tmp_path, rows=rows)
    routes = {
        **_issue(),
        **h.issue_comment(2, "gate-owner", 9001),
        **h.issue_comment(3, "gate-owner", 9001),
    }
    assert _gates(repo, h.FakeGitHub(routes)) == 0
    assert capsys.readouterr().out == "record gates passed for 1 record(s)\n"


def test_an_override_on_the_pr_verifies_only_when_the_pr_number_is_given(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    pr_url = "https://github.com/example/repo/pull/55#issuecomment-4"
    gates = {**FAILED_LINT, "override": {"override_by": "owner", "comment_url": pr_url}}
    repo, _sha = _gates_repo(tmp_path, gates=gates)
    routes = {**_issue(), **h.issue_comment(4, "gate-owner", 55)}
    assert _gates(repo, h.FakeGitHub(routes), "--pr", "55") == 0
    capsys.readouterr()
    assert _gates(repo, h.FakeGitHub(routes)) == 1
    assert capsys.readouterr().out == (
        "::warning::issue #9001: override comment not verified: "
        "the comment is on #55, not on the record's issue or PR\n" + NO_OVERRIDE
    )


def test_gates_needs_the_repository_slug(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    monkeypatch.delenv("GITHUB_REPOSITORY", raising=False)
    repo, _sha = _gates_repo(tmp_path)
    assert main(_args("gates", repo), github=h.FakeGitHub(_issue())) == 1
    assert capsys.readouterr().out == (
        "::error::RuntimeError: GITHUB_REPOSITORY is not set (the GitHub lookups run in CI only)\n"
    )
    assert main(_args("gates", repo, "--repo-slug", "bad slug"), github=None) == 1
    assert capsys.readouterr().out == (
        "::error::ValueError: repository slug 'bad slug' is not owner/name\n"
    )


def test_gates_may_read_the_token_for_its_default_client(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setenv("GH_TOKEN", "t0ken")
    repo, _sha = _gates_repo(tmp_path)
    monkeypatch.setattr(cli.github_api, "client_from_env", lambda: h.FakeGitHub(_issue()))
    assert main(_args("gates", repo, "--repo-slug", SLUG)) == 0


def _has_status_returning(monkeypatch: pytest.MonkeyPatch, wanted: set[str]) -> dict[str, Any]:
    seen: dict[str, Any] = {}

    def fake(slug: str, *, allowed_creators: frozenset[str]) -> Any:
        seen["args"] = (slug, allowed_creators)
        return lambda sha: sha in wanted

    monkeypatch.setattr(cli.approved_sha, "github_has_status", fake)
    return seen


def _sha_args(repo: Path, action: str, *extra: str) -> list[str]:
    return _args("approved-sha", repo, action, "--repo-slug", SLUG, "--status-creator", BOT, *extra)


def test_approved_sha_find_reports_the_first_approved_commit(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    repo = _accept_repo(tmp_path)
    later = h.commit(repo, {"note.txt": "x"}, "later")
    seen = _has_status_returning(monkeypatch, {later})
    assert main(_sha_args(repo, "find")) == 0
    assert capsys.readouterr().out == f"{later}\n"
    assert seen["args"] == (SLUG, frozenset({BOT}))
    _has_status_returning(monkeypatch, set())
    assert main(_sha_args(repo, "find")) == 0
    assert capsys.readouterr().out == ""


def _record_args(repo: Path, sha: str, reviewer: str = "gate-owner") -> list[str]:
    flags = ["--sha", sha, "--state", "approved", "--reviewer", reviewer]
    return _sha_args(repo, "record", *flags, "--head-ref", "accept/9001-demo")


def test_a_failing_status_post_is_an_expected_error(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    repo = _accept_repo(tmp_path)
    head = h.git_run(repo, "rev-parse", "HEAD").strip()

    def refuse(_slug: str, _sha: str) -> None:
        raise RuntimeError("gh api failed: HTTP 403")

    monkeypatch.setattr(cli.approved_sha, "post_status", refuse)
    _has_status_returning(monkeypatch, set())
    assert main(_record_args(repo, head)) == 1
    assert capsys.readouterr().out == (
        "first code-owner approval\n::error::RuntimeError: gh api failed: HTTP 403\n"
    )


def test_gates_with_no_changed_records_needs_no_slug_and_no_client(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    repo = _accept_repo(tmp_path)
    h.git_run(repo, "checkout", "-q", "main")
    monkeypatch.delenv("GITHUB_REPOSITORY", raising=False)

    def no_client() -> None:
        raise AssertionError("the client must not be built")

    monkeypatch.setattr(cli.github_api, "client_from_env", no_client)
    assert main(_args("gates", repo)) == 0
    assert capsys.readouterr().out == "record gates passed for 0 record(s)\n"


def test_approved_sha_record_posts_once_for_the_owner(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    repo = _accept_repo(tmp_path)
    head = h.git_run(repo, "rev-parse", "HEAD").strip()
    posted: list[tuple[str, str]] = []
    monkeypatch.setattr(
        cli.approved_sha, "post_status", lambda slug, sha: posted.append((slug, sha))
    )
    _has_status_returning(monkeypatch, set())
    assert main(_record_args(repo, head)) == 0
    assert capsys.readouterr().out == "first code-owner approval\n"
    assert posted == [(SLUG, head)]
    assert main(_record_args(repo, head, reviewer="intruder")) == 0
    assert capsys.readouterr().out == "reviewer intruder is not the code owner\n"
    _has_status_returning(monkeypatch, {head})
    assert main(_record_args(repo, head)) == 0
    assert capsys.readouterr().out == (
        f"the approved SHA is already recorded at {head[:12]}; never overwritten\n"
    )
    assert posted == [(SLUG, head)]


def test_approved_sha_record_needs_its_fields_and_a_status_creator(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    repo = _accept_repo(tmp_path)
    _has_status_returning(monkeypatch, set())
    assert main(_sha_args(repo, "record")) == 1
    assert capsys.readouterr().out == (
        "::error::record needs --sha, --state, --reviewer and --head-ref\n"
    )
    argv = _args("approved-sha", repo, "find", "--repo-slug", SLUG)
    assert main(argv) == 1
    assert capsys.readouterr().out == (
        "::error::ValueError: at least one --status-creator is required\n"
    )


def test_approved_sha_record_refuses_a_malformed_sha_without_echoing_a_command(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    repo = _accept_repo(tmp_path)
    _has_status_returning(monkeypatch, set())
    assert main(_record_args(repo, "x\n::add-mask::y")) == 1
    out = capsys.readouterr().out
    assert "::add-mask" not in out
    first, error = out.splitlines()
    assert first == "first code-owner approval"
    assert error.startswith("::error::ValueError: expected a full 40-hex commit sha")


def test_path_guard_lookup_finds_the_approved_sha_through_statuses(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    repo = _accept_repo(tmp_path)
    head = h.git_run(repo, "rev-parse", "HEAD").strip()
    seen = _has_status_returning(monkeypatch, {head})
    extra = ("--head-is-same-repo", "--lookup", "--repo-slug", SLUG, "--status-creator", BOT)
    assert main(_guard_args(repo, None, *extra)) == 0
    assert capsys.readouterr().out == (
        f"approved SHA: {head}\nacceptance files unchanged since the approved SHA\n"
    )
    assert seen["args"] == (SLUG, frozenset({BOT}))


def test_path_guard_lookup_and_an_explicit_sha_are_exclusive(tmp_path: Path) -> None:
    repo = _accept_repo(tmp_path)
    with pytest.raises(SystemExit) as caught:
        main(_guard_args(repo, "a" * 40, "--lookup"))
    assert caught.value.code == 2
