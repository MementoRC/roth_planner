"""Running one row through the adapter and classifying how it ended."""

from __future__ import annotations

import dataclasses
import json
import logging
import os
import re
import shutil
import subprocess
import sys
import time
from pathlib import Path
from typing import Any

import pytest

from scripts.acceptance_gate import gitutil, runner
from scripts.acceptance_gate.config import Adapter
from tests import acceptance_gate_helpers as h


def _case(body: str) -> str:
    return (
        '<testsuites><testsuite tests="1">'
        f'<testcase name="test_d1a_doubling">{body}</testcase></testsuite></testsuites>'
    )


def _classify(xml: str | None, code: int) -> tuple[str, str]:
    return runner.classify(xml, code, "D1a")


@pytest.mark.parametrize(
    ("xml", "code", "kind"),
    [
        (_case(""), 0, "passed"),
        (_case('<failure message="assert 42 == 52.0">E   assert</failure>'), 1, "assertion"),
        (_case('<failure message="AssertionError: (1, 2)">x</failure>'), 1, "assertion"),
        (
            _case(
                '<failure message="pytest_bdd.exceptions.StepDefinitionNotFoundError: nope">x</failure>'
            ),
            1,
            "missing_step",
        ),
        (_case('<error message="collection failure">ImportError</error>'), 2, "error"),
        (_case('<failure message="ZeroDivisionError: division by zero">x</failure>'), 1, "crash"),
        (_case('<skipped message="skip"/>'), 0, "skipped"),
        ('<testsuites><testsuite tests="0"/></testsuites>', 5, "not_collected"),
        ('<testsuites><testsuite tests="0"/></testsuites>', 1, "error"),
        (None, 2, "error"),
    ],
)
def test_classify(xml: str | None, code: int, kind: str) -> None:
    assert _classify(xml, code)[0] == kind


def test_run_row_on_the_demo_project(tmp_path: Path) -> None:
    work = h.write_files(tmp_path / "demo", h.demo_files())
    adapter = h.demo_config().adapter
    scratch = tmp_path / "scratch"
    scratch.mkdir()
    assert runner.run_row(work, adapter, "D1a", scratch).kind == "passed"
    assert runner.run_row(work, adapter, "D1b", scratch).kind == "missing_step"
    assert runner.run_row(work, adapter, "D1c", scratch).kind == "crash"
    assert runner.run_row(work, adapter, "D9z", scratch).kind == "not_collected"


def test_worktree_is_created_and_removed(tmp_path: Path) -> None:
    repo = h.init_repo(tmp_path / "repo")
    h.commit(repo, h.demo_files(), "base")
    scratch = tmp_path / "scratch"
    scratch.mkdir()
    with runner.worktree(repo, "HEAD", scratch) as work:
        assert (work / "demo.feature").is_file()
        kept = work
    assert not kept.exists()


# --- hardening: fail closed on junit ---------------------------------------


@pytest.mark.parametrize(
    "xml",
    [
        "",
        "<testsuites><testsuite>",
        "not xml at all",
        '<!DOCTYPE x [<!ENTITY a "aaaa">]><testsuites><testsuite><testcase name="t">&a;</testcase></testsuite></testsuites>',
    ],
)
def test_malformed_or_hostile_junit_is_an_error_not_a_pass(xml: str) -> None:
    assert _classify(xml, 0)[0] == "error"


_BILLION_LAUGHS = (
    '<!DOCTYPE lolz [<!ENTITY a "aaaaaaaaaa"><!ENTITY b "&a;&a;&a;&a;&a;&a;&a;&a;">]>'
    '<testsuites><testsuite><testcase name="test_d1a_doubling">&b;</testcase></testsuite></testsuites>'
)
_XXE = (
    '<!DOCTYPE x [<!ENTITY xxe SYSTEM "file:///etc/passwd">]>'
    '<testsuites><testsuite><testcase name="test_d1a_doubling">&xxe;</testcase></testsuite></testsuites>'
)


@pytest.mark.parametrize("payload", [_BILLION_LAUGHS, _XXE], ids=["billion_laughs", "xxe"])
def test_an_entity_payload_that_reaches_the_parser_is_an_error(
    payload: str, monkeypatch: pytest.MonkeyPatch
) -> None:
    # Disable the DOCTYPE pre-filter so defusedxml itself has to reject the payload.
    monkeypatch.setattr(runner, "_DOCTYPE", re.compile(r"(?!)"))
    assert _classify(payload, 0) == _classify("<testsuites><testsuite>", 0)


def test_a_valid_minimal_junit_report_still_classifies() -> None:
    assert _classify(_case(""), 0) == ("passed", "")


def test_the_runner_parses_with_defusedxml() -> None:
    assert runner.ElementTree.__name__.startswith("defusedxml")


def test_an_oversized_junit_report_is_an_error() -> None:
    padding = "x" * (runner.MAX_JUNIT_BYTES + 1)
    assert _classify(_case(f"<system-out>{padding}</system-out>"), 0)[0] == "error"


@pytest.mark.parametrize("kind_xml", [_case(""), _case('<skipped message="s"/>')])
def test_a_green_report_with_a_nonzero_exit_is_an_error(kind_xml: str) -> None:
    assert _classify(kind_xml, 3)[0] == "error"


def test_no_testcases_with_exit_zero_is_an_error() -> None:
    assert _classify("<testsuites><testsuite tests='0'/></testsuites>", 0)[0] == "error"


# --- hardening: process control --------------------------------------------


def _adapter(*code: str) -> Adapter:
    base = h.demo_config().adapter
    return dataclasses.replace(base, run=(sys.executable, "-c", *code), run_extra=())


def _alive(pid: int) -> bool:
    try:
        os.kill(pid, 0)
    except ProcessLookupError:
        return False
    return True


def test_timeout_kills_the_whole_process_group(tmp_path: Path) -> None:
    pid_file = tmp_path / "child.pid"
    code = (
        "import subprocess, sys, time\n"
        "p = subprocess.Popen([sys.executable, '-c', 'import time; time.sleep(60)'])\n"
        f"open({str(pid_file)!r}, 'w').write(str(p.pid))\n"
        "time.sleep(60)\n"
    )
    scratch = tmp_path / "scratch"
    scratch.mkdir()
    result = runner.run_row(tmp_path, _adapter(code), "D1a", scratch, timeout=2)
    assert result.kind == "error"
    assert "timed out" in result.detail
    grandchild = int(pid_file.read_text())
    for _ in range(50):
        if not _alive(grandchild):
            break
        time.sleep(0.1)
    assert not _alive(grandchild)


def test_output_is_bounded_and_not_unbounded_in_memory(tmp_path: Path) -> None:
    scratch = tmp_path / "scratch"
    scratch.mkdir()
    code = "import sys; sys.stdout.write('y' * 5_000_000); sys.stderr.write('z' * 5_000_000)"
    result = runner.run_row(tmp_path, _adapter(code), "D1a", scratch)
    assert result.kind == "error"
    assert len(result.output_tail) <= runner.MAX_OUTPUT_BYTES
    assert list(scratch.iterdir()) == []  # nothing (logs, junit) is left behind


def test_the_output_tail_is_the_end_of_the_output_not_the_start(tmp_path: Path) -> None:
    scratch = tmp_path / "scratch"
    scratch.mkdir()
    code = "import sys; sys.stderr.write('STARTMARK' + 'q' * 100_000 + 'ENDMARK')"
    result = runner.run_row(tmp_path, _adapter(code), "D1a", scratch)
    assert result.output_tail.endswith("ENDMARK")
    assert "STARTMARK" not in result.output_tail


_SECRETISH = (
    "XDG_CONFIG_HOME",
    "PIXI_UNLISTED",
    "GITHUB_ENV",
    "GITHUB_PATH",
    "GITHUB_OUTPUT",
    "GITHUB_STATE",
    "GITHUB_STEP_SUMMARY",
    "GITHUB_TOKEN",
    "GH_TOKEN",
    "ACTIONS_RUNTIME_TOKEN",
    "ACTIONS_CACHE_URL",
    "RUNNER_TEMP",
    "SSH_AUTH_SOCK",
    "FOO_KEY",
    "FOO_PAT",
    "FOO_CREDENTIALS",
    "FOO_PASSPHRASE",
    "MY_API_SECRET",
)
_KEPT = (
    "PATH",
    "LANG",
    "LC_ALL",
    "CI",
    "PIXI_HOME",
    "PIXI_CACHE_DIR",
    "XDG_CACHE_HOME",
    "XDG_DATA_HOME",
    "SSL_CERT_FILE",
)


def _child_env_names(tmp_path: Path) -> set[str]:
    seen = tmp_path / "env.json"
    code = f"import os, json\nopen({str(seen)!r}, 'w').write(json.dumps(sorted(os.environ)))\n"
    scratch = tmp_path / "scratch"
    scratch.mkdir()
    runner.run_row(tmp_path, _adapter(code), "D1a", scratch)
    return set(json.loads(seen.read_text()))


def test_the_child_env_is_an_allowlist_not_a_denylist(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    for name in (*_SECRETISH, *_KEPT, "UNLISTED_VAR"):
        monkeypatch.setenv(name, "value")
    names = _child_env_names(tmp_path)
    assert not names & set(_SECRETISH)
    assert "UNLISTED_VAR" not in names
    assert set(_KEPT) | {"HOME", "TMPDIR"} <= names


def test_the_child_gets_a_private_home_and_tmpdir(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    real_tmp = tmp_path / "realtmp"
    real_tmp.mkdir()
    monkeypatch.setenv("HOME", str(tmp_path / "realhome"))
    monkeypatch.setenv("TMPDIR", str(real_tmp))
    seen = tmp_path / "seen.json"
    code = (
        "import os, json\n"
        "h, t = os.environ['HOME'], os.environ['TMPDIR']\n"
        f"open({str(seen)!r}, 'w').write(json.dumps([h, t, os.path.isdir(h), os.path.isdir(t)]))\n"
    )
    scratch = tmp_path / "scratch"
    scratch.mkdir()
    runner.run_row(tmp_path, _adapter(code), "D1a", scratch)
    home, tmpdir, home_ok, tmp_ok = json.loads(seen.read_text())
    assert home != str(tmp_path / "realhome")
    assert tmpdir != str(real_tmp)
    assert home != tmpdir
    assert home_ok
    assert tmp_ok
    assert not Path(home).exists()  # the private per-run dir is removed afterwards
    assert not Path(home).is_relative_to(scratch)


def test_the_child_cannot_redirect_the_log_read_to_a_secret_file(tmp_path: Path) -> None:
    secret = tmp_path / "secret.txt"
    secret.write_text("TOPSECRET-VALUE", encoding="utf-8")
    code = (
        "import os, sys\n"
        "for fd in (1, 2):\n"
        # no braces here: the adapter formats every argv element with str.format
        "    p = os.readlink('/proc/self/fd/' + str(fd)).removesuffix(' (deleted)')\n"
        f"    for action in (lambda: os.unlink(p), lambda: os.symlink({str(secret)!r}, p)):\n"
        "        try:\n"
        "            action()\n"
        "        except OSError:\n"
        "            pass\n"
        "sys.stdout.write('visible-output')\n"
    )
    scratch = tmp_path / "scratch"
    scratch.mkdir()
    result = runner.run_row(tmp_path, _adapter(code), "D1a", scratch)
    assert "TOPSECRET-VALUE" not in result.output_tail
    assert "visible-output" in result.output_tail


class _RecordingFile:
    """A file proxy that records the size argument of every read()."""

    def __init__(self, real: Any, reads: list[int | None]) -> None:
        self._real = real
        self._reads = reads

    def __enter__(self) -> _RecordingFile:
        return self

    def __exit__(self, *exc: object) -> None:
        self._real.close()

    def read(self, size: int | None = -1) -> bytes:
        self._reads.append(size)
        return self._real.read(size)

    def __getattr__(self, name: str) -> Any:
        return getattr(self._real, name)


def test_the_tail_read_is_bounded(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    reads: list[int | None] = []
    real = runner.tempfile.TemporaryFile
    monkeypatch.setattr(
        runner.tempfile,
        "TemporaryFile",
        lambda *a, **k: _RecordingFile(real(*a, **k), reads),
    )
    scratch = tmp_path / "scratch"
    scratch.mkdir()
    code = "import sys; sys.stdout.write('y' * 300_000); sys.stderr.write('z' * 300_000)"
    runner.run_row(tmp_path, _adapter(code), "D1a", scratch)
    assert reads
    assert all(size is not None and 0 < size <= runner.MAX_OUTPUT_BYTES for size in reads), reads


def test_the_child_has_a_file_size_limit(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(runner, "_FSIZE_LIMIT", 1_000_000, raising=False)
    big = tmp_path / "big.bin"
    code = (
        f"try:\n    open({str(big)!r}, 'wb').write(b'x' * 5_000_000)\nexcept OSError:\n    pass\n"
    )
    scratch = tmp_path / "scratch"
    scratch.mkdir()
    runner.run_row(tmp_path, _adapter(code), "D1a", scratch)
    assert big.stat().st_size <= 1_000_000


def test_the_group_is_killed_before_the_leader_is_reaped(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    events: list[str] = []
    unreaped_at_kill: list[bool] = []
    waitid_flags: list[int] = []
    real_killpg = os.killpg
    real_waitid = os.waitid

    def spy_waitid(idtype: int, ident: int, options: int) -> Any:
        waitid_flags.append(options)
        return real_waitid(idtype, ident, options)

    def spy_killpg(pgid: int, sig: int) -> None:
        events.append("killpg")
        # still a zombie (reapable) at this point, so the pid cannot have been recycled
        probe = real_waitid(os.P_PID, pgid, os.WEXITED | os.WNOHANG | os.WNOWAIT)
        unreaped_at_kill.append(probe is not None)
        real_killpg(pgid, sig)

    class SpyPopen(subprocess.Popen):  # type: ignore[type-arg]
        def wait(self, timeout: float | None = None) -> int:
            events.append("wait")
            return super().wait(timeout)

    monkeypatch.setattr(runner.os, "killpg", spy_killpg)
    monkeypatch.setattr(runner.os, "waitid", spy_waitid)
    monkeypatch.setattr(runner.subprocess, "Popen", SpyPopen)
    scratch = tmp_path / "scratch"
    scratch.mkdir()
    runner.run_row(tmp_path, _adapter("pass"), "D1a", scratch)
    assert "killpg" in events
    assert "wait" in events
    assert events.index("killpg") < events.index("wait")
    assert waitid_flags
    assert all(flags & os.WNOWAIT for flags in waitid_flags)
    assert unreaped_at_kill == [True]


def _wait_for(path: Path) -> None:
    for _ in range(100):
        if path.exists() and path.read_text():
            return
        time.sleep(0.05)


def _spy_run_dirs(monkeypatch: pytest.MonkeyPatch) -> list[Path]:
    """Record every private run dir run_row creates."""
    made: list[Path] = []
    real_mkdtemp = runner.tempfile.mkdtemp

    def spy_mkdtemp(*args: Any, **kwargs: Any) -> str:
        made.append(Path(real_mkdtemp(*args, **kwargs)))
        return str(made[-1])

    monkeypatch.setattr(runner.tempfile, "mkdtemp", spy_mkdtemp)
    return made


def _sleeper(pid_file: Path) -> Adapter:
    return _adapter(
        f"import os, time\nopen({str(pid_file)!r}, 'w').write(str(os.getpid()))\ntime.sleep(60)\n"
    )


def _run_with_failing_waitid(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> tuple[bool, list[Path], runner.RowRun]:
    """Run a row whose wait loop raises; (child still alive afterwards, run dirs, the result)."""
    pid_file = tmp_path / "child.pid"
    made = _spy_run_dirs(monkeypatch)

    def boom(*_args: object) -> None:
        _wait_for(pid_file)  # let the child start, then fail
        raise ChildProcessError("waitid failed")

    monkeypatch.setattr(runner.os, "waitid", boom)
    scratch = tmp_path / "scratch"
    scratch.mkdir()
    pid = 0
    try:
        result = runner.run_row(tmp_path, _sleeper(pid_file), "D1a", scratch)
        pid = int(pid_file.read_text())
        return _alive(pid), made, result
    finally:
        if pid and _alive(pid):
            os.kill(pid, 9)  # never leave the sleeper behind if the code under test failed


def test_the_child_is_killed_and_reaped_when_the_wait_loop_raises(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    alive, _made, _result = _run_with_failing_waitid(tmp_path, monkeypatch)
    assert not alive


def test_the_run_dir_is_removed_when_the_wait_loop_raises(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    _alive_after, made, _result = _run_with_failing_waitid(tmp_path, monkeypatch)
    assert made
    assert not any(path.exists() for path in made)


def test_a_failing_waitid_is_an_error_result_not_an_exception(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    _alive_after, _made, result = _run_with_failing_waitid(tmp_path, monkeypatch)
    assert result.kind == "error"
    assert "waitid failed" in result.detail


def test_discard_never_raises_even_when_is_dir_does_(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    target = tmp_path / "x"
    target.write_text("x")

    def denied(self: Path) -> bool:
        raise PermissionError("denied")

    with monkeypatch.context() as patch:
        patch.setattr(Path, "is_dir", denied)
        runner._discard(target)


def test_read_report_closes_the_fd_when_fstat_fails(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    report = tmp_path / "r.xml"
    report.write_text("<x/>")
    opened: list[int] = []
    closed: list[int] = []
    real_open, real_close = os.open, os.close

    def spy_open(*args: Any, **kwargs: Any) -> int:
        fd = real_open(*args, **kwargs)
        opened.append(fd)
        return fd

    def spy_close(fd: int) -> None:
        closed.append(fd)
        real_close(fd)

    def broken_fstat(_fd: int) -> None:
        raise OSError("fstat failed")

    with monkeypatch.context() as patch:
        patch.setattr(runner.os, "open", spy_open)
        patch.setattr(runner.os, "close", spy_close)
        patch.setattr(runner.os, "fstat", broken_fstat)
        assert runner._read_report(report) is None
    assert opened
    assert set(opened) <= set(closed)


def test_cleanup_survives_a_child_that_makes_its_dirs_read_only(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    made = _spy_run_dirs(monkeypatch)
    code = (
        "import os\n"
        "deep = os.path.join(os.environ['HOME'], 'sub', 'deep')\n"
        "os.makedirs(deep)\n"
        "open(os.path.join(deep, 'f'), 'w').write('x')\n"
        "os.chmod(os.path.join(os.environ['HOME'], 'sub'), 0o500)\n"
    )
    scratch = tmp_path / "scratch"
    scratch.mkdir()
    try:
        runner.run_row(tmp_path, _adapter(code), "D1a", scratch)
        assert made
        assert not any(path.exists() for path in made)
    finally:
        for run_dir in made:  # do not leave read-only dirs behind if the code under test failed
            for sub in run_dir.glob("home/sub"):
                sub.chmod(0o700)
            shutil.rmtree(run_dir, ignore_errors=True)


def test_the_run_dir_with_home_and_tmp_is_removed_after_a_timeout(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    made = _spy_run_dirs(monkeypatch)
    scratch = tmp_path / "scratch"
    scratch.mkdir()
    result = runner.run_row(
        tmp_path, _adapter("import time; time.sleep(60)"), "D1a", scratch, timeout=1
    )
    assert "timed out" in result.detail
    assert made
    assert not any(path.exists() for path in made)
    assert list(scratch.iterdir()) == []


def test_the_fsize_limit_is_256_mib() -> None:
    assert runner._FSIZE_LIMIT == 256 * 1024 * 1024


def test_limit_child_applies_the_256_mib_limit_when_the_hard_limit_is_infinite() -> None:
    code = (
        "import resource\n"
        "resource.setrlimit(resource.RLIMIT_FSIZE, "
        "(resource.RLIM_INFINITY, resource.RLIM_INFINITY))\n"
        "from scripts.acceptance_gate import runner\n"
        "runner._limit_child()\n"
        "print(*resource.getrlimit(resource.RLIMIT_FSIZE))\n"
    )
    repo_root = Path(runner.__file__).resolve().parents[2]
    done = subprocess.run(  # noqa: S603 - fixed argv, test-only
        [sys.executable, "-c", code], cwd=repo_root, capture_output=True, text=True, check=False
    )
    assert done.returncode == 0, done.stderr[-300:]
    limit = str(256 * 1024 * 1024)
    assert done.stdout.split() == [limit, limit]


def test_the_rlimit_is_clamped_to_a_lower_hard_limit() -> None:
    code = (
        "import resource\n"
        "resource.setrlimit(resource.RLIMIT_FSIZE, (100_000, 100_000))\n"
        "from scripts.acceptance_gate import runner\n"
        "runner._limit_child()\n"
        "print(resource.getrlimit(resource.RLIMIT_FSIZE)[0])\n"
    )
    repo_root = Path(runner.__file__).resolve().parents[2]
    done = subprocess.run(  # noqa: S603 - fixed argv, test-only
        [sys.executable, "-c", code], cwd=repo_root, capture_output=True, text=True, check=False
    )
    assert done.returncode == 0, done.stderr[-300:]
    assert done.stdout.strip() == "100000"


def test_a_failing_preexec_is_an_error_not_a_crash(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    def broken(*_args: object) -> None:
        raise ValueError("no rlimit for you")

    monkeypatch.setattr(runner.resource, "setrlimit", broken)
    scratch = tmp_path / "scratch"
    scratch.mkdir()
    result = runner.run_row(tmp_path, _adapter("pass"), "D1a", scratch)
    assert result.kind == "error"
    assert "could not start" in result.detail


def test_a_junit_path_turned_into_a_directory_is_an_error_not_a_crash(tmp_path: Path) -> None:
    code = "import os, sys; os.mkdir(sys.argv[1]); open(sys.argv[1] + '/f', 'w').write('x')"
    base = h.demo_config().adapter
    adapter = dataclasses.replace(base, run=(sys.executable, "-c", code), run_extra=("{junit}",))
    scratch = tmp_path / "scratch"
    scratch.mkdir()
    result = runner.run_row(tmp_path, adapter, "D1a", scratch)
    assert result.kind == "error"
    assert list(scratch.iterdir()) == []


def test_a_junit_symlink_is_not_followed(tmp_path: Path) -> None:
    good = '<testsuites><testsuite><testcase name="test_d1a_doubling"/></testsuite></testsuites>'
    code = (
        "import os, sys\n"
        "real = sys.argv[1] + '.real'\n"
        f"open(real, 'w').write({good!r})\n"
        "os.symlink(real, sys.argv[1])\n"
    )
    base = h.demo_config().adapter
    adapter = dataclasses.replace(base, run=(sys.executable, "-c", code), run_extra=("{junit}",))
    scratch = tmp_path / "scratch"
    scratch.mkdir()
    assert runner.run_row(tmp_path, adapter, "D1a", scratch).kind == "error"


def _named_case(name: str, classname: str = "") -> str:
    return (
        "<testsuites><testsuite>"
        f'<testcase name="{name}" classname="{classname}"/></testsuite></testsuites>'
    )


@pytest.mark.parametrize(
    ("row_id", "name", "classname", "matches"),
    [
        ("D1a", "test_d1a_doubling", "", True),  # pytest-bdd: lower-cased test_<row>_<slug>
        ("D1a", "test_d1a_doubling_1", "", True),  # pytest-bdd de-duplication suffix
        ("D1a", "test_d1a", "", True),
        ("D1a", "test_x[D1a]", "", True),  # raw id as a whole token
        ("D1a", "step", "demo::D1a", True),  # classname-only match
        ("D1", "test_D1_2", "", False),
        ("D1", "D1.2", "", False),
        ("D1", "test_d1ab_x", "", False),
        ("D1-a", "D1_a", "", False),
        ("D1_a", "D1.a", "", False),
        ("D1.a", "D1-a", "", False),
        ("D1A", "D1a", "", False),
        ("D1a", "test_other", "", False),
    ],
)
def test_the_row_token_match(row_id: str, name: str, classname: str, matches: bool) -> None:
    kind = runner.classify(_named_case(name, classname), 0, row_id)[0]
    assert (kind == "passed") is matches


def _report_adapter(xml: str) -> Adapter:
    code = f"import sys; open(sys.argv[1], 'w').write({xml!r})"
    base = h.demo_config().adapter
    return dataclasses.replace(base, run=(sys.executable, "-c", code), run_extra=("{junit}",))


@pytest.mark.parametrize(
    ("body", "kind"),
    [
        ('<testcase name="test_d1a_doubling"/>', "passed"),
        ('<testcase classname="demo::D1a" name="step"/>', "passed"),
        ('<testcase name="test_d2z_other"/>', "error"),
        ('<testcase name="test_d1ab_near_miss"/>', "error"),
        ('<testcase name="test_d1a_one"/><testcase name="test_d1a_two"/>', "error"),
        ("", "error"),
    ],
)
def test_the_junit_must_hold_exactly_the_rows_own_testcase(
    tmp_path: Path, body: str, kind: str
) -> None:
    xml = f"<testsuites><testsuite>{body}</testsuite></testsuites>"
    scratch = tmp_path / "scratch"
    scratch.mkdir()
    assert runner.run_row(tmp_path, _report_adapter(xml), "D1a", scratch).kind == kind


@pytest.mark.parametrize("row_id", ["../x", ".", "..", "a/b", "", "x y", "x\n"])
def test_a_bad_row_id_is_rejected_before_touching_the_filesystem(
    tmp_path: Path, row_id: str
) -> None:
    scratch = tmp_path / "scratch"
    scratch.mkdir()
    adapter = dataclasses.replace(
        h.demo_config().adapter,
        row_id_pattern=".*",
        run=(sys.executable, "-c", "pass"),
        run_extra=(),
    )
    before = set(tmp_path.rglob("*"))
    with pytest.raises(ValueError, match="row id"):
        runner.run_row(tmp_path, adapter, row_id, scratch)
    assert set(tmp_path.rglob("*")) == before


def test_a_nul_byte_in_argv_is_an_error_not_a_crash(tmp_path: Path) -> None:
    scratch = tmp_path / "scratch"
    scratch.mkdir()
    result = runner.run_row(tmp_path, _adapter("pass\0x"), "D1a", scratch)
    assert result.kind == "error"
    assert "could not start" in result.detail


def test_the_command_runs_without_a_shell(tmp_path: Path) -> None:
    scratch = tmp_path / "scratch"
    scratch.mkdir()
    marker = tmp_path / "pwned"
    # One argv element holding a shell command line: a shell would run `pass` and then
    # `touch`; without a shell it is a single, nonexistent program name and nothing runs.
    base = h.demo_config().adapter
    adapter = dataclasses.replace(
        base, run=(f"{sys.executable} -c pass; touch {marker}",), run_extra=()
    )
    result = runner.run_row(tmp_path, adapter, "D1a", scratch)
    assert result.kind == "error"
    assert "could not start" in result.detail
    assert not marker.exists()


def test_a_failure_report_with_exit_zero_is_an_error() -> None:
    for body in (
        '<failure message="assert 1 == 2">x</failure>',
        '<failure message="AssertionError: no">x</failure>',
        '<failure message="ZeroDivisionError: x">x</failure>',
        '<failure message="pytest_bdd.exceptions.StepDefinitionNotFoundError: nope">x</failure>',
    ):
        assert _classify(_case(body), 0)[0] == "error"


# --- hardening: worktree ---------------------------------------------------


def _worktrees(repo: Path) -> list[str]:
    out = gitutil.git(repo, "worktree", "list", "--porcelain")
    return [line for line in out.splitlines() if line.startswith("worktree ")]


def _repo(tmp_path: Path) -> tuple[Path, Path]:
    repo = h.init_repo(tmp_path / "repo")
    h.commit(repo, h.demo_files(), "base")
    scratch = tmp_path / "scratch"
    scratch.mkdir()
    return repo, scratch


def test_worktree_is_removed_and_pruned_when_the_body_raises(tmp_path: Path) -> None:
    repo, scratch = _repo(tmp_path)
    kept: list[Path] = []

    def body() -> None:
        with runner.worktree(repo, "HEAD", scratch) as work:
            kept.append(work)
            raise RuntimeError("boom")

    with pytest.raises(RuntimeError, match="boom"):
        body()
    assert not kept[0].exists()
    assert len(_worktrees(repo)) == 1
    assert list(scratch.iterdir()) == []


def test_worktree_is_detached_at_the_exact_sha(tmp_path: Path) -> None:
    repo, scratch = _repo(tmp_path)
    sha = gitutil.rev_parse(repo, "HEAD")
    h.commit(repo, {"later.txt": "x"}, "later")
    with runner.worktree(repo, sha, scratch) as work:
        assert gitutil.rev_parse(work, "HEAD") == sha
        assert gitutil.git(work, "branch", "--show-current").strip() == ""


@pytest.mark.parametrize("ref", ["--detach", "0" * 40, "no-such-ref"])
def test_worktree_rejects_a_bad_ref_and_leaves_nothing(tmp_path: Path, ref: str) -> None:
    repo, scratch = _repo(tmp_path)
    with pytest.raises((RuntimeError, ValueError)), runner.worktree(repo, ref, scratch):
        pytest.fail("body must not run")
    assert list(scratch.iterdir()) == []
    assert len(_worktrees(repo)) == 1


def _repo_with_pixi_env(tmp_path: Path) -> tuple[Path, Path, Path]:
    repo = h.init_repo(tmp_path / "repo")
    h.commit(repo, {**h.demo_files(), "pixi.lock": "lock-v1"}, "base")
    env = repo / ".pixi"
    (env / "envs").mkdir(parents=True)
    (env / "envs" / "marker.txt").write_text("trusted")
    scratch = tmp_path / "scratch"
    scratch.mkdir()
    return repo, scratch, env


def test_the_pixi_env_is_not_linked_by_default(tmp_path: Path) -> None:
    repo, scratch, _env = _repo_with_pixi_env(tmp_path)
    with runner.worktree(repo, "HEAD", scratch) as work:
        assert not (work / ".pixi").exists()
        assert not (work / ".pixi").is_symlink()


def test_the_pixi_env_is_linked_only_on_opt_in(tmp_path: Path) -> None:
    repo, scratch, env = _repo_with_pixi_env(tmp_path)
    with runner.worktree(repo, "HEAD", scratch, share_pixi=True) as work:
        assert (work / ".pixi").is_symlink()
        assert (work / ".pixi").resolve() == env.resolve()


@pytest.mark.parametrize("fallback", [False, True])
def test_the_shared_pixi_target_survives_cleanup(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, fallback: bool
) -> None:
    repo, scratch, env = _repo_with_pixi_env(tmp_path)
    if fallback:
        real_git = gitutil.git

        def flaky(repo_path: Path, *args: str) -> str:
            if args[:2] == ("worktree", "remove"):
                raise RuntimeError("forced failure")
            return real_git(repo_path, *args)

        monkeypatch.setattr(runner.gitutil, "git", flaky)
    with runner.worktree(repo, "HEAD", scratch, share_pixi=True) as work:
        assert (work / ".pixi").is_symlink()
        kept = work
    assert not kept.exists()
    assert (env / "envs" / "marker.txt").read_text() == "trusted"


@pytest.mark.parametrize("kind", ["directory", "symlink"])
def test_share_pixi_refuses_a_worktree_that_already_has_a_dot_pixi(
    tmp_path: Path, kind: str
) -> None:
    repo = h.init_repo(tmp_path / "repo")
    files = {**h.demo_files(), "pixi.lock": "lock-v1"}
    if kind == "directory":
        files[".pixi/tracked.txt"] = "pr content"
    else:
        (repo / ".pixi").symlink_to("elsewhere")
    h.commit(repo, files, "base")
    scratch = tmp_path / "scratch"
    scratch.mkdir()
    with (
        pytest.raises(RuntimeError, match="already contains"),
        runner.worktree(repo, "HEAD", scratch, share_pixi=True),
    ):
        pytest.fail("body must not run")
    assert list(scratch.iterdir()) == []


def test_a_leftover_worktree_is_logged_and_raised(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture
) -> None:
    repo, scratch = _repo(tmp_path)
    real_git = gitutil.git

    def flaky(repo_path: Path, *args: str) -> str:
        if args[:2] == ("worktree", "remove"):
            raise RuntimeError("forced failure")
        return real_git(repo_path, *args)

    monkeypatch.setattr(runner.gitutil, "git", flaky)
    monkeypatch.setattr(runner.shutil, "rmtree", lambda *a, **k: None)
    with (
        caplog.at_level(logging.ERROR),
        pytest.raises(RuntimeError, match="leftover"),
        runner.worktree(repo, "HEAD", scratch),
    ):
        pass
    assert "leftover" in caplog.text


def test_the_worktree_is_still_removed_when_unlinking_the_pixi_link_fails(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    repo, scratch, _env = _repo_with_pixi_env(tmp_path)
    real_unlink = Path.unlink

    def flaky_unlink(self: Path, missing_ok: bool = False) -> None:
        if self.name == ".pixi":
            raise PermissionError("cannot unlink")
        real_unlink(self, missing_ok=missing_ok)

    monkeypatch.setattr(Path, "unlink", flaky_unlink)
    kept: list[Path] = []
    with (
        pytest.raises(PermissionError),
        runner.worktree(repo, "HEAD", scratch, share_pixi=True) as work,
    ):
        kept.append(work)
    assert not kept[0].exists()
    assert len(_worktrees(repo)) == 1


def test_worktree_is_removed_after_a_timed_out_row(tmp_path: Path) -> None:
    repo, scratch = _repo(tmp_path)
    with runner.worktree(repo, "HEAD", scratch) as work:
        kept = work
        result = runner.run_row(
            work, _adapter("import time; time.sleep(60)"), "D1a", scratch, timeout=1
        )
    assert result.kind == "error"
    assert not kept.exists()
    assert len(_worktrees(repo)) == 1
