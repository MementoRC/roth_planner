"""CLI wiring: python -m scripts.acceptance_gate <check>."""

from __future__ import annotations

import json
from pathlib import Path

import pytest
import yaml

from scripts.acceptance_gate import __main__ as cli
from scripts.acceptance_gate import framing_lint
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
    monkeypatch.delenv("GH_TOKEN", raising=False)
    monkeypatch.delenv("GITHUB_TOKEN", raising=False)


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
    assert capsys.readouterr().out == (f"::error::{bad}: config_sha must be a 40-hex commit SHA\n")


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
        f"::error::{rec}: record: unknown key(s) x%0A:%3Aset-output name=a:%3Ab\n"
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


@pytest.mark.parametrize("var", ["GH_TOKEN", "GITHUB_TOKEN"])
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
        {"errors": [], "kinds": {"9001:D1a": "assertion"}, "merge_base": merge_base, "ok": True}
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
