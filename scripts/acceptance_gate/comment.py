"""Opt-in per-row PR comment (spec 2026-11-27 Sec 5, Resolved S): quote first, 3 lines max.

Every field comes from a PR-editable record, so it is untrusted data rendered into GitHub
markdown. ``_inert`` flattens it to one printable line, truncates it with a marker, and
neutralises markdown, HTML, @mentions, issue references, emoji codes and autolinks. Only a URL
that fully matches ``COMMENT_URL_RE`` is rendered as a link. A malformed row becomes an error
entry, never an exception. Output order is stable: records by (issue, path), rows by id.
"""

from __future__ import annotations

from collections.abc import Iterable, Sequence
from typing import Any

from scripts.acceptance_gate.record import COMMENT_URL_RE, Record, Row

MARKER = "<!-- acceptance-gate:per-row -->"
MAX_BODY = 60000
TRUNCATED = "...[truncated]"
_QUOTE, _LOCATOR, _ARITHMETIC, _RULING, _FINDINGS, _FIELD = 160, 80, 100, 100, 160, 60
_FOOTER_RESERVE = 80
_ZERO_WIDTH_SPACE = "​"
_ENTITIES = {"<": "&lt;", ">": "&gt;", "&": "&amp;", "#": "&#35;", ":": "&#58;"}
_BACKSLASHED = frozenset("\\`*_[]()!~|$")


def _escape_char(char: str) -> str:
    if char in _ENTITIES:
        return _ENTITIES[char]
    if char in _BACKSLASHED:
        return "\\" + char
    return char + _ZERO_WIDTH_SPACE if char == "@" else char


def _inert(text: object, limit: int) -> str:
    """One printable line, clipped to *limit* characters plus a marker, markup neutralised."""
    printable = "".join(c if c.isprintable() else " " for c in str(text))
    flat = " ".join(printable.split())
    safe = "".join(map(_escape_char, flat[:limit])).replace("www.", "www\\.")
    return safe + TRUNCATED if len(flat) > limit else safe


def _agree(flag: object) -> str:
    return "agree" if flag is True else "DIFFER"


def _dig(value: object, *path: str) -> Any:
    for key in path:
        if not isinstance(value, dict) or key not in value:
            return None
        value = value[key]
    return value


def _link(url: object) -> str:
    if isinstance(url, str) and COMMENT_URL_RE.fullmatch(url):
        return f"[comment]({url})"
    return f"unverified link: {_inert(url, _FIELD * 2)}"


def _ruling(row: Row) -> str:
    if row.dispute_status != "ruled":
        return ""
    ruling = _inert(_dig(row.raw, "dispute", "ruling"), _RULING)
    return f' "{ruling}" ({_link(_dig(row.raw, "dispute", "issue_comment_url"))})'


def _finding(finding: object) -> str:
    if isinstance(finding, dict):
        pairs = sorted((str(k), v) for k, v in finding.items())
        return ", ".join(f"{k}={v}" for k, v in pairs)
    return str(finding)


def _findings(findings: Sequence[object]) -> str:
    if not findings:
        return ""
    return "; findings: " + _inert(" | ".join(map(_finding, findings)), _FINDINGS)


def _error(row: Row) -> str:
    return f"**{_inert(row.row_id, _FIELD)}** error: malformed row; no comment rendered"


def _rendered(row: Row, failure_kind: str | None, findings: Sequence[object]) -> str | None:
    sources = _dig(row.raw, "sources")
    source = sources[0] if isinstance(sources, list) and sources else None
    quote, locator = _dig(source, "quote"), _dig(source, "locator")
    arithmetic = _dig(row.raw, "arithmetic")
    codex = _dig(row.raw, "codex")
    if None in (quote, locator, arithmetic) or not isinstance(codex, dict):
        return None
    red = f"; red at base: {_inert(failure_kind, _FIELD)}" if failure_kind else ""
    expected = ", ".join(_inert(e, _FIELD) for e in row.expected)
    return "\n".join(
        [
            f'> "{_inert(quote, _QUOTE)}" ({_inert(locator, _LOCATOR)})',
            f"**{_inert(row.row_id, _FIELD)}** expects {expected}: "
            f"{_inert(arithmetic, _ARITHMETIC)}{red}",
            f"Codex: quotes {_agree(codex.get('quote_agree'))}, "
            f"values {_agree(codex.get('value_agree'))}; "
            f"dispute: {_inert(row.dispute_status, _FIELD)}{_ruling(row)}{_findings(findings)}",
        ]
    )


def row_comment(row: Row, failure_kind: str | None, findings: Sequence[object] = ()) -> str:
    return _rendered(row, failure_kind, findings) or _error(row)


def _ordered(records: Iterable[Record]) -> list[tuple[Row, Sequence[object]]]:
    pairs = []
    for rec in sorted(records, key=lambda r: (r.issue, str(r.path))):
        findings = _dig(rec.gates, "findings")
        shared = findings if isinstance(findings, list) else []
        pairs += [(row, shared) for row in sorted(rec.rows, key=lambda r: r.row_id)]
    return pairs


def body(records: Iterable[Record], kinds: dict[str, str]) -> str:
    out, size = [MARKER], len(MARKER)
    pairs = _ordered(records)
    for done, (row, findings) in enumerate(pairs):
        block = row_comment(row, kinds.get(row.row_id), findings)
        if size + len(block) + 2 > MAX_BODY - _FOOTER_RESERVE:
            out.append(f"... {len(pairs) - done} more row(s) omitted")
            return "\n\n".join(out).replace("\n\n", "\n", 1)
        out.append(block)
        size += len(block) + 2
    return "\n\n".join(out).replace("\n\n", "\n", 1)
