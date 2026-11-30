"""CLI wiring: python -m scripts.acceptance_gate <check>."""

from __future__ import annotations

import json
import os
from pathlib import Path

import pytest
import yaml

from scripts.acceptance_gate import __main__ as cli
from scripts.acceptance_gate import comment, framing_lint, record
from scripts.acceptance_gate.__main__ import main
from scripts.acceptance_gate.runner import RowRun
from tests import acceptance_gate_helpers as h

BASE = "refs/heads/main"
HOSTILE = "x\n::set-output name=a::b"
GOOD_BODY = (
    "## Behaviour\nOwner intent: keep it low.\nSymptom: it is high.\nInputs: a couple.\n"
    "Expected outcome: it falls.\n"
)


@pytest.fixture(autouse=True)
def _no_token(monkeypatch: pytest.MonkeyPatch) -> None:
    for name in cli.token_names(os.environ):
        monkeypatch.delenv(name, raising=False)


def _accept_repo(
    tmp_path: Path,
    *,
    base_engine: str = h.ENGINE_RIGHT,
    head_engine: str = h.ENGINE_RIGHT,
    steps: str = h.DEMO_STEPS,
) -> Path:
    repo = h.init_repo(tmp_path / "repo")
    h.commit(repo, h.demo_files(engine=base_engine, steps=steps), "base")
    h.git_run(repo, "checkout", "-q", "-b", "accept/9001-demo")
    files = {"derivations/9001.yaml": h.record_yaml(h.record_data())}
    if head_engine != base_engine:
        files["engine_demo.py"] = head_engine
    h.commit(repo, files, "record")
    return repo


def _args(command: str, repo: Path, *extra: str) -> list[str]:
    return [command, "--repo", str(repo), "--base", BASE, *extra]


def _json_text(value: object) -> str:
    return json.dumps(value, indent=2, sort_keys=True) + "\n"


def test_framing_lint_prints_the_gates_verdict(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    body = tmp_path / "body.md"
    body.write_text(GOOD_BODY, encoding="utf-8")
    assert main(["framing-lint", "--body", str(body)]) == 0
    assert capsys.readouterr().out == (
        json.dumps(framing_lint.report(GOOD_BODY), indent=2, sort_keys=True) + "\n"
    )
    bad = GOOD_BODY.replace("it falls.", "it falls by $3,000.")
    body.write_text(bad, encoding="utf-8")
    assert main(["framing-lint", "--body", str(body)]) == 1
    assert json.loads(capsys.readouterr().out)["framing_lint"] == "fail"


def test_framing_lint_output_cannot_open_a_command(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    body = tmp_path / "body.md"
    body.write_text(GOOD_BODY + "\n::add-mask::secret\n", encoding="utf-8")
    main(["framing-lint", "--body", str(body)])
    rows = capsys.readouterr().out.splitlines()
    assert rows
    assert not any(row.startswith("::") for row in rows)


def test_validate_record_good_and_bad(tmp_path: Path, capsys: pytest.CaptureFixture[str]) -> None:
    repo = _accept_repo(tmp_path)
    good = repo / "derivations" / "9001.yaml"
    bad = h.write_record(repo, 9002, h.record_data(config_sha="abc"))
    assert main(_args("validate-record", repo, str(good))) == 0
    assert capsys.readouterr().out == "1 record(s) valid\n"
    assert main(_args("validate-record", repo, str(bad))) == 1
    assert capsys.readouterr().out == (
        "::error::derivations/9002.yaml: config_sha must be a 40-hex commit SHA\n"
    )


def test_token_names_finds_only_credential_looking_variables() -> None:
    env = {"PATH": "/x", "HOME": "/h", "A_TOKEN_B": "1", "ACTIONS_RUNTIME_URL": "2", "LANG": "C"}
    assert cli.token_names(env) == ["ACTIONS_RUNTIME_URL", "A_TOKEN_B"]


def test_a_command_must_declare_whether_it_runs_pr_code() -> None:
    with pytest.raises(TypeError):
        cli.Command(lambda _args: 0)  # type: ignore[call-arg]
    assert all(isinstance(c.runs_pr_code, bool) for c in cli.COMMANDS.values())


def test_usage_errors_print_through_emit_and_exit_two(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    with pytest.raises(SystemExit) as caught:
        main(["approved-sha", "--base", BASE, "::stop-commands::x"])
    assert caught.value.code == 2
    out = capsys.readouterr().out
    assert out.startswith("::error::")
    assert "::stop-commands" not in out
    assert out.count("\n") == 1


@pytest.mark.parametrize("ref", ["refs/pull/1/head", "refs/tags/v1", "refs/notes/x", "refs/"])
@pytest.mark.parametrize("flag", ["--base", "--config-ref"])
def test_only_branch_refs_are_accepted(tmp_path: Path, flag: str, ref: str) -> None:
    argv = ["validate-record", "--repo", str(tmp_path), "--base", BASE, flag, ref, "x.yaml"]
    with pytest.raises(SystemExit) as caught:
        main(argv)
    assert caught.value.code == 2


def test_base_must_be_a_full_ref(tmp_path: Path) -> None:
    repo = _accept_repo(tmp_path)
    with pytest.raises(SystemExit) as caught:
        main(["validate-record", "--repo", str(repo), "--base", "main", "x.yaml"])
    assert caught.value.code == 2


def _plain_dir(tmp_path: Path) -> list[str]:
    plain = tmp_path / "plain"
    plain.mkdir()
    return ["validate-record", "--repo", str(plain), "--base", BASE, "x.yaml"]


@pytest.mark.parametrize(
    ("make_args", "prefix"),
    [
        pytest.param(
            lambda tmp: (
                _args("validate-record", _accept_repo(tmp), "x.yaml")[:3]
                + ["--base", "refs/heads/nope", "x.yaml"]
            ),
            "::error::ConfigError: trusted ref 'refs/heads/nope' not found;",
            id="config-error",
        ),
        pytest.param(
            _plain_dir, "::error::RuntimeError: git rev-parse --git-dir failed", id="runtime"
        ),
        pytest.param(
            lambda tmp: ["framing-lint", "--body", str(tmp / "missing.md")],
            "::error::FileNotFoundError: ",
            id="os-error",
        ),
        pytest.param(
            lambda tmp: ["framing-lint", "--body", str(_binary(tmp))],
            "::error::UnicodeDecodeError: ",
            id="value-error",
        ),
    ],
)
def test_expected_errors_exit_one_with_one_line_and_no_traceback(
    tmp_path: Path, capsys: pytest.CaptureFixture[str], make_args: object, prefix: str
) -> None:
    argv = make_args(tmp_path)  # type: ignore[operator]
    assert main(argv) == 1
    out = capsys.readouterr().out
    assert out.startswith(prefix)
    assert out.count("\n") == 1


def _binary(tmp_path: Path) -> Path:
    path = tmp_path / "binary.md"
    path.write_bytes(b"\xff\xfe\x00bad")
    return path


def test_missing_config_fails_closed_unless_bootstrap(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    repo = h.init_repo(tmp_path / "repo")
    h.commit(repo, {"README.md": "x"}, "base")
    h.git_run(repo, "checkout", "-q", "-b", "accept/9001-demo")
    files = {
        ".acceptance.yml": yaml.safe_dump(h.config_data()),
        "derivations/9001.yaml": h.record_yaml(h.record_data()),
    }
    h.commit(repo, files, "pr brings its own config")
    record = str(repo / "derivations" / "9001.yaml")
    assert main(_args("validate-record", repo, record)) == 1
    assert capsys.readouterr().out == (
        "::error::ConfigError: .acceptance.yml not found at refs/heads/main; "
        "the work tree copy is used only with --bootstrap\n"
    )
    assert main(_args("validate-record", repo, "--bootstrap", record)) == 0
    assert capsys.readouterr().out == "1 record(s) valid\n"


def test_untrusted_record_keys_cannot_inject_a_command(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    repo = _accept_repo(tmp_path)
    rec = repo / "derivations" / "9003.yaml"
    rec.write_text(h.record_yaml({**h.record_data(), HOSTILE: 1}), encoding="utf-8")
    assert main(_args("validate-record", repo, str(rec))) == 1
    assert capsys.readouterr().out == (
        "::error::derivations/9003.yaml: record: unknown key(s) x%0A:%3Aset-output name=a:%3Ab\n"
    )


def test_yaml_error_text_cannot_inject_a_command(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    repo = _accept_repo(tmp_path)
    rec = repo / "derivations" / "9004.yaml"
    rec.write_text("a: [\n::add-mask::x\n", encoding="utf-8")
    assert main(_args("validate-record", repo, str(rec))) == 1
    out = capsys.readouterr().out
    assert out.count("\n") == 1
    assert out.startswith("::error::")
    assert "::add-mask::" not in out


def test_the_token_is_not_needed_by_commands_that_run_no_pr_code(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setenv("GH_TOKEN", "t0ken")
    repo = _accept_repo(tmp_path)
    assert main(_args("validate-record", repo, str(repo / "derivations" / "9001.yaml"))) == 0


@pytest.mark.parametrize(
    "var",
    [
        "GH_TOKEN",
        "GITHUB_TOKEN",
        "GH_ENTERPRISE_TOKEN",
        "GITHUB_ENTERPRISE_TOKEN",
        "MY_SERVICE_TOKEN",
        "ACTIONS_ID_TOKEN_REQUEST_URL",
        "ACTIONS_RUNTIME_URL",
        "ACTIONS_RUNTIME_TOKEN",
    ],
)
@pytest.mark.parametrize("command", ["assertion-check", "red-at-base"])
def test_pr_code_commands_refuse_a_token_in_the_environment(
    command: str,
    var: str,
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    monkeypatch.setenv(var, "t0ken")

    def boom(*_a: object, **_k: object) -> None:
        raise AssertionError("PR code must not run")

    monkeypatch.setattr(cli.red_at_base, "check", boom)
    monkeypatch.setattr(cli, "worktree", boom)
    assert main(_args(command, tmp_path / "missing")) == 3
    assert capsys.readouterr().out == (
        f"::error::refusing to run PR code: {var} is set in the environment\n"
    )


def test_assertion_check_passes_and_writes_a_sorted_result(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    repo = _accept_repo(tmp_path)
    out = tmp_path / "result.json"
    assert main(_args("assertion-check", repo, "--out", str(out))) == 0
    assert capsys.readouterr().out == "every expected value of 1 row(s) is asserted\n"
    assert out.read_text(encoding="utf-8") == _json_text(
        {
            "command": "assertion-check",
            "deferred": [],
            "errors": [],
            "notes": [],
            "ok": True,
            "rows": 1,
        }
    )


def test_assertion_check_reports_a_survivor(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    repo = _accept_repo(tmp_path, steps=h.WEAK_STEPS)
    assert main(_args("assertion-check", repo)) == 1
    assert capsys.readouterr().out == "::error::D1a: nudging $42 on line 6 left the row green\n"


def test_assertion_check_deferred_is_machine_readable_and_not_a_pass(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    repo = _accept_repo(tmp_path, base_engine=h.ENGINE_WRONG, head_engine=h.ENGINE_WRONG)
    out = tmp_path / "result.json"
    assert main(_args("assertion-check", repo, "--out", str(out))) == 4
    note = "D1a: red at head (fix not merged yet); assertion check deferred"
    assert capsys.readouterr().out == (
        f"::notice::{note}\n"
        "::warning::D1a: assertion check deferred; the gate must re-run it after the fix merges\n"
    )
    assert out.read_text(encoding="utf-8") == _json_text(
        {
            "command": "assertion-check",
            "deferred": ["D1a"],
            "errors": [],
            "notes": [note],
            "ok": False,
            "rows": 1,
        }
    )


def test_assertion_check_refuses_an_issue_claimed_by_two_records(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    repo = _accept_repo(tmp_path)
    h.commit(repo, {"derivations/extra.yaml": h.record_yaml(h.record_data(issue=9001))}, "dup")
    assert main(_args("assertion-check", repo)) == 1
    assert capsys.readouterr().out == (
        "::error::ValueError: issue 9001 is claimed by more than one record\n"
    )


def test_assertion_check_refuses_a_row_id_contained_in_another(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    repo = _accept_repo(tmp_path)
    longer = h.record_data(issue=9003, rows=[h.row_data(id="D1ab")])
    h.commit(repo, {"derivations/9003.yaml": h.record_yaml(longer)}, "overlapping id")
    assert main(_args("assertion-check", repo)) == 1
    assert "row id D1a is contained in row id D1ab" in capsys.readouterr().out


def test_assertion_check_refuses_a_row_id_declared_twice(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    repo = _accept_repo(tmp_path)
    h.commit(repo, {"derivations/9002.yaml": h.record_yaml(h.record_data(issue=9002))}, "dup")
    assert main(_args("assertion-check", repo)) == 1
    assert capsys.readouterr().out == (
        "::error::ValueError: row id D1a is declared by more than one record\n"
    )


def test_red_at_base_passes_when_the_row_fails_on_its_assertion_at_base(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    repo = _accept_repo(tmp_path, base_engine=h.ENGINE_WRONG, head_engine=h.ENGINE_RIGHT)
    merge_base = h.git_run(repo, "rev-parse", "main").strip()
    out = tmp_path / "red.json"
    assert main(_args("red-at-base", repo, "--out", str(out))) == 0
    assert capsys.readouterr().out == "D1a: assertion\n1 row(s) fail on their assertion at base\n"
    assert out.read_text(encoding="utf-8") == _json_text(
        {
            "errors": [],
            "kinds": {"9001:D1a": "assertion"},
            "merge_base": merge_base,
            "notes": [],
            "ok": True,
        }
    )


def test_red_at_base_fails_when_the_row_already_passes_at_base(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    repo = _accept_repo(tmp_path)
    merge_base = h.git_run(repo, "rev-parse", "main").strip()
    assert main(_args("red-at-base", repo)) == 1
    assert capsys.readouterr().out == (
        "D1a: passed\n"
        f"::error::D1a: at merge-base {merge_base[:12]} the row must fail on its assertion, "
        "got passed: \n"
    )


def test_red_at_base_runs_at_the_merge_base_not_the_moved_base_tip(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    repo = _accept_repo(tmp_path, base_engine=h.ENGINE_WRONG, head_engine=h.ENGINE_RIGHT)
    fork_point = h.git_run(repo, "rev-parse", "main").strip()
    h.git_run(repo, "checkout", "-q", "main")
    h.commit(repo, {"engine_demo.py": h.ENGINE_RIGHT}, "base moves on and fixes the engine")
    h.git_run(repo, "checkout", "-q", "accept/9001-demo")
    out = tmp_path / "red.json"
    assert main(_args("red-at-base", repo, "--out", str(out))) == 0
    capsys.readouterr()
    assert json.loads(out.read_text(encoding="utf-8"))["merge_base"] == fork_point


def test_red_at_base_output_cannot_start_a_workflow_command(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    repo = _accept_repo(tmp_path, base_engine=h.ENGINE_WRONG, head_engine=h.ENGINE_RIGHT)
    hostile = "D1a\n::add-mask::secret"
    monkeypatch.setattr(
        cli.red_at_base,
        "check",
        lambda *_a, **_k: ([f"{hostile}: boom"], [RowRun(hostile, "assertion", "")]),
    )
    assert main(_args("red-at-base", repo)) == 1
    assert capsys.readouterr().out == (
        "D1a%0A:%3Aadd-mask:%3Asecret: assertion\n::error::D1a%0A:%3Aadd-mask:%3Asecret: boom\n"
    )


def test_rows_match_passes_on_a_matching_record(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    repo = _accept_repo(tmp_path)
    assert main(_args("rows-match", repo)) == 0
    assert capsys.readouterr().out == "rows match their derivation records\n"


def test_rows_match_fails_on_a_wrong_value(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    repo = _accept_repo(tmp_path)
    wrong = h.record_data(
        rows=[h.row_data(expected=["$43"], codex={**h.row_data()["codex"], "expected": ["$43"]})]
    )
    h.commit(repo, {"derivations/9001.yaml": h.record_yaml(wrong)}, "wrong value")
    assert main(_args("rows-match", repo)) == 1
    out = capsys.readouterr().out
    assert out.startswith("::error::D1a: Then steps assert ")
    assert out.count("\n") == 1


def test_glue_lint_passes_and_reports_a_frozen_literal(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    repo = _accept_repo(tmp_path)
    h.commit(repo, {"test_demo.py": h.DEMO_STEPS + "LIMIT = 5000\n"}, "advisory only")
    line = h.DEMO_STEPS.count("\n") + 1
    assert main(_args("glue-lint", repo)) == 0
    assert capsys.readouterr().out == (
        f"::warning file=test_demo.py,line={line}::advisory formula_heuristic: "
        "domain-sized constant 5000 (a threshold or table value?)\n"
        "glue lint passed on 1 file(s)\n"
    )
    h.commit(repo, {"test_demo.py": h.DEMO_STEPS + 'EXPECTED = "$42"\n'}, "frozen")
    assert main(_args("glue-lint", repo)) == 1
    assert capsys.readouterr().out == (
        f"::error::test_demo.py:{line}: frozen_literal: string holds expected $42\n"
    )


def test_glue_lint_refuses_a_symlinked_glue_file(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    repo = _accept_repo(tmp_path)
    (repo / "test_demo.py").unlink()
    (repo / "test_demo.py").symlink_to("engine_demo.py")
    h.git_run(repo, "add", "-A")
    h.git_run(repo, "commit", "-q", "-m", "link")
    assert main(_args("glue-lint", repo)) == 1
    assert (
        capsys.readouterr().out
        == "::error::test_demo.py is a symlink; glue files must be regular\n"
    )


def test_record_first_passes_and_fails(tmp_path: Path, capsys: pytest.CaptureFixture[str]) -> None:
    repo = _accept_repo(tmp_path)
    assert main(_args("record-first", repo)) == 0
    assert capsys.readouterr().out == "derivation records were committed first and are unchanged\n"
    h.commit(repo, {"derivations/9001.yaml": "# edited\n" + h.record_yaml(h.record_data())}, "edit")
    assert main(_args("record-first", repo)) == 1
    out = capsys.readouterr().out
    assert out.startswith("::error::derivations/9001.yaml changed in ")
    assert out.endswith(" without a ruling comment URL\n")


def test_record_first_rejects_a_first_commit_that_also_touches_other_files(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    repo = h.init_repo(tmp_path / "repo")
    h.commit(repo, h.demo_files(), "base")
    h.git_run(repo, "checkout", "-q", "-b", "accept/9001-demo")
    first = h.commit(
        repo,
        {"derivations/9001.yaml": h.record_yaml(h.record_data()), "other.txt": "x"},
        "record and more",
    )
    assert main(_args("record-first", repo)) == 1
    assert capsys.readouterr().out == (
        f"::error::first commit {first[:12]} must add derivation files only; "
        "it also touches ['other.txt']\n"
    )


def _guard_args(repo: Path, sha: str | None, *extra: str) -> list[str]:
    args = _args(
        "path-guard", repo, "--head-ref", "accept/9001-demo", "--base-branch", "main", *extra
    )
    return [*args, "--approved-sha", sha] if sha else args


def test_path_guard_with_an_explicit_sha(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    repo = _accept_repo(tmp_path)
    head = h.git_run(repo, "rev-parse", "HEAD").strip()
    assert main(_guard_args(repo, head, "--head-is-same-repo")) == 0
    assert capsys.readouterr().out == (
        f"approved SHA: {head}\nacceptance files unchanged since the approved SHA\n"
    )
    h.commit(repo, {"test_demo.py": h.WEAK_STEPS}, "weaken")
    assert main(_guard_args(repo, head, "--head-is-same-repo")) == 1
    assert capsys.readouterr().out == (
        f"approved SHA: {head}\n"
        f"::error::acceptance paths changed since the approved SHA {head[:12]}: test_demo.py\n"
    )


def test_path_guard_treats_the_head_as_a_fork_unless_told_otherwise(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    repo = _accept_repo(tmp_path)
    assert main(_guard_args(repo, None)) == 1
    assert capsys.readouterr().out == (
        "approved SHA: none yet\n"
        "::error::acceptance paths may change only on accept/* PRs; "
        "accept/9001-demo changes: derivations/9001.yaml\n"
    )


def test_path_guard_output_cannot_open_a_command(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    repo = _accept_repo(tmp_path)
    assert main(_guard_args(repo, "x\n::add-mask::y", "--head-is-same-repo")) == 1
    out = capsys.readouterr().out
    assert "::add-mask" not in out
    assert all(row.startswith(("approved SHA: ", "::error::")) for row in out.splitlines())


def _red_json(tmp_path: Path) -> Path:
    path = tmp_path / "red.json"
    path.write_text(json.dumps({"kinds": {"9001:D1a": "assertion"}}), encoding="utf-8")
    return path


def test_comment_renders_the_body_with_kinds_keyed_by_issue_and_row(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    repo = _accept_repo(tmp_path)
    out = tmp_path / "comment.md"
    argv = _args("comment", repo, "--red-at-base", str(_red_json(tmp_path)), "--out", str(out))
    assert main(argv) == 0
    capsys.readouterr()
    rec = record.load_record(repo / "derivations" / "9001.yaml", h.ROW_ID)
    expected = comment.body([rec], {(9001, "D1a"): "assertion"})
    assert "red at base: assertion" in expected
    assert out.read_text(encoding="utf-8") == expected


def test_comment_rejects_a_malformed_kinds_key(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    repo = _accept_repo(tmp_path)
    bad = tmp_path / "bad.json"
    bad.write_text(json.dumps({"kinds": {"D1a": "assertion"}}), encoding="utf-8")
    out = tmp_path / "comment.md"
    assert main(_args("comment", repo, "--red-at-base", str(bad), "--out", str(out))) == 1
    assert capsys.readouterr().out == (
        "::error::ValueError: red-at-base kinds key 'D1a' is not '<issue>:<row id>'\n"
    )
    assert not out.exists()


def test_comment_is_skipped_when_the_config_turns_it_off(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    repo = h.init_repo(tmp_path / "repo")
    files = h.demo_files()
    files[".acceptance.yml"] = yaml.safe_dump(h.config_data(checks={"per_row_comment": False}))
    h.commit(repo, files, "base")
    h.git_run(repo, "checkout", "-q", "-b", "accept/9001-demo")
    h.commit(repo, {"derivations/9001.yaml": h.record_yaml(h.record_data())}, "record")
    out = tmp_path / "comment.md"
    assert main(_args("comment", repo, "--out", str(out))) == 0
    assert capsys.readouterr().out == "per-row comment is off in .acceptance.yml\n"
    assert not out.exists()


def test_comment_writes_nothing_without_records(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    repo = _accept_repo(tmp_path)
    h.git_run(repo, "checkout", "-q", "main")
    out = tmp_path / "comment.md"
    assert main(_args("comment", repo, "--out", str(out))) == 0
    assert capsys.readouterr().out == "no derivation records changed; no comment\n"
    assert not out.exists()


def test_a_hostile_record_quote_cannot_open_a_command_in_the_comment(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    repo = _accept_repo(tmp_path)
    source = {"locator": "Synthetic Handbook", "quote": HOSTILE, "retrieved": "2026-11-27"}
    data = h.record_data(rows=[h.row_data(sources=[source])])
    h.commit(repo, {"derivations/9001.yaml": h.record_yaml(data)}, "hostile quote")
    out = tmp_path / "comment.md"
    assert main(_args("comment", repo, "--out", str(out))) == 0
    assert capsys.readouterr().out == "comment body written for 1 record(s)\n"
    body = out.read_text(encoding="utf-8")
    assert "::set-output" not in body
    assert not any(row.startswith("::") for row in body.splitlines())


@pytest.mark.parametrize("rel", ["derivations/sub/9005.yaml", "derivations/9005.yml"])
def test_a_record_outside_the_top_level_yaml_pattern_is_refused(
    tmp_path: Path, capsys: pytest.CaptureFixture[str], rel: str
) -> None:
    repo = _accept_repo(tmp_path)
    h.commit(repo, {rel: h.record_yaml(h.record_data(issue=9005))}, "stray")
    assert main(_args("rows-match", repo)) == 1
    assert capsys.readouterr().out == (
        f"::error::ValueError: {rel}: a record must be derivations/<name>.yaml "
        "(no subdirectory, no .yml)\n"
    )


def test_a_source_file_under_derivations_is_not_mistaken_for_a_record(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    repo = _accept_repo(tmp_path)
    h.commit(repo, {"derivations/9001/sources/p1.html": "<p>x</p>"}, "source")
    assert main(_args("rows-match", repo)) == 0
    assert capsys.readouterr().out == "rows match their derivation records\n"


def _repo_with_base_record(tmp_path: Path) -> Path:
    """main already holds record 9001 (row D1a); the PR branch then edits it."""
    repo = h.init_repo(tmp_path / "repo")
    files = {**h.demo_files(), "derivations/9001.yaml": h.record_yaml(h.record_data())}
    h.commit(repo, files, "base with a record")
    h.git_run(repo, "checkout", "-q", "-b", "accept/9001-demo")
    return repo


_SKIPPED = "D1a: unchanged since the base copy of its record; skipped"


def test_rows_unchanged_since_the_base_are_skipped_and_listed_in_notes(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    repo = _repo_with_base_record(tmp_path)
    gates = {"framing_lint": "pass", "findings": [], "intent_check": "ok", "note": "edited"}
    h.commit(repo, {"derivations/9001.yaml": h.record_yaml(h.record_data(gates=gates))}, "note")
    out = tmp_path / "result.json"
    assert main(_args("assertion-check", repo, "--out", str(out))) == 0
    assert capsys.readouterr().out == (
        f"::notice::{_SKIPPED}\nevery expected value of 0 row(s) is asserted\n"
    )
    assert json.loads(out.read_text(encoding="utf-8"))["notes"] == [_SKIPPED]
    assert json.loads(out.read_text(encoding="utf-8"))["rows"] == 0
    assert main(_args("red-at-base", repo, "--out", str(out))) == 0
    assert capsys.readouterr().out == (
        f"::notice::{_SKIPPED}\n0 row(s) fail on their assertion at base\n"
    )
    assert json.loads(out.read_text(encoding="utf-8"))["notes"] == [_SKIPPED]


def test_a_changed_row_is_run_again(
    tmp_path: Path, capsys: pytest.CaptureFixture[str], monkeypatch: pytest.MonkeyPatch
) -> None:
    repo = _repo_with_base_record(tmp_path)
    row = h.row_data(arithmetic="21 doubled, written another way, is 42")
    h.commit(repo, {"derivations/9001.yaml": h.record_yaml(h.record_data(rows=[row]))}, "edit")
    checked: list[str] = []
    real = cli.assertion_check.check_row

    def spy(work: Path, adapter: object, row: record.Row, *rest: object) -> object:
        checked.append(row.row_id)
        return real(work, adapter, row, *rest)  # type: ignore[arg-type]

    monkeypatch.setattr(cli.assertion_check, "check_row", spy)
    assert main(_args("assertion-check", repo)) == 0
    assert capsys.readouterr().out == "every expected value of 1 row(s) is asserted\n"
    assert checked == ["D1a"]


def _result(out: Path) -> dict[str, object]:
    return json.loads(out.read_text(encoding="utf-8"))


def test_a_spec_only_then_edit_is_caught_by_rows_match_and_assertion_check(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    repo = _repo_with_base_record(tmp_path)
    edited = h.DEMO_FEATURE.replace("Then the result is $42", "Then the result is $41")
    h.commit(repo, {"demo.feature": edited}, "edit only the Then value")
    assert main(_args("rows-match", repo)) == 1
    assert "::error::D1a: Then steps assert " in capsys.readouterr().out
    out = tmp_path / "result.json"
    main(_args("assertion-check", repo, "--out", str(out)))
    capsys.readouterr()
    result = _result(out)
    assert result["rows"] == 1
    assert _SKIPPED not in result["notes"]  # type: ignore[operator]


def test_a_glue_only_edit_reruns_every_row(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    repo = _repo_with_base_record(tmp_path)
    h.commit(repo, {"test_demo.py": h.WEAK_STEPS}, "weaken only the glue")
    assert main(_args("assertion-check", repo)) == 1
    assert capsys.readouterr().out == "::error::D1a: nudging $42 on line 6 left the row green\n"


def test_a_deleted_scenario_with_an_unchanged_record_row_is_flagged(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    repo = _repo_with_base_record(tmp_path)
    gone = h.DEMO_FEATURE.replace(
        "  Scenario: D1a: Doubling\n    Given the number 21\n"
        "    When it is doubled\n    Then the result is $42\n\n",
        "",
    )
    assert gone != h.DEMO_FEATURE
    h.commit(repo, {"demo.feature": gone}, "delete the scenario")
    assert main(_args("rows-match", repo)) == 1
    assert "::error::row D1a: expected exactly one scenario named 'D1a: ...', found 0\n" in (
        capsys.readouterr().out
    )


def test_red_at_base_still_skips_a_row_whose_record_is_unchanged(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    repo = _repo_with_base_record(tmp_path)
    h.commit(repo, {"test_demo.py": h.WEAK_STEPS}, "glue only")
    assert main(_args("red-at-base", repo)) == 0
    assert capsys.readouterr().out == "0 row(s) fail on their assertion at base\n"


@pytest.mark.parametrize(("before", "after"), [(1, True), (5, 5.0)])
def test_a_row_edit_that_only_changes_a_scalar_type_counts_as_changed(
    tmp_path: Path, capsys: pytest.CaptureFixture[str], before: object, after: object
) -> None:
    repo = h.init_repo(tmp_path / "repo")
    old = h.row_data(inputs={"number": "21", "extra": before})
    files = {**h.demo_files(), "derivations/9001.yaml": h.record_yaml(h.record_data(rows=[old]))}
    h.commit(repo, files, "base with a record")
    h.git_run(repo, "checkout", "-q", "-b", "accept/9001-demo")
    new = h.row_data(inputs={"number": "21", "extra": after})
    h.commit(repo, {"derivations/9001.yaml": h.record_yaml(h.record_data(rows=[new]))}, "retype")
    out = tmp_path / "result.json"
    assert main(_args("assertion-check", repo, "--out", str(out))) == 0
    capsys.readouterr()
    assert _result(out)["rows"] == 1


def test_a_row_whose_raw_form_cannot_be_dumped_counts_as_changed(
    tmp_path: Path, capsys: pytest.CaptureFixture[str], monkeypatch: pytest.MonkeyPatch
) -> None:
    repo = h.init_repo(tmp_path / "repo")
    mixed = {"number": "21", "extra": {1: "a", "b": 2}}  # keys of two types
    row = h.row_data(inputs=mixed)
    files = {**h.demo_files(), "derivations/9001.yaml": h.record_yaml(h.record_data(rows=[row]))}
    h.commit(repo, files, "base with a record")
    h.git_run(repo, "checkout", "-q", "-b", "accept/9001-demo")
    gates = {"framing_lint": "pass", "findings": [], "intent_check": "ok", "note": "edited"}
    data = h.record_data(rows=[row], gates=gates)
    h.commit(repo, {"derivations/9001.yaml": h.record_yaml(data)}, "touch the record")
    out = tmp_path / "result.json"
    real_dump = yaml.safe_dump

    def refuse_sorting(data: object, *args: object, **kwargs: object) -> str:
        if kwargs.get("sort_keys"):  # what a dumper that cannot order mixed keys does
            raise TypeError("'<' not supported between instances of 'str' and 'int'")
        return real_dump(data, *args, **kwargs)  # type: ignore[arg-type]

    monkeypatch.setattr(cli.yaml, "safe_dump", refuse_sorting)
    assert main(_args("assertion-check", repo, "--out", str(out))) == 0
    capsys.readouterr()
    assert _result(out)["rows"] == 1


@pytest.mark.parametrize("exc", [ValueError("bad"), RecursionError("deep")])
def test_canonical_fails_closed_on_any_exception(
    monkeypatch: pytest.MonkeyPatch, exc: Exception
) -> None:
    def boom(*_args: object, **_kwargs: object) -> str:
        raise exc

    monkeypatch.setattr(cli.yaml, "safe_dump", boom)
    first, second = cli._canonical({"a": 1}), cli._canonical({"a": 1})
    assert first != second  # a fresh sentinel equals nothing: the row counts as changed


def _second_row() -> dict[str, object]:
    return h.row_data(
        id="D2a",
        inputs={"number": "1"},
        expected=["$2"],
        codex={**h.row_data()["codex"], "expected": ["$2"]},
    )


def _two_spec_repo(tmp_path: Path) -> Path:
    """One record (D1a in demo.feature, D2a in other.feature) on main; the PR edits it."""
    repo = h.init_repo(tmp_path / "repo")
    spec = {"format": "gherkin", "paths": ["demo.feature", "other.feature"]}
    other = "Feature: Other\n\n  Scenario: D2a: Other\n    Given the number 1\n"
    other += "    When it is doubled\n    Then the result is $2\n"
    data = h.record_data(rows=[h.row_data(), _second_row()])
    files = {
        **h.demo_files(),
        ".acceptance.yml": yaml.safe_dump(h.config_data(spec=spec), sort_keys=False),
        "other.feature": other,
        "derivations/9001.yaml": h.record_yaml(data),
    }
    h.commit(repo, files, "base")
    h.git_run(repo, "checkout", "-q", "-b", "accept/9001-demo")
    return repo


def test_only_rows_of_the_edited_spec_rerun_when_two_specs_exist(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    repo = _two_spec_repo(tmp_path)
    edited = h.DEMO_FEATURE.replace("Then the result is $42", "Then the result is $41")
    gates = {"framing_lint": "pass", "findings": [], "intent_check": "ok", "note": "edited"}
    data = h.record_data(rows=[h.row_data(), _second_row()], gates=gates)
    files = {"demo.feature": edited, "derivations/9001.yaml": h.record_yaml(data)}
    h.commit(repo, files, "edit one")
    out = tmp_path / "result.json"
    main(_args("assertion-check", repo, "--out", str(out)))
    capsys.readouterr()
    result = _result(out)
    assert result["rows"] == 1
    assert result["notes"] == ["D2a: unchanged since the base copy of its record; skipped"]


def test_a_malformed_changed_spec_reruns_every_row(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    repo = _repo_with_base_record(tmp_path)
    h.commit(repo, {"demo.feature": "this is not gherkin\n"}, "break the spec")
    out = tmp_path / "result.json"
    assert main(_args("assertion-check", repo, "--out", str(out))) == 1
    capsys.readouterr()
    result = _result(out)
    assert result["rows"] == 1
    assert result["errors"]


def test_a_record_for_another_issue_is_all_new(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    repo = _repo_with_base_record(tmp_path)
    data = h.record_data(issue=9002)
    h.git_run(repo, "rm", "-q", "derivations/9001.yaml")  # the filename must name the issue
    h.commit(repo, {"derivations/9002.yaml": h.record_yaml(data)}, "re-pointed")
    assert main(_args("assertion-check", repo)) == 0
    assert capsys.readouterr().out == "every expected value of 1 row(s) is asserted\n"


def test_rows_match_fails_for_a_scenario_with_no_record_in_a_changed_spec(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    repo = _accept_repo(tmp_path)
    extra = "\n  Scenario: D2a: New\n    Given the number 1\n    When it is doubled\n    Then the result is $2\n"
    h.commit(repo, {"demo.feature": h.DEMO_FEATURE + extra}, "spec grows")
    assert main(_args("rows-match", repo)) == 1
    assert capsys.readouterr().out == "".join(
        f"::error::{row}: scenario in demo.feature has no derivation record\n"
        for row in ("D1b", "D1c", "D2a")
    )


def test_a_scenario_covered_by_an_unchanged_base_record_is_fine(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    repo = _repo_with_base_record(tmp_path)
    h.commit(repo, {"demo.feature": h.DEMO_FEATURE + "\n"}, "touch the spec")
    assert main(_args("rows-match", repo)) == 1
    assert capsys.readouterr().out == "".join(
        f"::error::{row}: scenario in demo.feature has no derivation record\n"
        for row in ("D1b", "D1c")
    )


_DUPLICATE = "::error::ValueError: row id D1a is declared by more than one record\n"


@pytest.mark.parametrize("command", ["rows-match", "glue-lint", "red-at-base", "assertion-check"])
def test_a_repeated_row_id_is_refused_by_every_row_command(
    tmp_path: Path, capsys: pytest.CaptureFixture[str], command: str
) -> None:
    repo = _accept_repo(tmp_path)
    h.commit(repo, {"derivations/9002.yaml": h.record_yaml(h.record_data(issue=9002))}, "dup")
    assert main(_args(command, repo)) == 1
    assert capsys.readouterr().out == _DUPLICATE


def test_a_row_id_repeated_in_an_unchanged_base_record_is_refused(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    repo = _repo_with_base_record(tmp_path)
    h.commit(repo, {"derivations/9002.yaml": h.record_yaml(h.record_data(issue=9002))}, "dup")
    assert main(_args("glue-lint", repo)) == 1
    assert capsys.readouterr().out == _DUPLICATE


def test_glue_lint_also_guards_the_expected_values_of_base_records(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    repo = h.init_repo(tmp_path / "repo")
    other = h.row_data(
        id="D9a", expected=["$7"], codex={**h.row_data()["codex"], "expected": ["$7"]}
    )
    record9 = h.record_yaml(h.record_data(issue=9000, rows=[other]))
    h.commit(repo, {**h.demo_files(), "derivations/9000.yaml": record9}, "base")
    h.git_run(repo, "checkout", "-q", "-b", "accept/9001-demo")
    h.commit(repo, {"test_demo.py": h.DEMO_STEPS + 'FROZEN = "$7"\n'}, "glue only")
    line = h.DEMO_STEPS.count("\n") + 1
    assert main(_args("glue-lint", repo)) == 1
    assert capsys.readouterr().out == (
        f"::error::test_demo.py:{line}: frozen_literal: string holds expected $7\n"
    )


@pytest.mark.parametrize("command", ["assertion-check", "red-at-base"])
def test_a_failure_replaces_a_stale_result_file_with_a_failure_record(
    tmp_path: Path, capsys: pytest.CaptureFixture[str], command: str
) -> None:
    repo = _accept_repo(tmp_path)
    out = tmp_path / "result.json"
    out.write_text('{"ok": true}', encoding="utf-8")
    argv = [command, "--repo", str(repo), "--base", "refs/heads/nope", "--out", str(out)]
    assert main(argv) == 1
    message = (
        "ConfigError: trusted ref 'refs/heads/nope' not found; fetch it before loading "
        ".acceptance.yml"
    )
    assert capsys.readouterr().out == f"::error::{message}\n"
    assert out.read_text(encoding="utf-8") == _json_text(
        {"command": command, "errors": [message], "ok": False}
    )


def test_a_refused_run_also_writes_a_failure_record(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setenv("GH_TOKEN", "t0ken")
    out = tmp_path / "result.json"
    out.write_text('{"ok": true}', encoding="utf-8")
    assert main(_args("assertion-check", tmp_path, "--out", str(out))) == 3
    expected = "refusing to run PR code: GH_TOKEN is set in the environment"
    assert out.read_text(encoding="utf-8") == _json_text(
        {"command": "assertion-check", "errors": [expected], "ok": False}
    )


def test_a_failing_comment_leaves_no_stale_body(tmp_path: Path) -> None:
    repo = _accept_repo(tmp_path)
    out = tmp_path / "comment.md"
    out.write_text("stale", encoding="utf-8")
    argv = ["comment", "--repo", str(repo), "--base", "refs/heads/nope", "--out", str(out)]
    assert main(argv) == 1
    assert not out.exists()


def test_paths_in_messages_are_repo_relative() -> None:
    cli._ROOTS[:] = ["/work/repo", "/work/other"]
    try:
        assert cli._hide("/work/repo/a/b.py:3 in /work/repo") == "a/b.py:3 in ."
    finally:
        cli._ROOTS[:] = []


def test_deferred_and_an_error_together_exit_one(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    repo = _accept_repo(tmp_path, base_engine=h.ENGINE_WRONG, head_engine=h.ENGINE_WRONG)
    broken = h.row_data(
        id="D1b", expected=["$63"], codex={**h.row_data()["codex"], "expected": ["$63"]}
    )
    data = h.record_data(rows=[h.row_data(), broken])
    h.commit(repo, {"derivations/9001.yaml": h.record_yaml(data)}, "two rows")
    out = tmp_path / "result.json"
    assert main(_args("assertion-check", repo, "--out", str(out))) == 1
    printed = capsys.readouterr().out
    assert "::warning::D1a: assertion check deferred" in printed
    assert "::error::D1b: at head the row is missing_step" in printed
    result = json.loads(out.read_text(encoding="utf-8"))
    assert result["deferred"] == ["D1a"]
    assert result["ok"] is False
    assert len(result["errors"]) == 1


def test_a_missing_merge_base_is_an_error_not_a_pass(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    repo = _accept_repo(tmp_path)
    h.git_run(repo, "checkout", "-q", "--orphan", "lone")
    h.git_run(repo, "rm", "-rf", "-q", ".")
    h.commit(repo, {"x.txt": "1"}, "unrelated history")
    out = tmp_path / "red.json"
    assert main(_args("red-at-base", repo, "--out", str(out))) == 1
    printed = capsys.readouterr().out
    assert printed.startswith("::error::RuntimeError: git diff ")
    assert printed.count("\n") == 1
    assert json.loads(out.read_text(encoding="utf-8"))["ok"] is False


def test_config_ref_picks_the_config_independently_of_the_base(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    repo = _accept_repo(tmp_path)
    record_path = str(repo / "derivations" / "9001.yaml")
    h.git_run(repo, "checkout", "-q", "-b", "trusted", "main")
    strict = h.config_data()
    strict["adapter"]["row_id_pattern"] = "X[0-9]+"
    h.commit(repo, {".acceptance.yml": yaml.safe_dump(strict)}, "stricter config")
    h.git_run(repo, "checkout", "-q", "accept/9001-demo")
    assert main(_args("validate-record", repo, record_path)) == 0
    capsys.readouterr()
    argv = _args("validate-record", repo, "--config-ref", "refs/heads/trusted", record_path)
    assert main(argv) == 1
    assert capsys.readouterr().out.startswith(
        "::error::derivations/9001.yaml: rows[0]: id must match X[0-9]+"
    )


def test_a_missing_red_at_base_file_is_an_error(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    repo = _accept_repo(tmp_path)
    out = tmp_path / "comment.md"
    argv = _args("comment", repo, "--red-at-base", str(tmp_path / "gone.json"), "--out", str(out))
    assert main(argv) == 1
    assert capsys.readouterr().out.startswith("::error::FileNotFoundError: ")
    assert not out.exists()


def test_validate_record_without_paths_checks_the_records_the_pr_changes(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    repo = _accept_repo(tmp_path)
    assert main(_args("validate-record", repo)) == 0
    assert capsys.readouterr().out == "1 record(s) valid\n"
    h.commit(repo, {"derivations/9002.yaml": h.record_yaml(h.record_data(config_sha="abc"))}, "bad")
    assert main(_args("validate-record", repo)) == 1
    assert capsys.readouterr().out == (
        "::error::derivations/9002.yaml: config_sha must be a 40-hex commit SHA\n"
    )
