"""Assertion check (spec 2026-11-27 Sec 5, Resolved P): nudge each expected value in the
feature file of a disposable work tree and run the row; the row must fail on its assertion
for the nudge up or the nudge down.

The feature text is data only: values are located with the literal scanner, never evaluated.
Only a "red" run of kind "assertion" counts as a kill; "error" and "not_collected" never do.
Every expected value must be nudged at least once, so a value missing from the Then steps (or
an empty expected list) is an error. Each nudge is a single run: a flaky assertion could count
as a kill (no re-runs are made).

*work* must be a linked git worktree (its ``.git`` is a file), never the trusted checkout.
PR code runs between the writes, so every write (each nudge and the restore) goes to a temp
file in the same directory followed by ``os.replace`` (a symlink is replaced, never followed).
The directory is opened with O_NOFOLLOW, proven inside *work* through /proc/self/fd (Linux
only), and every operation is relative to that fd. The file's mode is kept, and the file is
re-checked before every nudge. The original bytes are read once, before any
PR code runs, and restored on every path.

A row that is already red on its assertion at head is *deferred* (``CheckResult.deferred``):
the fix is not merged yet, so nothing was checked. The gate MUST re-run this check after the
fix merges; a deferred result is not a pass.
"""

from __future__ import annotations

import contextlib
import os
import stat
import uuid
from collections.abc import Iterator
from decimal import InvalidOperation
from pathlib import Path
from typing import NamedTuple

from scripts.acceptance_gate import literals
from scripts.acceptance_gate.config import Adapter
from scripts.acceptance_gate.gherkin_rows import Scenario
from scripts.acceptance_gate.record import Row
from scripts.acceptance_gate.runner import run_row

_Nudge = tuple[literals.Key, str, list[str]]


class CheckResult(NamedTuple):
    errors: list[str]
    notes: list[str]
    deferred: bool = False  # red at head: nothing was checked; the gate must re-run it later


class UnsafeFeatureError(RuntimeError):
    """The feature file (or its directory) is no longer safe to write."""


def _nudges(feature_text: str, scenario: Scenario, expected: set[literals.Key]) -> Iterator[_Nudge]:
    lines = feature_text.split("\n")  # "\r" stays on its line, so CRLF files round-trip
    for step in scenario.section("then"):
        index = step.line - 1
        line = lines[index] if 0 <= index < len(lines) else ""
        offset = line.find(step.text)
        if offset < 0:
            raise ValueError(f"line {step.line}: the Then step text is not on that line")
        for lit in literals.find_literals(step.text):
            if lit.key not in expected:
                continue
            start, end = offset + lit.start, offset + lit.end
            variants = [
                "\n".join(
                    [
                        *lines[:index],
                        line[:start] + literals.nudge(lit, d) + line[end:],
                        *lines[index + 1 :],
                    ]
                )
                for d in (1, -1)
            ]
            yield lit.key, f"{lit.text} on line {step.line}", variants


def nudged_texts(
    feature_text: str, scenario: Scenario, expected: set[literals.Key]
) -> Iterator[tuple[str, list[str]]]:
    """Per expected literal in a Then step: (description, [text nudged up, text nudged down]).

    Raises ValueError when a step's text is not found on its reported line.
    """
    for _key, description, variants in _nudges(feature_text, scenario, expected):
        yield description, variants


def _dir_inside(work: Path, path: Path) -> bool:
    return path.parent.resolve().is_relative_to(work.resolve())


def _inside(work: Path, path: Path) -> bool:
    return not path.is_symlink() and _dir_inside(work, path)


def _read_original(feature: Path) -> tuple[bytes, int]:
    """The file's bytes and permission bits; a symlink is never followed."""
    try:
        fd = os.open(feature, os.O_RDONLY | os.O_NOFOLLOW)
    except OSError as exc:
        raise ValueError(f"{feature} cannot be read as a regular file: {exc}") from exc
    with os.fdopen(fd, "rb") as handle:
        return handle.read(), stat.S_IMODE(os.fstat(handle.fileno()).st_mode)


def _open_dir(work: Path, feature: Path) -> int:
    """An fd on the feature's directory, proven (through /proc, Linux) to be inside *work*."""
    try:
        fd = os.open(feature.parent, os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW)
    except OSError as exc:
        raise UnsafeFeatureError(f"{feature.parent} cannot be opened safely: {exc}") from exc
    if not Path(os.path.realpath(f"/proc/self/fd/{fd}")).is_relative_to(work.resolve()):
        os.close(fd)
        raise UnsafeFeatureError(f"{feature.parent} is outside the work tree")
    return fd


def _is_link(dir_fd: int, name: str) -> bool:
    try:
        return stat.S_ISLNK(os.stat(name, dir_fd=dir_fd, follow_symlinks=False).st_mode)
    except FileNotFoundError:
        return False


def _write(work: Path, feature: Path, data: bytes, mode: int, *, restoring: bool = False) -> None:
    """Replace the file atomically through a temp file, all relative to one directory fd.

    A symlink at the target is refused for a nudge, but replaced (not followed) on restore.
    The temp file gets *mode*, so the original permission bits survive.
    """
    dir_fd = _open_dir(work, feature)
    name = feature.name
    tmp = f".{name}.{uuid.uuid4().hex}.tmp"
    try:
        if not restoring and _is_link(dir_fd, name):
            raise UnsafeFeatureError(f"{feature} is no longer a plain file inside the work tree")
        fd = os.open(
            tmp, os.O_WRONLY | os.O_CREAT | os.O_EXCL | os.O_NOFOLLOW, 0o600, dir_fd=dir_fd
        )
        with os.fdopen(fd, "wb") as handle:
            os.fchmod(handle.fileno(), mode)
            handle.write(data)
        os.replace(tmp, name, src_dir_fd=dir_fd, dst_dir_fd=dir_fd)
    finally:
        with contextlib.suppress(FileNotFoundError):
            os.unlink(tmp, dir_fd=dir_fd)
        os.close(dir_fd)


def _kind(
    feature: Path, text: str, work: Path, mode: int, adapter: Adapter, row_id: str, scratch: Path
) -> str:
    _write(work, feature, text.encode("utf-8"), mode)
    return run_row(work, adapter, row_id, scratch).kind


def _survivor_message(row_id: str, description: str, kinds: list[str]) -> str:
    if set(kinds) == {"passed"}:
        return f"{row_id}: nudging {description} left the row green"
    return (
        f"{row_id}: nudging {description} did not turn the row red on its assertion "
        f"(up: {kinds[0]}, down: {kinds[1]})"
    )


def _plan(row: Row, scenario: Scenario, text: str) -> tuple[list[_Nudge], list[str]]:
    """(nudges, structural errors). Only literal parsing is guarded: nothing is run here."""
    if not row.expected:
        return [], [f"{row.row_id}: the row has no expected values"]
    try:
        by_key = {literals.key_of(v): v for v in row.expected}
        nudges = list(_nudges(text, scenario, set(by_key)))
    except (ValueError, InvalidOperation) as exc:
        return [], [f"{row.row_id}: cannot nudge the feature file: {exc}"]
    seen = {key for key, _, _ in nudges}
    missing = [
        f"{row.row_id}: expected value {value} not found in any Then step"
        for key, value in by_key.items()
        if key not in seen
    ]
    return nudges, missing


def _restore(
    work: Path, feature: Path, original: tuple[bytes, int], row_id: str, errors: list[str]
) -> None:
    if feature.is_symlink():
        errors.append(f"{row_id}: the feature file was replaced by a symlink while the row ran")
    try:
        _write(work, feature, *original, restoring=True)
    except (UnsafeFeatureError, OSError) as exc:
        errors.append(f"{row_id}: the feature file could not be restored: {exc}")


def check_row(
    work: Path, adapter: Adapter, row: Row, scenario: Scenario, scratch: Path
) -> CheckResult:
    """Check one row; *work* is a disposable linked worktree holding *scenario*'s file."""
    git = work / ".git"
    if git.is_symlink() or not git.is_file():
        raise ValueError(f"{work} is not a linked git worktree (its .git must be a plain file)")
    feature = scenario.path
    if not _inside(work, feature):
        raise ValueError(f"{feature} is outside the work tree {work} or is a symlink")
    original = _read_original(feature)
    try:
        text = original[0].decode("utf-8")
    except UnicodeDecodeError as exc:
        return CheckResult([f"{row.row_id}: the feature file is not valid UTF-8: {exc}"], [])
    nudges, errors = _plan(row, scenario, text)
    if errors:
        return CheckResult(errors, [])
    try:
        baseline = run_row(work, adapter, row.row_id, scratch)
        if baseline.kind == "assertion":
            note = f"{row.row_id}: red at head (fix not merged yet); assertion check deferred"
            return CheckResult(errors, [note], deferred=True)
        if baseline.kind != "passed":
            errors.append(f"{row.row_id}: at head the row is {baseline.kind}: {baseline.detail}")
            return CheckResult(errors, [])
        for _key, description, variants in nudges:
            kinds: list[str] = []
            for variant in variants:
                kinds.append(
                    _kind(feature, variant, work, original[1], adapter, row.row_id, scratch)
                )
                if kinds[-1] == "assertion":
                    break
            if kinds[-1] != "assertion":
                errors.append(_survivor_message(row.row_id, description, kinds))
    except UnsafeFeatureError as exc:
        errors.append(f"{row.row_id}: {exc}")
    finally:
        _restore(work, feature, original, row.row_id, errors)
    return CheckResult(errors, [])
