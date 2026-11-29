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
environment. Only ``gates``, ``approved-sha`` and ``path-guard --lookup`` read GitHub (and may
hold a token); they never run PR code. ``gates`` asks GitHub for every input it cannot trust
the record to state: the owner's override comment, each ruling comment (separately) and the
live issue body's framing lint. All untrusted text is escaped by ``emit`` before printing.
"""

from __future__ import annotations

import argparse
import contextlib
import http.client
import json
import os
import re
import subprocess
import sys
import tempfile
from collections.abc import Callable, Mapping
from dataclasses import dataclass
from functools import cached_property
from pathlib import Path
from typing import Any, NoReturn

import yaml  # type: ignore[import-untyped]  # no types-PyYAML in the ci env

from scripts.acceptance_gate import (
    approved_sha,
    assertion_check,
    comment,
    config,
    emit,
    framing_lint,
    gates,
    ghcli,
    github_api,
    gitutil,
    glue_lint,
    literals,
    path_guard,
    record,
    record_first,
    red_at_base,
    rows_match,
)
from scripts.acceptance_gate.gherkin_rows import SpecError, find_scenario, scenarios_in
from scripts.acceptance_gate.github_api import GitHubClient
from scripts.acceptance_gate.runner import worktree

EXIT_OK, EXIT_FAILED, EXIT_REFUSED, EXIT_DEFERRED = 0, 1, 3, 4
# Anything with TOKEN in its name (GH_TOKEN, GITHUB_TOKEN, *_ENTERPRISE_TOKEN,
# ACTIONS_ID_TOKEN_REQUEST_TOKEN, ACTIONS_RUNTIME_TOKEN ...) plus these name prefixes, which also
# carry the runner's OIDC and cache endpoints.
_CREDENTIAL_PREFIXES = ("ACTIONS_ID_TOKEN_REQUEST_", "ACTIONS_RUNTIME_")
_MAX_GLUE_BYTES = 4 * glue_lint.MAX_SOURCE_CHARS
_EXPECTED_ERRORS = (
    RuntimeError,
    ValueError,
    OSError,
    LookupError,
    subprocess.SubprocessError,
    http.client.HTTPException,
)


def token_names(environ: Mapping[str, str]) -> list[str]:
    """Names of environment variables that look like credentials (sorted, values never read)."""
    return sorted(
        name
        for name in environ
        if "TOKEN" in name.upper() or name.upper().startswith(_CREDENTIAL_PREFIXES)
    )


class TokenRefusedError(RuntimeError):
    """A command that runs PR code was started with a credential in its environment."""


def refuse_tokens(environ: Mapping[str, str]) -> None:
    present = token_names(environ)
    if present:
        verb = "is" if len(present) == 1 else "are"
        raise TokenRefusedError(
            f"refusing to run PR code: {', '.join(present)} {verb} set in the environment"
        )


_ROOTS: list[str] = []  # absolute roots stripped from every message (repo-relative output)
_RECORD_SUFFIXES = (".yaml", ".yml")
_REGULAR_MODES = frozenset({"100644", "100755"})


def _hide(text: object) -> str:
    """Make paths repo-relative: untrusted output never shows the runner's directory layout."""
    out = str(text)
    for root in sorted(_ROOTS, key=len, reverse=True):
        out = out.replace(root + "/", "").replace(root, ".")
    return out


def _error(text: object) -> None:
    emit.error(_hide(text))


def _notice(text: object) -> None:
    emit.notice(_hide(text))


def _warning(text: object, *, file: str | None = None, line: int | None = None) -> None:
    emit.warning(_hide(text), file=file, line=line)


def _line(text: object) -> None:
    emit.line(_hide(text))


@dataclass(frozen=True)
class Context:
    repo: Path
    cfg: config.Config
    base: str
    changed: list[str]
    merge_base: str

    @property
    def record_paths(self) -> list[str]:
        """Changed record files that exist; a record anywhere else under derivations/ is refused."""
        present = [p for p in self.changed if (self.repo / p).is_file()]
        stray = sorted(
            p
            for p in present
            if self.cfg.is_derivation(p)
            and p.lower().endswith(_RECORD_SUFFIXES)
            and not self.cfg.is_record(p)
        )
        if stray:
            raise ValueError(
                f"{', '.join(stray)}: a record must be {self.cfg.derivations_dir}/<name>.yaml "
                "(no subdirectory, no .yml)"
            )
        return sorted(p for p in present if self.cfg.is_record(p))

    def _load(self, rel: str) -> record.Record:
        return record.load_record(self.repo / rel, self.cfg.adapter.row_id_pattern)

    def _unchanged_record_paths(self) -> list[str]:
        out = gitutil.git(
            self.repo, "ls-tree", "-r", "-z", "--name-only", "HEAD", "--", self.cfg.derivations_dir
        )
        changed = set(self.changed)
        names = (n for n in out.split("\0") if n)
        return sorted(p for p in names if self.cfg.is_record(p) and p not in changed)

    @cached_property
    def loaded(self) -> tuple[list[record.Record], list[record.Record]]:
        """(changed records, unchanged base records); one row id belongs to one record only."""
        changed = [self._load(p) for p in self.record_paths]
        others = [self._load(p) for p in self._unchanged_record_paths()]
        seen: set[str] = set()
        issues: set[int] = set()
        for rec in (*changed, *others):
            if rec.issue in issues:
                raise ValueError(f"issue {rec.issue} is claimed by more than one record")
            issues.add(rec.issue)
            for row in rec.rows:
                if row.row_id in seen:
                    raise ValueError(f"row id {row.row_id} is declared by more than one record")
                seen.add(row.row_id)
        # pytest's -k matches by case-insensitive substring, so a row id contained in another
        # would select both rows' tests and make each of them unrunnable.
        lowered = sorted((r.lower(), r) for r in seen)
        for low, row_id in lowered:
            for other_low, other in lowered:
                if other != row_id and low in other_low:
                    raise ValueError(
                        f"row id {row_id} is contained in row id {other}; "
                        "pytest -k would select both"
                    )
        return changed, others

    def records(self) -> list[record.Record]:
        return list(self.loaded[0])

    def all_rows(self) -> list[record.Row]:
        """Every row of every record, changed or not."""
        return [row for rec in (*self.loaded[0], *self.loaded[1]) for row in rec.rows]

    def indexed_rows(self) -> list[tuple[int, record.Row]]:
        """(issue, row) for every row of the changed records, in path order."""
        return [(rec.issue, row) for rec in self.records() for row in rec.rows]

    def _base_record(self, rel: str) -> record.Record | None:
        """The record as it was at the merge-base; None when new or not a plain valid blob."""
        if gitutil.blob_mode(self.repo, self.merge_base, rel) not in _REGULAR_MODES:
            return None
        text = gitutil.show(self.repo, self.merge_base, rel)
        if text is None or len(text.encode("utf-8")) > record.MAX_BYTES:
            return None
        with tempfile.TemporaryDirectory() as tmp:
            path = Path(tmp) / "base.yaml"
            path.write_text(text, encoding="utf-8")
            try:
                return record.load_record(path, self.cfg.adapter.row_id_pattern)
            except record.RecordError:
                return None

    def selected_rows(self) -> tuple[list[tuple[int, record.Row]], list[str]]:
        """Rows that are NEW or CHANGED against the base copy of their record, plus skip notes.

        This is the red-at-base selection: an existing row was already red at an earlier base,
        so only a new or edited row owes a fresh red-at-base proof. Rows are compared as
        canonical YAML text, so 1, true and 1.0 are different values.
        """
        chosen: list[tuple[int, record.Row]] = []
        skipped: list[str] = []
        for rec in self.records():
            base = self._base_record(rec.path.relative_to(self.repo).as_posix())
            same = base is not None and base.issue == rec.issue
            known = (
                {row.row_id: _canonical(row.raw) for row in base.rows}
                if base is not None and same
                else {}
            )
            for row in rec.rows:
                if known.get(row.row_id) == _canonical(row.raw):
                    skipped.append(
                        f"{row.row_id}: unchanged since the base copy of its record; skipped"
                    )
                else:
                    chosen.append((rec.issue, row))
        return chosen, skipped

    @property
    def specs_changed(self) -> bool:
        """Any spec file touched, deleted ones included."""
        return any(self.cfg.is_spec(p) for p in self.changed)

    @property
    def glue_changed(self) -> bool:
        return any(self.cfg.is_glue(p) for p in self.changed)

    def _rows_in_changed_specs(self) -> set[str] | None:
        """Row ids of the scenarios in the changed spec files that still exist; None if one of
        them cannot be parsed (the caller then re-runs everything)."""
        ids: set[str] = set()
        for rel in self.changed:
            path = self.repo / rel
            if not (self.cfg.is_spec(rel) and path.is_file()) or path.is_symlink():
                continue
            try:
                ids |= {s.row_id for s in scenarios_in(path, self.cfg.adapter.scenario_name)}
            except SpecError:
                return None
        return ids

    def assertion_rows(self) -> tuple[list[tuple[int, record.Row]], list[str]]:
        """New or changed rows, plus rows an edit elsewhere could have broken.

        An unchanged record row is re-run when its scenario sits in a changed spec file, and
        every row is re-run when a glue file changed (which scenarios use which glue is not
        mapped; all rows is the safe superset).
        """
        chosen, skipped = self.selected_rows()
        if not (self.specs_changed or self.glue_changed):
            return chosen, skipped
        in_specs = None if self.glue_changed else self._rows_in_changed_specs()
        have = {row.row_id for _issue, row in chosen}
        extra = [
            (rec.issue, row)
            for rec in (*self.loaded[0], *self.loaded[1])
            for row in rec.rows
            if row.row_id not in have and (in_specs is None or row.row_id in in_specs)
        ]
        rerun = {row.row_id for _issue, row in extra}
        notes = [n for n in skipped if n.split(":", 1)[0] not in rerun]
        return [*chosen, *extra], notes

    def rows(self) -> list[record.Row]:
        return [row for _issue, row in self.indexed_rows()]


def _canonical(raw: object) -> object:
    """Type-exact text form of a row: unlike ``==``, it keeps 1, true and 1.0 apart.

    A row that cannot be dumped yields a fresh sentinel that equals nothing, so it counts as
    CHANGED (fail closed: it is re-checked rather than skipped).
    """
    try:
        return yaml.safe_dump(raw, sort_keys=True)
    except Exception:  # noqa: BLE001 - any failure must fail closed (row re-checked)
        return object()


def _load_config(args: argparse.Namespace) -> config.Config:
    return config.load(
        Path(args.repo).resolve(), ref=args.config_ref or args.base, bootstrap=args.bootstrap
    )


def _context(args: argparse.Namespace) -> Context:
    repo = Path(args.repo).resolve()
    cfg = _load_config(args)
    changed = gitutil.changed_paths(repo, args.base)
    merge_base, problem = red_at_base.merge_base(repo, args.base)
    if problem:
        raise ValueError(problem)
    return Context(repo, cfg, args.base, changed, merge_base)


def _report(errors: list[str], ok: str) -> int:
    for error in errors:
        _error(error)
    if not errors:
        _line(ok)
    return EXIT_FAILED if errors else EXIT_OK


def _write_json(out: str | None, payload: dict[str, Any]) -> None:
    if out:
        Path(out).write_text(emit.dumps(payload) + "\n", encoding="utf-8")


def cmd_validate_record(args: argparse.Namespace) -> int:
    if args.paths:
        cfg, paths = _load_config(args), [Path(p) for p in args.paths]
    else:  # no paths given: the records this PR changes
        ctx = _context(args)
        cfg, paths = ctx.cfg, [ctx.repo / p for p in ctx.record_paths]
    errors = []
    for path in paths:
        try:
            record.load_record(path, cfg.adapter.row_id_pattern)
        except record.RecordError as exc:
            errors.append(str(exc))
    return _report(errors, f"{len(paths)} record(s) valid")


def cmd_framing_lint(args: argparse.Namespace) -> int:
    verdict = framing_lint.report(Path(args.body).read_text(encoding="utf-8"))
    print(emit.dumps(verdict))
    return EXIT_OK if verdict["framing_lint"] == "pass" else EXIT_FAILED


def cmd_rows_match(args: argparse.Namespace) -> int:
    ctx = _context(args)
    # A spec edit can break a row whose record did not change (a new Then value, a deleted or
    # renamed scenario), so then every record row is checked, not only the changed records.
    checked = [*ctx.loaded[0], *ctx.loaded[1]] if ctx.specs_changed else ctx.records()
    errors = rows_match.check(ctx.repo, ctx.cfg, checked)
    specs = [p for p in ctx.changed if ctx.cfg.is_spec(p) and (ctx.repo / p).is_file()]
    known = {row.row_id for row in ctx.all_rows()}
    errors += rows_match.uncovered_scenarios(ctx.repo, ctx.cfg, specs, known)
    return _report(errors, "rows match their derivation records")


def _read_glue(repo: Path, rel: str) -> tuple[str, str]:
    """(source, "") or ("", error). A symlink is never followed; the size is capped."""
    path = repo / rel
    if path.is_symlink():
        return "", f"{rel} is a symlink; glue files must be regular"
    if path.stat().st_size > _MAX_GLUE_BYTES:
        return "", f"{rel} is larger than {_MAX_GLUE_BYTES} bytes"
    return path.read_text(encoding="utf-8"), ""


def cmd_glue_lint(args: argparse.Namespace) -> int:
    ctx = _context(args)
    # Every row's expected values, changed record or not: glue must not freeze any of them.
    expected = {literals.key_of(v) for row in ctx.all_rows() for v in row.expected}
    glue = sorted(
        p
        for p in ctx.changed
        if ctx.cfg.is_glue(p) and ((ctx.repo / p).is_symlink() or (ctx.repo / p).is_file())
    )
    errors: list[str] = []
    for rel in glue:
        source, problem = _read_glue(ctx.repo, rel)
        if problem:
            errors.append(problem)
            continue
        errors += [
            f"{f.path}:{f.line}: {f.rule}: {f.detail}"
            for f in glue_lint.literal_findings(rel, source, expected)
        ]
        for warning in glue_lint.formula_warnings(rel, source):
            _warning(
                f"advisory {warning.rule}: {warning.detail}", file=warning.path, line=warning.line
            )
    return _report(errors, f"glue lint passed on {len(glue)} file(s)")


def cmd_record_first(args: argparse.Namespace) -> int:
    ctx = _context(args)
    errors = record_first.check(ctx.repo, ctx.cfg, base=ctx.base, record_paths=ctx.record_paths)
    return _report(errors, "derivation records were committed first and are unchanged")


_SLUG = re.compile(r"[\w.-]+/[\w.-]+", re.ASCII)


def _slug(args: argparse.Namespace) -> str:
    slug = args.repo_slug or ghcli.repo_slug()
    if not _SLUG.fullmatch(slug):
        raise ValueError(f"repository slug {slug!r} is not owner/name")
    return slug


def _has_status(args: argparse.Namespace) -> Callable[[str], bool]:
    if not args.status_creator:
        raise ValueError("at least one --status-creator is required")
    return approved_sha.github_has_status(
        _slug(args), allowed_creators=frozenset(args.status_creator)
    )


def cmd_path_guard(args: argparse.Namespace) -> int:
    ctx = _context(args)
    approved = args.approved_sha or None
    if approved is None and args.lookup:
        commits = gitutil.commits_since(ctx.repo, ctx.base)
        approved = approved_sha.first_approved(commits, _has_status(args))
    _line(f"approved SHA: {approved or 'none yet'}")
    errors = path_guard.check(
        ctx.repo,
        ctx.cfg,
        base=ctx.base,
        head_ref=args.head_ref,
        head_is_same_repo=args.head_is_same_repo,
        base_ref=args.base_branch,
        approved_sha=approved,
    )
    return _report(errors, "acceptance files unchanged since the approved SHA")


_KINDS_KEY = re.compile(r"([0-9]+):(\S+)", re.ASCII)


def _read_kinds(path: str | None) -> dict[tuple[int, str], str]:
    """The red-at-base JSON's ``kinds`` as {(issue, row_id): kind}; strict, no guessing."""
    if not path:
        return {}
    data = json.loads(Path(path).read_text(encoding="utf-8"))
    kinds = data.get("kinds") if isinstance(data, dict) else None
    if not isinstance(kinds, dict):
        raise ValueError("red-at-base JSON has no 'kinds' mapping")
    out: dict[tuple[int, str], str] = {}
    for key, kind in kinds.items():
        match = _KINDS_KEY.fullmatch(key) if isinstance(key, str) else None
        if match is None or not isinstance(kind, str):
            raise ValueError(f"red-at-base kinds key {key!r} is not '<issue>:<row id>'")
        out[(int(match[1]), match[2])] = kind
    return out


def cmd_comment(args: argparse.Namespace) -> int:
    ctx = _context(args)
    if not ctx.cfg.per_row_comment:
        _line("per-row comment is off in .acceptance.yml")
        return EXIT_OK
    kinds = _read_kinds(args.red_at_base)
    records = ctx.records()
    if not records:
        _line("no derivation records changed; no comment")
        return EXIT_OK
    Path(args.out).write_text(comment.body(records, kinds), encoding="utf-8")
    _line(f"comment body written for {len(records)} record(s)")
    return EXIT_OK


def cmd_assertion_check(args: argparse.Namespace) -> int:
    ctx = _context(args)
    chosen, notes = ctx.assertion_rows()
    rows = [row for _issue, row in chosen]
    errors: list[str] = []
    deferred: list[str] = []
    if rows:
        with tempfile.TemporaryDirectory() as tmp, worktree(ctx.repo, "HEAD", Path(tmp)) as work:
            _ROOTS.extend({str(work), str(work.resolve())})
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
        _notice(note)
    for row_id in deferred:
        _warning(
            f"{row_id}: assertion check deferred; the gate must re-run it after the fix merges"
        )
    if errors or deferred:
        for error in errors:
            _error(error)
        return EXIT_FAILED if errors else EXIT_DEFERRED
    _line(f"every expected value of {len(rows)} row(s) is asserted")
    return EXIT_OK


def cmd_red_at_base(args: argparse.Namespace) -> int:
    ctx = _context(args)
    chosen, notes = ctx.selected_rows()
    with tempfile.TemporaryDirectory() as tmp:
        errors, runs = red_at_base.check(
            ctx.repo,
            ctx.cfg,
            base_ref=ctx.base,
            rows=[row for _issue, row in chosen],
            scratch=Path(tmp),
        )
    for note in notes:
        _notice(note)
    for run in runs:
        _line(f"{run.row_id}: {run.kind}")
    code = _report(errors, f"{len(runs)} row(s) fail on their assertion at base")
    if args.out:
        issue_of = {row.row_id: issue for issue, row in chosen}
        _write_json(
            args.out,
            {
                "errors": sorted(errors),
                "kinds": {f"{issue_of[r.row_id]}:{r.row_id}": r.kind for r in runs},
                "merge_base": ctx.merge_base,
                "notes": sorted(notes),
                "ok": not errors,
            },
        )
    return code


@dataclass(frozen=True)
class Command:
    run: Callable[[argparse.Namespace], int]
    runs_pr_code: bool  # required: a new command must say whether it runs PR code


def cmd_approved_sha(args: argparse.Namespace) -> int:
    cfg = _load_config(args)
    has_status = _has_status(args)
    existing = approved_sha.first_approved(
        gitutil.commits_since(Path(args.repo).resolve(), args.base), has_status
    )
    if args.action == "find":
        if existing:
            _line(existing)
        return EXIT_OK
    if not (args.sha and args.state and args.reviewer and args.head_ref):
        return _report(["record needs --sha, --state, --reviewer and --head-ref"], "")
    decision, why = approved_sha.should_record(
        state=args.state,
        reviewer=args.reviewer,
        owner=cfg.owner,
        head_ref=args.head_ref,
        accept_prefix=cfg.accept_prefix,
        existing=existing,
    )
    _line(why)
    if decision:
        approved_sha.post_status(_slug(args), args.sha)
    return EXIT_OK


def _override_url(rec: record.Record) -> str | None:
    override = rec.gates.get("override")
    url = override.get("comment_url") if isinstance(override, dict) else None
    return url if isinstance(url, str) else None


def _gate_errors(
    ctx: Context,
    client: GitHubClient,
    rec: record.Record,
    *,
    slug: str,
    integration_ref: str,
    pr: int | None,
) -> list[str]:
    """Every gates.evaluate input is computed here on its own; none stands in for another.

    ``rec.issue`` is PR-editable, so it is trusted only once the issue it names is a real issue
    written by the owner. Until then the override, the rulings and the live lint all fail closed.
    A comment must sit on this PR (``--pr``) or on ``rec.issue``.
    """
    numbers = frozenset({rec.issue, *([pr] if pr else [])})
    owner_login, owner_id = ctx.cfg.owner, ctx.cfg.owner_id
    issue = github_api.verify_owner_issue(
        client, slug, rec.issue, owner_login=owner_login, owner_id=owner_id
    )
    errors: list[str] = []
    if not issue.verdict.ok:
        _warning(f"issue #{rec.issue}: issue not verified: {issue.verdict.reason}")
        errors.append(f"issue {rec.issue} not authored by the owner")

    def verified(url: str, what: str) -> bool:
        """One comment URL, looked up and judged on its own; a refusal is reported."""
        if not issue.verdict.ok:
            return False
        verdict = github_api.verify_owner_comment(
            client,
            url,
            repo_slug=slug,
            numbers=numbers,
            owner_login=owner_login,
            owner_id=owner_id,
        )
        if not verdict.ok:
            _warning(f"issue #{rec.issue}: {what} not verified: {verdict.reason}")
        return verdict.ok

    lint = (
        [f"{f.rule} (line {f.line}): {f.text}" for f in framing_lint.lint(issue.body)]
        if issue.body is not None
        else None
    )
    override_url = _override_url(rec)
    override_ok = override_url is not None and verified(override_url, "override comment")
    ruling_results = [
        verified(row.raw["dispute"]["issue_comment_url"], f"ruling comment for {row.row_id}")
        for row in rec.rows
        if row.dispute_status == "ruled"
    ]
    return errors + gates.evaluate(
        rec,
        config_sha_known=gates.config_sha_known(ctx.repo, rec.config_sha, integration_ref),
        override_verified=override_ok,
        dispute_ruling_verified=bool(ruling_results) and all(ruling_results),
        live_lint_errors=lint,
    )


def cmd_gates(args: argparse.Namespace) -> int:
    ctx = _context(args)
    records = ctx.records()
    errors: list[str] = []
    if not records:  # nothing to verify: no slug, no client, no network
        return _report(errors, "record gates passed for 0 record(s)")
    slug = _slug(args)
    client = args.github or github_api.client_from_env()
    integration_ref = args.integration_ref or f"refs/remotes/origin/{ctx.cfg.integration_branch}"
    for rec in records:
        errors += _gate_errors(
            ctx, client, rec, slug=slug, integration_ref=integration_ref, pr=args.pr
        )
    return _report(errors, f"record gates passed for {len(records)} record(s)")


COMMANDS: dict[str, Command] = {
    "gates": Command(cmd_gates, runs_pr_code=False),
    "approved-sha": Command(cmd_approved_sha, runs_pr_code=False),
    "validate-record": Command(cmd_validate_record, runs_pr_code=False),
    "rows-match": Command(cmd_rows_match, runs_pr_code=False),
    "glue-lint": Command(cmd_glue_lint, runs_pr_code=False),
    "record-first": Command(cmd_record_first, runs_pr_code=False),
    "path-guard": Command(cmd_path_guard, runs_pr_code=False),
    "comment": Command(cmd_comment, runs_pr_code=False),
    "framing-lint": Command(cmd_framing_lint, runs_pr_code=False),
    "assertion-check": Command(cmd_assertion_check, runs_pr_code=True),
    "red-at-base": Command(cmd_red_at_base, runs_pr_code=True),
}

_REF_PREFIXES = ("refs/remotes/", "refs/heads/")


def _full_ref(value: str) -> str:
    """A branch ref only: refs/pull/* and refs/tags/* are PR- or tag-controlled."""
    if not any(value.startswith(p) and len(value) > len(p) for p in _REF_PREFIXES):
        raise argparse.ArgumentTypeError(
            f"{value!r} is not a branch ref (use refs/remotes/... or refs/heads/..., "
            "e.g. refs/remotes/origin/development)"
        )
    return value


class _Parser(argparse.ArgumentParser):
    """Usage errors print through emit, so an argument value cannot open a workflow command."""

    def error(self, message: str) -> NoReturn:
        emit.error(f"{self.prog}: {message}")
        raise SystemExit(2)


def build_parser() -> argparse.ArgumentParser:
    diff = _Parser(add_help=False)
    diff.add_argument("--repo", default=".", help="repository root (default: .)")
    diff.add_argument("--base", required=True, type=_full_ref, help="PR base, as a full ref")
    diff.add_argument("--config-ref", default=None, type=_full_ref, help="default: --base")
    diff.add_argument(
        "--bootstrap",
        action="store_true",
        help="use the work-tree .acceptance.yml when the base has none (the config PR only)",
    )
    github = _Parser(add_help=False)
    github.add_argument("--repo-slug", default=None, help="owner/name (default: GITHUB_REPOSITORY)")
    github.add_argument(
        "--status-creator",
        action="append",
        default=[],
        help="login allowed to have set the acceptance-approved-sha status (repeatable)",
    )
    parser = _Parser(prog="python -m scripts.acceptance_gate", description=__doc__)
    sub = parser.add_subparsers(dest="command", required=True)

    p = sub.add_parser("validate-record", parents=[diff], help="validate derivation records")
    p.add_argument("paths", nargs="*", help="default: the records this PR changes")
    p = sub.add_parser("framing-lint", help="lint an issue body's ## Behaviour section")
    p.add_argument("--body", required=True, help="file holding the issue body")
    for name in ("rows-match", "glue-lint", "record-first"):
        sub.add_parser(name, parents=[diff])
    p = sub.add_parser("path-guard", parents=[diff, github])
    p.add_argument("--head-ref", required=True, help="the PR head branch name")
    p.add_argument("--base-branch", required=True, help="the PR base branch NAME, e.g. development")
    p.add_argument(
        "--head-is-same-repo", action="store_true", help="the PR head is in this repository"
    )
    sha = p.add_mutually_exclusive_group()
    sha.add_argument("--approved-sha", default=None, help="the first-approved commit (40-hex)")
    sha.add_argument(
        "--lookup", action="store_true", help="find the approved commit through GitHub statuses"
    )
    p = sub.add_parser("gates", parents=[diff, github], help="record gates, verified via GitHub")
    p.add_argument(
        "--integration-ref", default=None, type=_full_ref, help="default: origin/<branch>"
    )
    p.add_argument("--pr", type=int, default=None, help="this PR's number (override/ruling home)")
    p = sub.add_parser("approved-sha", parents=[diff, github])
    p.add_argument("action", choices=["find", "record"])
    for flag in ("--sha", "--state", "--reviewer", "--head-ref"):
        p.add_argument(flag, default=None)
    p = sub.add_parser("comment", parents=[diff])
    p.add_argument("--red-at-base", default=None, help="the JSON written by red-at-base --out")
    p.add_argument("--out", required=True, help="write the comment body here")
    p = sub.add_parser("assertion-check", parents=[diff])
    p.add_argument("--out", default=None, help="write the result JSON here")
    p = sub.add_parser("red-at-base", parents=[diff])
    p.add_argument("--out", default=None, help="write the result JSON here")
    return parser


def main(argv: list[str] | None = None, *, github: GitHubClient | None = None) -> int:
    """Run one subcommand. *github* injects the GitHub client (tests); default: from the env."""
    args = build_parser().parse_args(argv)
    args.github = github
    command = COMMANDS[args.command]
    repo = getattr(args, "repo", None)
    _ROOTS[:] = [str(Path(repo).resolve()), str(Path(repo))] if repo else []
    out = getattr(args, "out", None)
    try:
        if out:  # never leave a stale result from an earlier run where a gate could read it
            Path(out).unlink(missing_ok=True)
        if command.runs_pr_code:
            refuse_tokens(os.environ)
        return command.run(args)
    except TokenRefusedError as exc:
        return _failed(args, str(exc), EXIT_REFUSED)
    except _EXPECTED_ERRORS as exc:
        return _failed(args, f"{type(exc).__name__}: {exc}", EXIT_FAILED)


_JSON_OUT = frozenset({"assertion-check", "red-at-base"})


def _failed(args: argparse.Namespace, message: str, code: int) -> int:
    """Report one error line; where the command's --out is a result JSON, record the failure."""
    _error(message)
    if args.command in _JSON_OUT and args.out:
        failure = {"command": args.command, "errors": [_hide(message)], "ok": False}
        with contextlib.suppress(OSError):
            _write_json(args.out, failure)
    return code


if __name__ == "__main__":
    sys.exit(main())
