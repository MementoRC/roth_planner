"""Opt-in per-row PR comment (spec 2026-11-27 Sec 5, Resolved S): quote first, 3 lines max.

Every field comes from a PR-editable record, so it is untrusted data rendered into GitHub
markdown. ``_inert`` flattens it to one printable line, truncates it with a marker, and
neutralises markdown, HTML, @mentions, issue references, emoji codes and autolinks. Only a URL
that fully matches ``COMMENT_URL_RE`` is rendered as a link. A malformed row becomes an error
entry, never an exception. Output order is stable: records by (issue, path), rows by natural id
order (D2 before D10).

Rendering was verified by string tests only; check once on a sandbox PR.
"""

from __future__ import annotations

import re
from collections.abc import Iterable, Mapping, Sequence
from typing import Any

from scripts.acceptance_gate.record import COMMENT_URL_RE, Record, Row

MARKER = "<!-- acceptance-gate:per-row -->"
MAX_BODY = 60000
TRUNCATED = "...[truncated]"
_QUOTE, _LOCATOR, _ARITHMETIC, _RULING, _FINDINGS, _FIELD = 160, 80, 100, 100, 160, 60
_FOOTER_RESERVE = 80
_ZWS = "​"
_ENTITIES = {"<": "&lt;", ">": "&gt;", "&": "&amp;"}
_BROKEN = frozenset("@#:")
_BACKSLASHED = frozenset("\\`*_[]()!~|$")
_GH_REF = re.compile(r"(gh)-(?=\d)", re.IGNORECASE)
_HEX_RUN = re.compile(r"[0-9a-fA-F]{7,}")
_WWW = re.compile(r"www\.", re.IGNORECASE)
_ROW_ID = re.compile(r"([A-Za-z]*)(\d+)(.*)", re.DOTALL)


def _escape_char(char: str) -> str:
    if char in _ENTITIES:
        return _ENTITIES[char]
    if char in _BACKSLASHED:
        return "\\" + char
    return char + _ZWS if char in _BROKEN else char


def _break_hex(match: re.Match[str]) -> str:
    run = match.group(0)
    return _ZWS.join(run[i : i + 6] for i in range(0, len(run), 6))


def _inert(text: object, limit: int) -> str:
    """One printable line, clipped to *limit* characters plus a marker, markup neutralised.

    GitHub's reference, SHA, emoji and mention filters run on rendered text, so HTML entities
    would turn back into the live character. A zero-width space breaks those filters instead.
    """
    printable = "".join(c if c.isprintable() else " " for c in str(text))
    flat = " ".join(printable.split())
    spaced = _HEX_RUN.sub(_break_hex, _GH_REF.sub(lambda m: m.group(1) + _ZWS + "-", flat[:limit]))
    escaped = _WWW.sub(lambda m: m.group(0)[:-1] + "\\.", "".join(map(_escape_char, spaced)))
    return escaped + TRUNCATED if len(flat) > limit else escaped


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
        pairs = sorted(((str(k), v) for k, v in finding.items()), key=lambda p: (p[0], str(p[1])))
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


def _text(value: object) -> str:
    try:
        return str(value)
    except Exception:  # noqa: BLE001 - a hostile __str__ must not break ordering
        return ""


_NaturalKey = tuple[int, str, int, str, str, str]


def _natural(row: Row) -> _NaturalKey:
    """D2a before D10a, never raising and total: (shape, prefix, digits, suffix, text).

    The digit group compares by (length, text) once leading zeros are stripped, so no int()
    conversion can hit Python's digit limit. The full id text is the last tie-breaker
    (D01a vs D1a). Ids of another shape sort last, by text.
    """
    text = _text(row.row_id)
    match = _ROW_ID.fullmatch(text)
    if match is None:
        return (1, text, 0, "", "", text)
    stripped = match.group(2).lstrip("0")
    return (0, match.group(1), len(stripped), stripped, match.group(3), text)


def _ordered(records: Iterable[Record]) -> list[tuple[int, Row, Sequence[object]]]:
    pairs: list[tuple[int, Row, Sequence[object]]] = []
    records = list(records)
    try:
        ordered = sorted(records, key=lambda r: (r.issue, _text(r.path)))
    except Exception:  # noqa: BLE001 - mixed or odd issue values: fall back to text order
        ordered = sorted(records, key=lambda r: (_text(r.issue), _text(r.path)))
    for rec in ordered:
        findings = _dig(rec.gates, "findings")
        shared = findings if isinstance(findings, list) else []
        pairs += [(rec.issue, row, shared) for row in sorted(rec.rows, key=_natural)]
    return pairs


def _safe_comment(row: Row, failure_kind: str | None, findings: Sequence[object]) -> str:
    try:
        return row_comment(row, failure_kind, findings)
    except Exception:  # noqa: BLE001 - one bad row must not sink the whole comment
        return _error(row)


def body(records: Iterable[Record], kinds: Mapping[tuple[int, str], str]) -> str:
    """Comment body; *kinds* maps (issue, row_id) to the red-at-base failure kind."""
    out, size = [MARKER], len(MARKER)
    pairs = _ordered(records)
    for done, (issue, row, findings) in enumerate(pairs):
        block = _safe_comment(row, kinds.get((issue, row.row_id)), findings)
        if size + len(block) + 2 > MAX_BODY - _FOOTER_RESERVE:
            out.append(f"... {len(pairs) - done} more row(s) omitted")
            return "\n\n".join(out).replace("\n\n", "\n", 1)
        out.append(block)
        size += len(block) + 2
    return "\n\n".join(out).replace("\n\n", "\n", 1)
