"""Acceptance-gate CLI: python -m scripts.acceptance_gate <check> [options].

Every diff-based check takes ``--base`` (the PR base, a FULL ref such as
``refs/remotes/origin/development``) and reads ``.acceptance.yml`` from ``--config-ref``
(default: ``--base``), never from the PR head. A base without the config is an error unless
``--bootstrap`` is given (the one PR that introduces the config).

Exit codes: 0 pass; 1 the check failed, or an expected error (git, config, record, I/O ...)
was reported as one ``::error::`` line; 2 usage error (argparse); 3 refused to run PR code
because GH_TOKEN or GITHUB_TOKEN is set in the environment; 4 ``assertion-check`` found no
error but at least one row was DEFERRED (red at head, so nothing was checked). A deferred row
is not a pass: the gate must re-run ``assertion-check`` after the fix merges. The machine-
readable form is the ``deferred`` list in the ``--out`` JSON.

Subcommands that run PR code (``assertion-check``, ``red-at-base``) refuse a token in their
environment. All untrusted text is escaped by ``emit`` before it is printed.
"""

from __future__ import annotations

import argparse
import os
import subprocess
import sys
import tempfile
from collections.abc import Callable, Mapping
from dataclasses import dataclass
from pathlib import Path
from typing import Any

from scripts.acceptance_gate import (
    assertion_check,
    config,
    emit,
    framing_lint,
    gitutil,
    record,
    red_at_base,
)
from scripts.acceptance_gate.gherkin_rows import SpecError, find_scenario
from scripts.acceptance_gate.runner import worktree

EXIT_OK, EXIT_FAILED, EXIT_REFUSED, EXIT_DEFERRED = 0, 1, 3, 4
TOKEN_VARS = ("GH_TOKEN", "GITHUB_TOKEN")
_EXPECTED_ERRORS = (RuntimeError, ValueError, OSError, LookupError, subprocess.SubprocessError)


class TokenRefusedError(RuntimeError):
    """A command that runs PR code was started with a GitHub token in its environment."""


def refuse_tokens(environ: Mapping[str, str]) -> None:
    present = [name for name in TOKEN_VARS if name in environ]
    if present:
        verb = "is" if len(present) == 1 else "are"
        raise TokenRefusedError(
            f"refusing to run PR code: {', '.join(present)} {verb} set in the environment"
        )


@dataclass(frozen=True)
class Context:
    repo: Path
    cfg: config.Config
    base: str
    changed: list[str]

    @property
    def record_paths(self) -> list[str]:
        return sorted(
            p for p in self.changed if self.cfg.is_record(p) and (self.repo / p).is_file()
        )

    def records(self) -> list[record.Record]:
        pattern = self.cfg.adapter.row_id_pattern
        return [record.load_record(self.repo / p, pattern) for p in self.record_paths]

    def indexed_rows(self) -> list[tuple[int, record.Row]]:
        """(issue, row) for every row, in path order; a row id may be declared only once."""
        found: list[tuple[int, record.Row]] = []
        seen: set[str] = set()
        for rec in self.records():
            for row in rec.rows:
                if row.row_id in seen:
                    raise ValueError(f"row id {row.row_id} is declared by more than one record")
                seen.add(row.row_id)
                found.append((rec.issue, row))
        return found

    def rows(self) -> list[record.Row]:
        return [row for _issue, row in self.indexed_rows()]


def _load_config(args: argparse.Namespace) -> config.Config:
    return config.load(
        Path(args.repo).resolve(), ref=args.config_ref or args.base, bootstrap=args.bootstrap
    )


def _context(args: argparse.Namespace) -> Context:
    repo = Path(args.repo).resolve()
    return Context(repo, _load_config(args), args.base, gitutil.changed_paths(repo, args.base))


def _report(errors: list[str], ok: str) -> int:
    for error in errors:
        emit.error(error)
    if not errors:
        emit.line(ok)
    return EXIT_FAILED if errors else EXIT_OK


def _write_json(out: str | None, payload: dict[str, Any]) -> None:
    if out:
        Path(out).write_text(emit.dumps(payload) + "\n", encoding="utf-8")


def cmd_validate_record(args: argparse.Namespace) -> int:
    cfg = _load_config(args)
    errors = []
    for path in args.paths:
        try:
            record.load_record(Path(path), cfg.adapter.row_id_pattern)
        except record.RecordError as exc:
            errors.append(str(exc))
    return _report(errors, f"{len(args.paths)} record(s) valid")


def cmd_framing_lint(args: argparse.Namespace) -> int:
    verdict = framing_lint.report(Path(args.body).read_text(encoding="utf-8"))
    print(emit.dumps(verdict))
    return EXIT_OK if verdict["framing_lint"] == "pass" else EXIT_FAILED


def cmd_assertion_check(args: argparse.Namespace) -> int:
    ctx = _context(args)
    rows = ctx.rows()
    errors: list[str] = []
    notes: list[str] = []
    deferred: list[str] = []
    if rows:
        with tempfile.TemporaryDirectory() as tmp, worktree(ctx.repo, "HEAD", Path(tmp)) as work:
            for row in rows:
                try:
                    scenario = find_scenario(work, ctx.cfg, row.row_id)
                except SpecError as exc:
                    errors.append(str(exc))
                    continue
                result = assertion_check.check_row(work, ctx.cfg.adapter, row, scenario, Path(tmp))
                errors += result.errors
                notes += result.notes
                if result.deferred:
                    deferred.append(row.row_id)
    _write_json(
        args.out,
        {
            "command": "assertion-check",
            "deferred": sorted(deferred),
            "errors": sorted(errors),
            "notes": sorted(notes),
            "ok": not errors and not deferred,
            "rows": len(rows),
        },
    )
    for note in notes:
        emit.notice(note)
    for row_id in deferred:
        emit.warning(
            f"{row_id}: assertion check deferred; the gate must re-run it after the fix merges"
        )
    if errors or deferred:
        for error in errors:
            emit.error(error)
        return EXIT_FAILED if errors else EXIT_DEFERRED
    emit.line(f"every expected value of {len(rows)} row(s) is asserted")
    return EXIT_OK


def cmd_red_at_base(args: argparse.Namespace) -> int:
    ctx = _context(args)
    indexed = ctx.indexed_rows()
    merge_base, problem = red_at_base.merge_base(ctx.repo, ctx.base)
    errors: list[str] = [problem] if problem else []
    runs: list[Any] = []
    if not problem:
        with tempfile.TemporaryDirectory() as tmp:
            errors, runs = red_at_base.check(
                ctx.repo,
                ctx.cfg,
                base_ref=ctx.base,
                rows=[r for _i, r in indexed],
                scratch=Path(tmp),
            )
    for run in runs:
        emit.line(f"{run.row_id}: {run.kind}")
    code = _report(errors, f"{len(runs)} row(s) fail on their assertion at base")
    if args.out:
        issue_of = {row.row_id: issue for issue, row in indexed}
        _write_json(
            args.out,
            {
                "errors": sorted(errors),
                "kinds": {f"{issue_of[r.row_id]}:{r.row_id}": r.kind for r in runs},
                "merge_base": merge_base,
                "ok": not errors,
            },
        )
    return code


@dataclass(frozen=True)
class Command:
    run: Callable[[argparse.Namespace], int]
    runs_pr_code: bool = False


COMMANDS: dict[str, Command] = {
    "validate-record": Command(cmd_validate_record),
    "framing-lint": Command(cmd_framing_lint),
    "assertion-check": Command(cmd_assertion_check, runs_pr_code=True),
    "red-at-base": Command(cmd_red_at_base, runs_pr_code=True),
}


def _full_ref(value: str) -> str:
    if not value.startswith("refs/"):
        raise argparse.ArgumentTypeError(
            f"{value!r} is not a full ref (use e.g. refs/remotes/origin/development)"
        )
    return value


def build_parser() -> argparse.ArgumentParser:
    diff = argparse.ArgumentParser(add_help=False)
    diff.add_argument("--repo", default=".", help="repository root (default: .)")
    diff.add_argument("--base", required=True, type=_full_ref, help="PR base, as a full ref")
    diff.add_argument("--config-ref", default=None, type=_full_ref, help="default: --base")
    diff.add_argument(
        "--bootstrap",
        action="store_true",
        help="use the work-tree .acceptance.yml when the base has none (the config PR only)",
    )
    parser = argparse.ArgumentParser(prog="python -m scripts.acceptance_gate", description=__doc__)
    sub = parser.add_subparsers(dest="command", required=True)

    p = sub.add_parser("validate-record", parents=[diff], help="validate derivation records")
    p.add_argument("paths", nargs="+")
    p = sub.add_parser("framing-lint", help="lint an issue body's ## Behaviour section")
    p.add_argument("--body", required=True, help="file holding the issue body")
    p = sub.add_parser("assertion-check", parents=[diff])
    p.add_argument("--out", default=None, help="write the result JSON here")
    p = sub.add_parser("red-at-base", parents=[diff])
    p.add_argument("--out", default=None, help="write the result JSON here")
    return parser


def main(argv: list[str] | None = None) -> int:
    args = build_parser().parse_args(argv)
    command = COMMANDS[args.command]
    try:
        if command.runs_pr_code:
            refuse_tokens(os.environ)
        return command.run(args)
    except TokenRefusedError as exc:
        emit.error(exc)
        return EXIT_REFUSED
    except _EXPECTED_ERRORS as exc:
        emit.error(f"{type(exc).__name__}: {exc}")
        return EXIT_FAILED


if __name__ == "__main__":
    sys.exit(main())
