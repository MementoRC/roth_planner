"""Run one row through the adapter and classify the result from its junit report.

Kinds: passed, assertion, skipped, missing_step, crash, error (collection/import/setup,
timeout, or a missing/malformed/oversized report), not_collected. Red-at-base and the
assertion check accept only "assertion" as red; anything unreadable fails closed as "error".

The adapter command runs PR code, so it is hardened: argv list (no shell), its own process
group (killed whole on timeout), output sent to files and only a tail kept, and a child
environment without CI credentials.

XML safety: defusedxml is not a dependency of the ci env, so the report is parsed with
xml.etree under a size cap, and any DOCTYPE/ENTITY declaration is refused before parsing
(junit from pytest never has one). Entity expansion is therefore never reached; modern
expat's amplification limits are only a second layer.
"""

from __future__ import annotations

import contextlib
import os
import re
import shutil
import signal
import subprocess
import tempfile
import uuid
from collections.abc import Iterator
from contextlib import contextmanager
from dataclasses import dataclass
from pathlib import Path
from xml.etree import ElementTree

from scripts.acceptance_gate import gitutil
from scripts.acceptance_gate.config import Adapter

_RANK = {"passed": 0, "assertion": 1, "skipped": 2, "missing_step": 3, "crash": 4, "error": 5}
_TIMEOUT_SECONDS = 1800
MAX_JUNIT_BYTES = 5_000_000
MAX_OUTPUT_BYTES = 4000
_SECRET_NAMES = frozenset(
    {
        "GITHUB_TOKEN",
        "GH_TOKEN",
        "ACTIONS_RUNTIME_TOKEN",
        "ACTIONS_ID_TOKEN_REQUEST_TOKEN",
        "ACTIONS_ID_TOKEN_REQUEST_URL",
    }
)
_SECRET_SUFFIX = re.compile(r"(_TOKEN|_SECRET|_PASSWORD|_PASSWD|_API_KEY)$")
_DOCTYPE = re.compile(r"<!\s*(DOCTYPE|ENTITY)", re.IGNORECASE)


@dataclass(frozen=True)
class RowRun:
    row_id: str
    kind: str
    detail: str
    output_tail: str = ""


def _summary(node: ElementTree.Element) -> str:
    return " ".join((node.get("message") or node.text or "").split())[:200]


def _case_kind(case: ElementTree.Element) -> tuple[str, str]:
    error = case.find("error")
    if error is not None:
        return "error", _summary(error)
    failure = case.find("failure")
    if failure is None:
        return ("skipped", "") if case.find("skipped") is not None else ("passed", "")
    message = failure.get("message") or ""
    if "StepDefinitionNotFoundError" in message + (failure.text or ""):
        return "missing_step", _summary(failure)
    if message.startswith(("AssertionError", "assert ")):
        return "assertion", _summary(failure)
    return "crash", _summary(failure)


def _parse(junit_xml: str) -> list[ElementTree.Element] | None:
    if len(junit_xml.encode("utf-8", errors="replace")) > MAX_JUNIT_BYTES or _DOCTYPE.search(
        junit_xml
    ):
        return None
    try:
        return list(ElementTree.fromstring(junit_xml).iter("testcase"))
    except ElementTree.ParseError:
        return None


def classify(junit_xml: str | None, returncode: int) -> tuple[str, str]:
    """Fail closed: a missing, oversized, hostile or malformed report is an error, never a pass."""
    if junit_xml is None:
        return "error", f"exit {returncode} and no junit report"
    cases = _parse(junit_xml)
    if cases is None:
        return "error", f"exit {returncode} and the junit report is malformed, hostile or too large"
    if not cases:
        if returncode == 5:
            return "not_collected", f"exit {returncode}, no test case ran"
        return "error", f"exit {returncode}, no test case ran"
    kind, detail = max(
        (_case_kind(c) for c in cases), key=lambda kind_detail: _RANK[kind_detail[0]]
    )
    if kind in ("passed", "skipped") and returncode != 0:
        return "error", f"report says {kind} but the command exited {returncode}"
    return kind, detail


def _child_env() -> dict[str, str]:
    """The parent environment minus CI credentials (names and common secret suffixes)."""
    return {
        name: value
        for name, value in os.environ.items()
        if name not in _SECRET_NAMES and not _SECRET_SUFFIX.search(name)
    }


def _tail(path: Path) -> str:
    half = MAX_OUTPUT_BYTES // 2
    with path.open("rb") as handle:
        handle.seek(0, os.SEEK_END)
        handle.seek(max(0, handle.tell() - half))
        return handle.read().decode("utf-8", errors="replace")


def _kill_group(pgid: int) -> None:
    with contextlib.suppress(ProcessLookupError, PermissionError):
        os.killpg(pgid, signal.SIGKILL)


def _read_report(junit: Path) -> str | None:
    if not junit.is_file():
        return None
    with junit.open("rb") as handle:
        return handle.read(MAX_JUNIT_BYTES + 1).decode("utf-8", errors="replace")


def _execute(
    argv: list[str], work: Path, out: Path, err: Path, timeout: float
) -> tuple[int | None, str]:
    """Run argv in its own process group; (returncode, "") or (None, reason) on timeout/launch error."""
    with out.open("wb") as out_file, err.open("wb") as err_file:
        try:
            proc = subprocess.Popen(  # noqa: S603 - argv list built from the trusted config, no shell
                argv,
                cwd=work,
                env=_child_env(),
                stdin=subprocess.DEVNULL,
                stdout=out_file,
                stderr=err_file,
                start_new_session=True,
            )
        except OSError as exc:
            return None, f"could not start the adapter command: {exc}"
        try:
            code = proc.wait(timeout=timeout)
        except subprocess.TimeoutExpired:
            _kill_group(proc.pid)
            proc.wait()
            return None, f"timed out after {timeout}s"
        _kill_group(proc.pid)  # reap any children the command left behind
        return code, ""


def run_row(
    work: Path, adapter: Adapter, row_id: str, scratch: Path, timeout: float = _TIMEOUT_SECONDS
) -> RowRun:
    token = uuid.uuid4().hex
    junit = scratch / f"{row_id}-{token}.xml"
    out, err = scratch / f"{row_id}-{token}.out.log", scratch / f"{row_id}-{token}.err.log"
    try:
        code, problem = _execute(adapter.command(row_id, junit), work, out, err, timeout)
        tail = (_tail(out) + _tail(err))[-MAX_OUTPUT_BYTES:]
        if code is None:
            return RowRun(row_id, "error", problem, tail)
        kind, detail = classify(_read_report(junit), code)
        return RowRun(row_id, kind, detail, tail)
    finally:
        for leftover in (out, err, junit):
            leftover.unlink(missing_ok=True)


def _share_pixi_env(repo: Path, work: Path) -> None:
    """Reuse the checkout's pixi env when the lock files match; otherwise pixi installs its own."""
    env, lock, work_lock = repo / ".pixi", repo / "pixi.lock", work / "pixi.lock"
    if not (env.is_dir() and lock.is_file() and work_lock.is_file()):
        return
    if lock.read_bytes() == work_lock.read_bytes():
        (work / ".pixi").symlink_to(env, target_is_directory=True)


def _remove_worktree(repo: Path, path: Path) -> None:
    link = path / ".pixi"
    if link.is_symlink():
        link.unlink()
    try:
        gitutil.git(repo, "worktree", "remove", "--force", str(path))
    except RuntimeError:
        shutil.rmtree(path, ignore_errors=True)
    with contextlib.suppress(RuntimeError):
        gitutil.git(repo, "worktree", "prune")


@contextmanager
def worktree(repo: Path, ref: str, scratch: Path) -> Iterator[Path]:
    """A detached temp worktree at the exact commit *ref* names; always removed and pruned."""
    sha = gitutil.rev_parse(repo, ref)
    if not gitutil.commit_exists(repo, sha):
        raise RuntimeError(f"commit {sha} is not present in the clone")
    parent = Path(tempfile.mkdtemp(dir=scratch))
    path = parent / "tree"
    try:
        gitutil.git(repo, "worktree", "add", "--detach", str(path), sha)
        try:
            _share_pixi_env(repo, path)
            yield path
        finally:
            _remove_worktree(repo, path)
    finally:
        shutil.rmtree(parent, ignore_errors=True)
