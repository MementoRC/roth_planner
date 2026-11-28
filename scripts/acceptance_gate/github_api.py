"""Read-only GitHub lookups for the gates check, behind a small injectable client.

``gates`` must not trust what a PR-editable record says about itself, so it asks GitHub:
who wrote the override or ruling comment, and where that comment sits. Every lookup fails
closed: a network error, a non-2xx answer, an unexpected shape or a mismatch is "not verified",
never a pass and never an exception that escapes as a traceback.

The default client uses urllib (no shell, no ``gh``). It sends the token only to
``api.github.com`` and never follows a redirect, so the token cannot be bounced to another
host. This module runs only in the trusted job; PR code never runs next to a token.
"""

from __future__ import annotations

import json
import os
import re
import urllib.error
import urllib.request
from collections.abc import Collection, Mapping
from dataclasses import dataclass
from typing import Any, Protocol

API = "https://api.github.com"
MAX_RESPONSE_BYTES = 2_000_000
_TIMEOUT_SECONDS = 30.0
_COMMENT_URL = re.compile(
    r"https://github\.com/(?P<owner>[\w.-]+)/(?P<repo>[\w.-]+)/(?P<kind>issues|pull)/(?P<number>\d+)"
    r"#(?P<fragment>issuecomment-|discussion_r|pullrequestreview-)(?P<id>\d+)",
    re.ASCII,
)


class GitHubError(RuntimeError):
    """A GitHub lookup failed (network, HTTP status, size, or an unparsable answer)."""


class GitHubClient(Protocol):
    def get_json(self, path: str) -> Any:
        """GET *path* (``/repos/...``) and return the parsed JSON; raise GitHubError on failure."""


@dataclass(frozen=True)
class Verdict:
    ok: bool
    reason: str


class NoRedirect(urllib.request.HTTPRedirectHandler):
    """Refuse every redirect: urllib would re-send the Authorization header to the new host."""

    def redirect_request(self, *_args: Any, **_kwargs: Any) -> None:  # type: ignore[override]
        return None


OPENER = urllib.request.build_opener(NoRedirect)


class UrllibClient:
    def __init__(self, token: str | None, *, timeout: float = _TIMEOUT_SECONDS) -> None:
        self.token = token
        self.timeout = timeout

    def get_json(self, path: str) -> Any:
        if not path.startswith("/repos/"):
            raise GitHubError(f"refusing {path!r}: only /repos/ paths are read")
        headers = {
            "Accept": "application/vnd.github+json",
            "User-Agent": "acceptance-gate",
            "X-GitHub-Api-Version": "2022-11-28",
        }
        if self.token:
            headers["Authorization"] = f"Bearer {self.token}"
        request = urllib.request.Request(API + path, headers=headers, method="GET")  # noqa: S310
        try:
            with OPENER.open(request, timeout=self.timeout) as response:
                raw = response.read(MAX_RESPONSE_BYTES + 1)
        except (urllib.error.URLError, OSError, ValueError) as exc:
            raise GitHubError(f"GET {path} failed: {exc}") from exc
        if len(raw) > MAX_RESPONSE_BYTES:
            raise GitHubError(f"GET {path} failed: the answer is larger than the cap")
        try:
            return json.loads(raw)
        except ValueError as exc:
            raise GitHubError(f"GET {path} failed: the answer is not JSON") from exc


def client_from_env(environ: Mapping[str, str] | None = None) -> UrllibClient:
    """The default client; the token comes from GH_TOKEN, else GITHUB_TOKEN, else none."""
    env = os.environ if environ is None else environ
    return UrllibClient(env.get("GH_TOKEN") or env.get("GITHUB_TOKEN") or None)


def _login(data: object) -> str | None:
    user = data.get("user") if isinstance(data, dict) else None
    login = user.get("login") if isinstance(user, dict) else None
    return login if isinstance(login, str) else None


def _endpoint(match: re.Match[str], slug: str) -> tuple[str, str, str] | str:
    """(api path, field holding the owning issue/PR url, expected url suffix) or a refusal."""
    number, kind = match["number"], match["kind"]
    fragment, ident = match["fragment"], match["id"]
    if fragment == "issuecomment-":
        return (
            f"/repos/{slug}/issues/comments/{ident}",
            "issue_url",
            f"/repos/{slug}/issues/{number}",
        )
    if kind != "pull":
        return "a review comment can only sit on a pull request"
    suffix = f"/repos/{slug}/pulls/{number}"
    if fragment == "discussion_r":
        return f"/repos/{slug}/pulls/comments/{ident}", "pull_request_url", suffix
    return f"/repos/{slug}/pulls/{number}/reviews/{ident}", "pull_request_url", suffix


def verify_owner_comment(
    client: GitHubClient, url: str, *, owner_login: str, repo_slug: str, numbers: Collection[int]
) -> Verdict:
    """Verify one comment URL on its own: right repo, right issue/PR, written by the owner.

    *numbers* are the issue and PR numbers the comment may sit on. Nothing is shared between
    calls: every URL is looked up and judged separately.
    """
    match = _COMMENT_URL.fullmatch(url) if isinstance(url, str) else None
    if match is None:
        return Verdict(False, "not a GitHub comment URL")
    if f"{match['owner']}/{match['repo']}".casefold() != repo_slug.casefold():
        return Verdict(False, "the comment is in another repository")
    number = int(match["number"])
    if number not in numbers:
        return Verdict(False, f"the comment is on #{number}, not on the record's issue or PR")
    endpoint = _endpoint(match, repo_slug)
    if isinstance(endpoint, str):
        return Verdict(False, endpoint)
    path, home_field, suffix = endpoint
    try:
        data = client.get_json(path)
    except GitHubError as exc:
        return Verdict(False, f"GitHub lookup failed: {exc}")
    if not isinstance(data, dict):
        return Verdict(False, "GitHub returned an unexpected shape")
    home = data.get(home_field)
    if not (isinstance(home, str) and home.casefold().endswith(suffix.casefold())):
        return Verdict(False, f"GitHub says the comment is not on #{number}")
    login = _login(data)
    if login is None or login.casefold() != owner_login.casefold():
        return Verdict(False, "the comment author is not the owner")
    return Verdict(True, "")


def fetch_issue_body(client: GitHubClient, repo_slug: str, number: int) -> str:
    """The live body of issue *number* (``""`` when empty); GitHubError when it is not that issue."""
    data = client.get_json(f"/repos/{repo_slug}/issues/{number}")
    if not isinstance(data, dict) or data.get("number") != number:
        raise GitHubError(f"GitHub returned something that is not issue {number}")
    body = data.get("body")
    if body is None:
        return ""
    if not isinstance(body, str):
        raise GitHubError(f"issue {number} has a body that is not text")
    return body
