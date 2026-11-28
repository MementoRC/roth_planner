"""Run one row through the adapter and classify the result from its junit report.

Kinds: passed, assertion, skipped, missing_step, crash, error (collection/import/setup,
timeout, or a missing/malformed/oversized/mismatched report), not_collected. Red-at-base and
the assertion check accept only "assertion" as red; anything unreadable fails closed as "error".

The adapter command runs PR code, so it is hardened: argv list (no shell), its own process
group (killed whole, before the leader is reaped), output sent to unnamed temp files that
the parent reads back through the fds it opened (a path the child swaps for a symlink is
never followed) with only a tail kept, a file-size rlimit, a private per-run HOME/TMPDIR,
and a child environment built from an allowlist (no CI credentials or runner files).
This is not a sandbox: OS-level isolation is a separate decision (Task 17).

XML safety: defusedxml is not a dependency of the ci env, so the report is parsed with
xml.etree under a size cap, and any DOCTYPE/ENTITY declaration is refused before parsing
(junit from pytest never has one). Entity expansion is therefore never reached; modern
expat's amplification limits are only a second layer. The report must hold exactly one
testcase and it must name the row, so a report written for another row cannot pass.
"""

from __future__ import annotations

import contextlib
import logging
import os
import re
import resource
import shutil
import signal
import stat
import subprocess
import tempfile
import time
import uuid
from collections.abc import Iterator
from contextlib import contextmanager
from dataclasses import dataclass
from pathlib import Path
from typing import IO
from xml.etree import ElementTree

from scripts.acceptance_gate import gitutil
from scripts.acceptance_gate.config import Adapter

_LOG = logging.getLogger(__name__)
_TIMEOUT_SECONDS = 1800
_POLL_SECONDS = 0.02
MAX_JUNIT_BYTES = 5_000_000
MAX_OUTPUT_BYTES = 4000
# Largest single file the child may write (RLIMIT_FSIZE). It caps one file, not the total:
# a cap on total disk use is a Task 17 (isolation) decision.
_FSIZE_LIMIT = 256 * 1024 * 1024
# RLIMIT_NPROC is deliberately not set: it is per-user, so it would also throttle the parent
# and any parallel test workers.
_ID_CHARS = "A-Za-z0-9_.-"
_ROW_ID = re.compile(rf"[{_ID_CHARS}]+")
# Child environment allowlist: nothing else is inherited, so unknown CI variables (GITHUB_ENV,
# GITHUB_PATH, ACTIONS_*, RUNNER_*, SSH_AUTH_SOCK, *_KEY, *_PAT, ...) never reach PR code.
# HOME and TMPDIR are not passed through: each run gets fresh private ones.
_ENV_NAMES = frozenset(
    {
        "PATH",
        "LANG",
        "CI",
        # Cache locations only. Whether the child may share the parent's package cache or
        # must get a private one is a Task 17 (isolation) decision; until then they pass.
        "XDG_CACHE_HOME",
        "XDG_DATA_HOME",
        "PIXI_HOME",  # where pixi keeps its global state; without it pixi looks under HOME
        "PIXI_CACHE_DIR",  # pixi's package cache location
        # pixi/rattler fetch packages over TLS; these only name CA bundle locations.
        "SSL_CERT_FILE",
        "SSL_CERT_DIR",
    }
)
_ENV_PREFIXES = ("LC_",)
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


def _names_row(case: ElementTree.Element, row_id: str) -> bool:
    """True when the testcase is named for the row. This guards against accidents (a report
    for another row, a prefix such as D1 vs D1ab), not forgery: the child writes the junit.

    Two accepted forms, both case-sensitive on the row id as given:
    - the raw row id as a whole token of the name or classname (boundaries are any
      character outside [A-Za-z0-9_.-], so D1 matches neither D1.2 nor test_D1_2);
    - the pytest-bdd convention, which this repo's acceptance scenarios ("<ROWID>: ...")
      follow: the function is named test_<row id lower-cased>_<slug> (plus an optional
      _<n> de-duplication suffix), so the name is test_<lower id> or starts with it + "_".
    """
    name, classname = case.get("name") or "", case.get("classname") or ""
    raw = re.compile(rf"(?<![{_ID_CHARS}]){re.escape(row_id)}(?![{_ID_CHARS}])")
    if raw.search(name) or raw.search(classname):
        return True
    bdd = f"test_{row_id.lower()}"
    return name == bdd or name.startswith(f"{bdd}_")


def classify(junit_xml: str | None, returncode: int, row_id: str) -> tuple[str, str]:
    """Fail closed: a missing, oversized, hostile, malformed or mismatched report is an error."""
    if junit_xml is None:
        return "error", f"exit {returncode} and no junit report"
    cases = _parse(junit_xml)
    if cases is None:
        return "error", f"exit {returncode} and the junit report is malformed, hostile or too large"
    if not cases:
        if returncode == 5:
            return "not_collected", f"exit {returncode}, no test case ran"
        return "error", f"exit {returncode}, no test case ran"
    if len(cases) != 1 or not _names_row(cases[0], row_id):
        return "error", f"the junit report is not exactly one test case for row {row_id}"
    kind, detail = _case_kind(cases[0])
    if kind in ("passed", "skipped") and returncode != 0:
        return "error", f"report says {kind} but the command exited {returncode}"
    if kind in ("assertion", "missing_step", "crash") and returncode == 0:
        return "error", f"report says {kind} but the command exited 0"
    return kind, detail


def _child_env(home: Path, tmpdir: Path) -> dict[str, str]:
    """Only the allowlisted parent variables, plus a private HOME and TMPDIR."""
    env = {
        name: value
        for name, value in os.environ.items()
        if name in _ENV_NAMES or name.startswith(_ENV_PREFIXES)
    }
    env["HOME"] = str(home)
    env["TMPDIR"] = str(tmpdir)
    return env


def _tail(handle: IO[bytes]) -> str:
    """The last bytes of an open file: seek to the end and read at most half the cap."""
    half = MAX_OUTPUT_BYTES // 2
    handle.seek(0, os.SEEK_END)
    handle.seek(max(0, handle.tell() - half))
    return handle.read(half).decode("utf-8", errors="replace")


def _kill_group(pgid: int) -> None:
    """Only call while the group leader is still unreaped, so the pid cannot have been reused."""
    with contextlib.suppress(ProcessLookupError, PermissionError):
        os.killpg(pgid, signal.SIGKILL)


def _read_report(junit: Path) -> str | None:
    """The report bytes, or None unless junit is a regular file (a symlink is never followed)."""
    try:
        fd = os.open(junit, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK)
    except OSError:
        return None
    try:
        handle = os.fdopen(fd, "rb") if stat.S_ISREG(os.fstat(fd).st_mode) else None
    except OSError:
        handle = None
    if handle is None:
        os.close(fd)  # not adopted by a file object, so it is still ours to close
        return None
    with handle:
        return handle.read(MAX_JUNIT_BYTES + 1).decode("utf-8", errors="replace")


def _rmtree(path: Path) -> None:
    """Remove a directory tree even if the child chmod-ed parts of it read-only."""
    subdirs: list[Path] = []
    with contextlib.suppress(OSError):
        path.chmod(0o700)
    with contextlib.suppress(OSError), os.scandir(path) as entries:
        subdirs = [Path(e.path) for e in entries if e.is_dir(follow_symlinks=False)]
    for sub in subdirs:
        _rmtree(sub)
    shutil.rmtree(path, ignore_errors=True)


def _discard(path: Path) -> None:
    """Remove whatever the child left at path: a file, a symlink, or a real directory."""
    with contextlib.suppress(OSError):
        if path.is_dir() and not path.is_symlink():
            _rmtree(path)
        else:
            path.unlink(missing_ok=True)


def _limit_child() -> None:
    _soft, hard = resource.getrlimit(resource.RLIMIT_FSIZE)
    limit = _FSIZE_LIMIT if hard == resource.RLIM_INFINITY else min(_FSIZE_LIMIT, hard)
    resource.setrlimit(resource.RLIMIT_FSIZE, (limit, limit))


def _exited(proc: subprocess.Popen[bytes], timeout: float) -> bool:
    """Wait for the child to exit WITHOUT reaping it, so its pid (the group id) stays ours."""
    deadline = time.monotonic() + timeout
    while True:
        done = os.waitid(os.P_PID, proc.pid, os.WEXITED | os.WNOHANG | os.WNOWAIT)
        if done is not None:
            return True
        if time.monotonic() >= deadline:
            return False
        time.sleep(_POLL_SECONDS)


def _execute(
    argv: list[str],
    work: Path,
    streams: tuple[IO[bytes], IO[bytes]],
    env: dict[str, str],
    timeout: float,
) -> tuple[int | None, str]:
    """Run argv in its own process group; (returncode, "") or (None, reason) on timeout/launch error."""
    try:
        proc = subprocess.Popen(  # noqa: S603 - argv list built from the trusted config, no shell
            argv,
            cwd=work,
            env=env,
            stdin=subprocess.DEVNULL,
            stdout=streams[0],
            stderr=streams[1],
            start_new_session=True,
            preexec_fn=_limit_child,  # noqa: PLW1509 - only setrlimit, no locks or threads
        )
    except (OSError, ValueError, subprocess.SubprocessError) as exc:
        return None, f"could not start the adapter command: {exc}"
    exited = False
    problem = ""
    try:
        exited = _exited(proc, timeout)
    except OSError as exc:  # includes ChildProcessError from waitid
        problem = f"waiting for the adapter command failed: {exc}"
    finally:
        # Any exit path (timeout, KeyboardInterrupt, a failing waitid): the leader is still
        # unreaped here, so kill the group, then reap the leader.
        _kill_group(proc.pid)
        code = proc.wait()
    if problem:
        return None, problem
    if not exited:
        return None, f"timed out after {timeout}s"
    return code, ""


def _check_row_id(row_id: str) -> None:
    if not _ROW_ID.fullmatch(row_id) or row_id in (".", ".."):
        raise ValueError(f"row id {row_id!r} is not a safe file-name component")


def run_row(
    work: Path, adapter: Adapter, row_id: str, scratch: Path, timeout: float = _TIMEOUT_SECONDS
) -> RowRun:
    _check_row_id(row_id)
    junit = scratch / f"{row_id}-{uuid.uuid4().hex}.xml"
    run_dir = Path(
        tempfile.mkdtemp(prefix="acceptance-row-")
    )  # private (0700), unknown to the child
    try:
        home, tmpdir = run_dir / "home", run_dir / "tmp"
        home.mkdir()
        tmpdir.mkdir()
        with (
            tempfile.TemporaryFile(dir=run_dir) as out,
            tempfile.TemporaryFile(dir=run_dir) as err,
        ):
            code, problem = _execute(
                adapter.command(row_id, junit), work, (out, err), _child_env(home, tmpdir), timeout
            )
            tail = (_tail(out) + _tail(err))[-MAX_OUTPUT_BYTES:]
        if code is None:
            return RowRun(row_id, "error", problem, tail)
        kind, detail = classify(_read_report(junit), code, row_id)
        return RowRun(row_id, kind, detail, tail)
    finally:
        _rmtree(run_dir)
        _discard(junit)


def _share_pixi_env(repo: Path, work: Path) -> None:
    """Opt-in: link the checkout's pixi env when the lock files match.

    Off by default because the link gives PR code write access to the trusted env
    (.pth / sitecustomize persistence). Refused when the worktree already has a .pixi.
    """
    link = work / ".pixi"
    if link.exists() or link.is_symlink():
        raise RuntimeError("refusing to share the pixi env: the worktree already contains .pixi")
    env, lock, work_lock = repo / ".pixi", repo / "pixi.lock", work / "pixi.lock"
    if not (env.is_dir() and lock.is_file() and work_lock.is_file()):
        return
    if lock.read_bytes() == work_lock.read_bytes():
        link.symlink_to(env, target_is_directory=True)


def _remove_worktree(repo: Path, path: Path) -> None:
    link = path / ".pixi"
    try:
        if link.is_symlink():
            link.unlink()
    finally:  # even if the link cannot be removed, still remove and prune the worktree
        try:
            gitutil.git(repo, "worktree", "remove", "--force", str(path))
        except RuntimeError:
            shutil.rmtree(path, ignore_errors=True)
        with contextlib.suppress(RuntimeError):
            gitutil.git(repo, "worktree", "prune")
        if path.exists():
            _LOG.error("leftover worktree could not be removed: %s", path)
            raise RuntimeError(f"leftover worktree could not be removed: {path}")


@contextmanager
def worktree(repo: Path, ref: str, scratch: Path, *, share_pixi: bool = False) -> Iterator[Path]:
    """A detached temp worktree at the exact commit *ref* names; always removed and pruned."""
    sha = gitutil.rev_parse(repo, ref)
    if not gitutil.commit_exists(repo, sha):
        raise RuntimeError(f"commit {sha} is not present in the clone")
    parent = Path(tempfile.mkdtemp(dir=scratch))
    path = parent / "tree"
    try:
        gitutil.git(repo, "worktree", "add", "--detach", str(path), sha)
        try:
            if share_pixi:
                _share_pixi_env(repo, path)
            yield path
        finally:
            _remove_worktree(repo, path)
    finally:
        shutil.rmtree(parent, ignore_errors=True)
