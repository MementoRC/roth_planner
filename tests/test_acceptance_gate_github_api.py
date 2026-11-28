"""GitHub lookups behind the gates check: comment ownership and the live issue body."""

from __future__ import annotations

import io
import json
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
            "user": {"login": OWNER},
            "pull_request_url": "https://api.github.com/repos/example/repo/pulls/55",
        }
    }
    assert _verify(h.FakeGitHub(route), url, frozenset({9001, 55})).ok
    assert not _verify(h.FakeGitHub(route), url, frozenset({9001})).ok


def test_a_pr_review_verifies_through_its_own_endpoint() -> None:
    url = "https://github.com/example/repo/pull/55#pullrequestreview-9"
    route = {
        "/repos/example/repo/pulls/55/reviews/9": {
            "user": {"login": OWNER},
            "pull_request_url": "https://api.github.com/repos/example/repo/pulls/55",
        }
    }
    assert _verify(h.FakeGitHub(route), url, frozenset({55})).ok
    route["/repos/example/repo/pulls/55/reviews/9"]["user"]["login"] = "intruder"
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


def test_the_live_issue_body_is_fetched_for_the_right_issue() -> None:
    client = h.FakeGitHub({"/repos/example/repo/issues/9001": {"number": 9001, "body": "text"}})
    assert github_api.fetch_issue_body(client, SLUG, 9001) == "text"
    client = h.FakeGitHub({"/repos/example/repo/issues/9001": {"number": 9001, "body": None}})
    assert github_api.fetch_issue_body(client, SLUG, 9001) == ""
    client = h.FakeGitHub({"/repos/example/repo/issues/9001": {"number": 7, "body": "x"}})
    with pytest.raises(github_api.GitHubError, match="not issue 9001"):
        github_api.fetch_issue_body(client, SLUG, 9001)


class _Response:
    def __init__(self, payload: bytes) -> None:
        self._payload = payload

    def __enter__(self) -> _Response:
        return self

    def __exit__(self, *_exc: object) -> None:
        return None

    def read(self, limit: int = -1) -> bytes:
        return self._payload if limit < 0 else self._payload[:limit]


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
