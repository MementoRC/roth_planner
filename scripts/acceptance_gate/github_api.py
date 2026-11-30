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

import contextlib
import http.client
import json
import os
import re
import socket
import threading
import time
import urllib.error
import urllib.request
from collections.abc import Collection, Mapping
from dataclasses import dataclass
from typing import Any, Protocol

API = "https://api.github.com"
MAX_RESPONSE_BYTES = 2_000_000
_TIMEOUT_SECONDS = 30.0
_DEADLINE_SECONDS = 60.0
_CHUNK = 65536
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


@dataclass(frozen=True)
class OwnerIssue:
    verdict: Verdict
    body: str | None  # the live body; None unless the issue is verified


def _shutdown_socket(response: Any) -> None:
    """Best effort, never blocking: shut the response's socket so a blocked read returns."""
    with contextlib.suppress(Exception):
        response.fp.raw._sock.shutdown(socket.SHUT_RDWR)  # noqa: SLF001


class UrllibClient:
    """GET-only client. *timeout* bounds each socket operation, *deadline* the whole call."""

    def __init__(
        self,
        token: str | None,
        *,
        timeout: float = _TIMEOUT_SECONDS,
        deadline: float = _DEADLINE_SECONDS,
    ) -> None:
        self.token = token
        self.timeout = timeout
        self.deadline = deadline

    def _read(self, response: Any, path: str, deadline_at: float) -> bytes:
        chunks: list[bytes] = []
        size = 0
        while True:
            if time.monotonic() > deadline_at:
                raise GitHubError(f"GET {path} failed: the deadline of {self.deadline}s passed")
            chunk = response.read(_CHUNK)
            if not chunk:
                return b"".join(chunks)
            size += len(chunk)
            if size > MAX_RESPONSE_BYTES:
                raise GitHubError(f"GET {path} failed: the answer is larger than the cap")
            chunks.append(chunk)

    def _fetch(self, request: urllib.request.Request, path: str, deadline_at: float) -> bytes:
        """Open and read in a daemon worker joined only until the deadline.

        The per-recv socket timeout cannot bound the whole call (a server dripping one byte
        every few seconds never trips it), so the deadline is enforced from outside: on expiry
        the socket is shut down (to unblock the worker) and the call fails at once. The
        response is never closed here: ``close`` takes the reader lock the worker's read holds.
        """
        outcome: dict[str, Any] = {}
        opened: list[Any] = []
        done = threading.Event()

        def work() -> None:
            try:
                with OPENER.open(request, timeout=min(self.timeout, self.deadline)) as response:
                    opened.append(response)
                    outcome["raw"] = self._read(response, path, deadline_at)
            except BaseException as exc:  # noqa: BLE001 - handed to the caller thread
                outcome["error"] = exc
            finally:
                done.set()

        threading.Thread(target=work, daemon=True).start()
        if not done.wait(max(0.0, deadline_at - time.monotonic())):
            for response in opened:
                _shutdown_socket(response)
            raise GitHubError(f"GET {path} failed: the deadline of {self.deadline}s passed")
        if "error" in outcome:
            raise outcome["error"]
        raw: bytes = outcome["raw"]
        return raw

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
        deadline_at = time.monotonic() + self.deadline
        try:
            raw = self._fetch(request, path, deadline_at)
        except GitHubError:
            raise
        except (
            urllib.error.URLError,
            OSError,
            ValueError,
            http.client.HTTPException,
            RuntimeError,  # a thread that cannot start
            TypeError,
        ) as exc:
            raise GitHubError(f"GET {path} failed: {type(exc).__name__}: {exc}") from exc
        try:
            return json.loads(raw)
        except (ValueError, RecursionError) as exc:
            raise GitHubError(f"GET {path} failed: the answer is not JSON") from exc


def client_from_env(environ: Mapping[str, str] | None = None) -> UrllibClient:
    """The default client; the token comes from GH_TOKEN, else GITHUB_TOKEN, else none."""
    env = os.environ if environ is None else environ
    return UrllibClient(env.get("GH_TOKEN") or env.get("GITHUB_TOKEN") or None)


def same_login(left: str, right: str) -> bool:
    """GitHub logins are ASCII and case-insensitive. A non-ASCII login never matches: Unicode
    lowercasing would fold e.g. the Kelvin sign U+212A into an ASCII "k"."""
    return left.isascii() and right.isascii() and left.lower() == right.lower()


def _author_is_owner(
    data: dict[str, Any], what: str, *, owner_login: str, owner_id: int | None
) -> Verdict:
    """The author is a real user account and the owner: by numeric id when the config has
    one (logins can be renamed and re-registered), else by ASCII-lowercase login."""
    user = data.get("user")
    if not (isinstance(user, dict) and user.get("type") == "User"):
        return Verdict(False, f"the {what} author is not a user account")
    if owner_id is not None:
        found = user.get("id")
        same = isinstance(found, int) and not isinstance(found, bool) and found == owner_id
    else:
        login = user.get("login")
        same = isinstance(login, str) and same_login(login, owner_login)
    return Verdict(True, "") if same else Verdict(False, f"the {what} author is not the owner")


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
    client: GitHubClient,
    url: str,
    *,
    owner_login: str,
    repo_slug: str,
    numbers: Collection[int],
    owner_id: int | None = None,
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
    return _author_is_owner(data, "comment", owner_login=owner_login, owner_id=owner_id)


def verify_owner_issue(
    client: GitHubClient,
    repo_slug: str,
    number: int,
    *,
    owner_login: str,
    owner_id: int | None = None,
) -> OwnerIssue:
    """Issue *number* must be a real issue (not a PR) written by the owner.

    ``rec.issue`` is PR-editable, so it binds nothing until the issue it names is shown to be
    the owner's; only then is its live body returned for the framing lint. Residual risk: a PR
    can still point at a DIFFERENT owner-authored issue, so owner review of the record's issue
    number is the remaining control.
    """

    def refused(reason: str) -> OwnerIssue:
        return OwnerIssue(Verdict(False, reason), None)

    try:
        data = client.get_json(f"/repos/{repo_slug}/issues/{number}")
    except GitHubError as exc:
        return refused(f"GitHub lookup failed: {exc}")
    if not isinstance(data, dict) or data.get("number") != number:
        return refused(f"GitHub returned something that is not issue {number}")
    if "pull_request" in data:
        return refused("it is a pull request, not an issue")
    verdict = _author_is_owner(data, "issue", owner_login=owner_login, owner_id=owner_id)
    if not verdict.ok:
        return OwnerIssue(verdict, None)
    body = data.get("body")
    if body is None:
        return OwnerIssue(verdict, "")
    return (
        OwnerIssue(verdict, body)
        if isinstance(body, str)
        else refused("the issue body is not text")
    )
