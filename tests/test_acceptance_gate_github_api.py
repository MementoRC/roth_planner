"""GitHub lookups behind the gates check: comment ownership and the live issue body."""

from __future__ import annotations

import http.client
import io
import json
import threading
import time
import urllib.error
import urllib.request
from typing import Any

import pytest

from scripts.acceptance_gate import github_api
from tests import acceptance_gate_helpers as h

SLUG = "example/repo"
OWNER = "gate-owner"
URL = "https://github.com/example/repo/issues/9001#issuecomment-1"


def _verify(client: h.FakeGitHub, url: str = URL, numbers: frozenset[int] = frozenset({9001})):
    return github_api.verify_owner_comment(
        client, url, owner_login=OWNER, repo_slug=SLUG, numbers=numbers
    )


def test_an_owner_comment_on_the_records_issue_verifies() -> None:
    client = h.FakeGitHub(h.issue_comment(1, "Gate-Owner", 9001))
    assert _verify(client) == github_api.Verdict(True, "")
    assert client.calls == ["/repos/example/repo/issues/comments/1"]


def test_a_comment_by_someone_else_does_not_verify() -> None:
    client = h.FakeGitHub(h.issue_comment(1, "intruder", 9001))
    assert _verify(client) == github_api.Verdict(False, "the comment author is not the owner")


def test_a_comment_on_another_issue_is_refused_without_a_lookup() -> None:
    client = h.FakeGitHub()
    url = "https://github.com/example/repo/issues/9002#issuecomment-1"
    assert _verify(client, url) == github_api.Verdict(
        False, "the comment is on #9002, not on the record's issue or PR"
    )
    assert client.calls == []


def test_a_comment_in_another_repository_is_refused_without_a_lookup() -> None:
    client = h.FakeGitHub()
    url = "https://github.com/other/repo/issues/9001#issuecomment-1"
    assert _verify(client, url) == github_api.Verdict(False, "the comment is in another repository")
    assert client.calls == []


def test_the_url_cannot_lie_about_where_the_comment_sits() -> None:
    client = h.FakeGitHub(h.issue_comment(1, OWNER, 9999))
    assert _verify(client) == github_api.Verdict(False, "GitHub says the comment is not on #9001")


def test_a_failed_lookup_means_not_verified() -> None:
    client = h.FakeGitHub()
    verdict = _verify(client)
    assert verdict == github_api.Verdict(
        False, "GitHub lookup failed: GET /repos/example/repo/issues/comments/1 failed: 404"
    )


def test_a_malformed_response_means_not_verified() -> None:
    client = h.FakeGitHub({"/repos/example/repo/issues/comments/1": ["not", "a", "dict"]})
    assert _verify(client) == github_api.Verdict(False, "GitHub returned an unexpected shape")


def test_a_pr_review_comment_verifies_on_the_pr() -> None:
    url = "https://github.com/example/repo/pull/55#discussion_r7"
    route = {
        "/repos/example/repo/pulls/comments/7": {
            "user": h.user(OWNER),
            "pull_request_url": "https://api.github.com/repos/example/repo/pulls/55",
        }
    }
    assert _verify(h.FakeGitHub(route), url, frozenset({9001, 55})).ok
    assert not _verify(h.FakeGitHub(route), url, frozenset({9001})).ok


def test_a_pr_review_verifies_through_its_own_endpoint() -> None:
    url = "https://github.com/example/repo/pull/55#pullrequestreview-9"
    route = {
        "/repos/example/repo/pulls/55/reviews/9": {
            "user": h.user(OWNER),
            "pull_request_url": "https://api.github.com/repos/example/repo/pulls/55",
        }
    }
    assert _verify(h.FakeGitHub(route), url, frozenset({55})).ok
    route["/repos/example/repo/pulls/55/reviews/9"]["user"] = h.user("intruder")
    assert not _verify(h.FakeGitHub(route), url, frozenset({55})).ok


def test_a_review_comment_fragment_on_an_issue_url_is_refused() -> None:
    url = "https://github.com/example/repo/issues/9001#discussion_r7"
    assert _verify(h.FakeGitHub(), url) == github_api.Verdict(
        False, "a review comment can only sit on a pull request"
    )


def test_a_url_that_is_not_a_comment_url_is_refused() -> None:
    assert _verify(h.FakeGitHub(), "https://example.com/x") == github_api.Verdict(
        False, "not a GitHub comment URL"
    )


ISSUE = "/repos/example/repo/issues/9001"


def _issue(**fields: Any) -> h.FakeGitHub:
    data = {"number": 9001, "body": "text", "user": h.user(OWNER), **fields}
    return h.FakeGitHub({ISSUE: data})


def _verify_issue(client: h.FakeGitHub, owner_id: int | None = None) -> github_api.OwnerIssue:
    return github_api.verify_owner_issue(client, SLUG, 9001, owner_login=OWNER, owner_id=owner_id)


def test_an_owner_authored_issue_gives_its_live_body() -> None:
    assert _verify_issue(_issue()) == github_api.OwnerIssue(github_api.Verdict(True, ""), "text")
    assert _verify_issue(_issue(body=None)).body == ""


@pytest.mark.parametrize(
    ("fields", "reason"),
    [
        ({"user": h.user("intruder")}, "the issue author is not the owner"),
        ({"pull_request": {"url": "x"}}, "it is a pull request, not an issue"),
        ({"number": 7}, "GitHub returned something that is not issue 9001"),
        ({"body": 5}, "the issue body is not text"),
    ],
    ids=["other-author", "pull-request", "other-number", "bad-body"],
)
def test_an_issue_that_is_not_the_owners_gives_no_body(fields: dict[str, Any], reason: str) -> None:
    assert _verify_issue(_issue(**fields)) == github_api.OwnerIssue(
        github_api.Verdict(False, reason), None
    )


def test_a_failed_issue_lookup_gives_no_body() -> None:
    result = _verify_issue(h.FakeGitHub())
    assert result.body is None
    assert result.verdict == github_api.Verdict(
        False, f"GitHub lookup failed: GET {ISSUE} failed: 404"
    )


def test_the_owner_is_matched_by_numeric_id_when_the_config_has_one() -> None:
    renamed = _issue(user=h.user("someone-else", user_id=7))
    assert _verify_issue(renamed, owner_id=7).verdict.ok
    taken_over = _issue(user=h.user(OWNER, user_id=8))
    assert _verify_issue(taken_over, owner_id=7).verdict == github_api.Verdict(
        False, "the issue author is not the owner"
    )
    assert _verify_issue(taken_over).verdict.ok


def test_a_bot_or_organisation_is_never_the_owner() -> None:
    bot = _issue(user=h.user(OWNER, user_type="Bot"))
    assert _verify_issue(bot).verdict == github_api.Verdict(
        False, "the issue author is not a user account"
    )
    comment = h.FakeGitHub(h.issue_comment(1, OWNER, 9001, user_type="Organization"))
    assert _verify(comment) == github_api.Verdict(False, "the comment author is not a user account")


def test_logins_compare_by_ascii_lower_not_unicode_casefold() -> None:
    client = h.FakeGitHub(h.issue_comment(1, "ſam", 9001))
    verdict = github_api.verify_owner_comment(
        client, URL, owner_login="sam", repo_slug=SLUG, numbers=frozenset({9001})
    )
    assert verdict == github_api.Verdict(False, "the comment author is not the owner")


def test_a_boolean_user_id_is_never_the_owner_id() -> None:
    flagged = _issue(user=h.user("someone-else", user_id=True))  # type: ignore[arg-type]
    assert _verify_issue(flagged, owner_id=1).verdict == github_api.Verdict(
        False, "the issue author is not the owner"
    )


def test_a_kelvin_sign_login_is_not_the_ascii_owner_login() -> None:
    client = h.FakeGitHub(h.issue_comment(1, "King", 9001))  # Kelvin sign lowers to "k"
    verdict = github_api.verify_owner_comment(
        client, URL, owner_login="king", repo_slug=SLUG, numbers=frozenset({9001})
    )
    assert verdict == github_api.Verdict(False, "the comment author is not the owner")


class _Response:
    def __init__(self, payload: bytes) -> None:
        self._payload = payload

    def __enter__(self) -> _Response:
        return self

    def __exit__(self, *_exc: object) -> None:
        return None

    def read(self, limit: int = -1) -> bytes:
        head, self._payload = self._payload[:limit], self._payload[limit:]
        return head


def _patch_open(monkeypatch: pytest.MonkeyPatch, result: Any) -> list[Any]:
    seen: list[Any] = []

    def fake_open(request: urllib.request.Request, timeout: float) -> _Response:
        seen.append((request, timeout))
        if isinstance(result, Exception):
            raise result
        return _Response(result)

    monkeypatch.setattr(github_api.OPENER, "open", fake_open)
    return seen


def test_the_urllib_client_sends_a_bearer_token_to_the_api_host(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    seen = _patch_open(monkeypatch, json.dumps({"ok": 1}).encode())
    assert github_api.UrllibClient("t0ken").get_json("/repos/example/repo/issues/1") == {"ok": 1}
    request, timeout = seen[0]
    assert request.full_url == "https://api.github.com/repos/example/repo/issues/1"
    assert request.get_header("Authorization") == "Bearer t0ken"
    assert request.get_method() == "GET"
    assert timeout == 30.0


def test_the_urllib_client_sends_no_authorization_without_a_token(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    seen = _patch_open(monkeypatch, b"{}")
    github_api.UrllibClient(None).get_json("/repos/example/repo/issues/1")
    assert seen[0][0].get_header("Authorization") is None


@pytest.mark.parametrize(
    "result",
    [
        urllib.error.URLError("down"),
        urllib.error.HTTPError("u", 404, "nf", {}, io.BytesIO(b"")),  # type: ignore[arg-type]
        TimeoutError("slow"),
        b"not json",
        b"x" * (github_api.MAX_RESPONSE_BYTES + 1),
    ],
    ids=["url-error", "http-error", "timeout", "bad-json", "oversized"],
)
def test_the_urllib_client_turns_every_failure_into_github_error(
    monkeypatch: pytest.MonkeyPatch, result: Any
) -> None:
    _patch_open(monkeypatch, result)
    with pytest.raises(github_api.GitHubError):
        github_api.UrllibClient("t").get_json("/repos/example/repo/issues/1")


def test_a_truncated_body_or_runaway_nesting_is_a_github_error(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    _patch_open(monkeypatch, http.client.IncompleteRead(b"par"))
    with pytest.raises(github_api.GitHubError, match="IncompleteRead"):
        github_api.UrllibClient("t").get_json("/repos/example/repo/issues/1")
    _patch_open(monkeypatch, b"[" * 400_000)
    with pytest.raises(github_api.GitHubError, match="not JSON"):
        github_api.UrllibClient("t").get_json("/repos/example/repo/issues/1")


def test_a_slow_answer_hits_the_total_deadline(monkeypatch: pytest.MonkeyPatch) -> None:
    _patch_open(monkeypatch, b"{}")
    with pytest.raises(github_api.GitHubError, match="deadline"):
        github_api.UrllibClient("t", deadline=-1.0).get_json("/repos/example/repo/issues/1")


class _Stalled:
    """A response whose read blocks (a server dripping bytes): released only by the test."""

    def __init__(self, release: threading.Event) -> None:
        self._release = release
        self.closed = False

    def __enter__(self) -> _Stalled:
        return self

    def __exit__(self, *_exc: object) -> None:
        return None

    def read(self, _limit: int = -1) -> bytes:
        self._release.wait(5)
        return b""

    def close(self) -> None:
        self.closed = True
        self._release.set()


def test_a_read_that_blocks_cannot_outlive_the_total_deadline(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    release = threading.Event()
    stalled = _Stalled(release)
    monkeypatch.setattr(github_api.OPENER, "open", lambda *_a, **_k: stalled)
    started = time.monotonic()
    try:
        with pytest.raises(github_api.GitHubError, match="deadline"):
            github_api.UrllibClient("t", deadline=0.3).get_json("/repos/example/repo/issues/1")
        assert time.monotonic() - started < 1.3
    finally:
        release.set()


class _CloseBlocksWhileReading(_Stalled):
    """close() takes the reader's lock, as BufferedReader.close does: it waits for read()."""

    def __init__(self, release: threading.Event) -> None:
        super().__init__(release)
        self.read_returned = threading.Event()

    def read(self, limit: int = -1) -> bytes:
        try:
            return super().read(limit)
        finally:
            self.read_returned.set()

    def close(self) -> None:
        self.read_returned.wait(5)
        self.closed = True


def test_aborting_on_the_deadline_never_waits_for_the_response_lock(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    release = threading.Event()
    stalled = _CloseBlocksWhileReading(release)
    monkeypatch.setattr(github_api.OPENER, "open", lambda *_a, **_k: stalled)
    started = time.monotonic()
    try:
        with pytest.raises(github_api.GitHubError, match="deadline"):
            github_api.UrllibClient("t", deadline=0.3).get_json("/repos/example/repo/issues/1")
        assert time.monotonic() - started < 1.3
    finally:
        release.set()


def test_a_failed_thread_start_is_a_github_error(monkeypatch: pytest.MonkeyPatch) -> None:
    def refuse(_self: threading.Thread) -> None:
        raise RuntimeError("can't start new thread")

    monkeypatch.setattr(threading.Thread, "start", refuse)
    with pytest.raises(github_api.GitHubError, match="RuntimeError"):
        github_api.UrllibClient("t").get_json("/repos/example/repo/issues/1")


def test_a_type_error_from_the_opener_is_a_github_error(monkeypatch: pytest.MonkeyPatch) -> None:
    _patch_open(monkeypatch, TypeError("bad header"))
    with pytest.raises(github_api.GitHubError, match="TypeError"):
        github_api.UrllibClient("t").get_json("/repos/example/repo/issues/1")


def test_an_open_that_blocks_cannot_outlive_the_total_deadline(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    release = threading.Event()

    def stalled_open(*_a: object, **_k: object) -> None:
        release.wait(5)
        raise OSError("released")

    monkeypatch.setattr(github_api.OPENER, "open", stalled_open)
    started = time.monotonic()
    try:
        with pytest.raises(github_api.GitHubError, match="deadline"):
            github_api.UrllibClient("t", deadline=0.3).get_json("/repos/example/repo/issues/1")
        assert time.monotonic() - started < 1.3
    finally:
        release.set()


def test_the_socket_timeout_never_exceeds_the_deadline(monkeypatch: pytest.MonkeyPatch) -> None:
    seen = _patch_open(monkeypatch, b"{}")
    github_api.UrllibClient("t", timeout=30.0, deadline=5.0).get_json("/repos/example/repo/x")
    assert seen[0][1] == 5.0


def test_the_urllib_client_only_reads_repo_paths() -> None:
    with pytest.raises(github_api.GitHubError, match="only /repos/ paths"):
        github_api.UrllibClient("t").get_json("/user")


def test_redirects_are_never_followed_so_the_token_cannot_leak() -> None:
    handler = github_api.NoRedirect()
    request = urllib.request.Request("https://api.github.com/repos/a/b")
    assert handler.redirect_request(request, None, 301, "m", {}, "https://evil.example/") is None  # type: ignore[arg-type]


def test_the_client_takes_its_token_from_the_environment() -> None:
    assert github_api.client_from_env({"GH_TOKEN": "a", "GITHUB_TOKEN": "b"}).token == "a"
    assert github_api.client_from_env({"GITHUB_TOKEN": "b"}).token == "b"
    assert github_api.client_from_env({}).token is None
