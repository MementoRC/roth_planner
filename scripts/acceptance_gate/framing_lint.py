"""Framing lint for an issue's ## Behaviour section (spec 2026-11-27 Sec 3, Resolved A/Q).

Rejects formulas, file/function/module names, code and numeric expected values. Numbers are
allowed on lines tagged ``Owner decision:``. Also checks the template order (Owner intent first).

The input is untrusted, PR-supplied text, so the lint is hardened: the body and every line are
size-capped, comments are stripped without a backtracking regex, invisible format characters and
Cyrillic/Greek look-alike letters are flagged, and the section is found only by its exact
(case-insensitive) heading text.
"""

from __future__ import annotations

import re
import unicodedata
from dataclasses import asdict, dataclass
from typing import Any

MAX_BODY_CHARS = 100_000
MAX_LINE_CHARS = 5_000
_ASCII_LETTERS = frozenset("abcdefghijklmnopqrstuvwxyzABCDEFGHIJKLMNOPQRSTUVWXYZ")
# Bidi controls, zero-width space and word joiner: invisible and able to disguise text.
_HARD_HIDDEN = frozenset("‪‫‬‭‮⁦⁧⁨⁩​⁠")
_BOM = "﻿"
_TEXT_CAP = 200

_LABELS = ("Owner intent", "Symptom", "Inputs", "Expected outcome", "Owner decision")
_REQUIRED = _LABELS[:4]
_CANONICAL = {label.lower(): label for label in _LABELS}
_NUMERIC_PARTS = {"Expected outcome", "Owner decision"}
_LABEL_RE = re.compile(r"^\s*(?:[-*]\s+)?(?:\*\*)?(" + "|".join(_LABELS) + r")\s*:", re.IGNORECASE)
_HEADING_RE = re.compile(r"^##\s+Behaviou?r\s*$", re.IGNORECASE)
_NEXT_HEADING_RE = re.compile(r"^##\s")
_URL_RE = re.compile(r"https?://\S+")
_ALLOWED_NUMBERS_RE = re.compile(r"\b(?:19|20)\d{2}\b|§\s?[\w().-]+|#\d+")
_DIGIT_RE = re.compile(r"\d")
_CONFUSABLE_SCRIPTS = ("CYRILLIC", "GREEK")
_RULES: tuple[tuple[str, re.Pattern[str]], ...] = (
    ("code", re.compile(r"`")),
    (
        "file_name",
        re.compile(r"\b[\w./-]+\.(?:py|pyi|toml|ya?ml|json|feature|md|js|ts|cfg|ini|sh)\b"),
    ),
    ("function_call", re.compile(r"\b[A-Za-z_]\w*\((?:\)|[^)]*,)")),
    (
        "identifier",
        re.compile(
            r"\b[a-z][a-z0-9]*_[a-z0-9_]+\b|\b[a-z]+[A-Z]\w*\b|\b[A-Za-z_]\w+\.[A-Za-z_]\w+\b"
        ),
    ),
    ("formula", re.compile(r"[=×÷^≤≥]|\w\s+[+*]\s+\w|\w[+*]\w")),
)


@dataclass(frozen=True)
class Finding:
    line: int
    rule: str
    text: str


def _blank_comments(body: str) -> tuple[str, int | None]:
    """Blank ``<!-- ... -->`` keeping newlines; (text, line of an unterminated opener or None).

    A plain ``find`` scan, linear in the input. An unterminated comment is left in place so it
    cannot hide text from the lint.
    """
    out: list[str] = []
    pos = 0
    while True:
        start = body.find("<!--", pos)
        if start == -1:
            out.append(body[pos:])
            return "".join(out), None
        end = body.find("-->", start + 4)
        if end == -1:
            out.append(body[pos:])
            return "".join(out), body.count("\n", 0, start) + 1
        out.append(body[pos:start])
        out.append("\n" * body.count("\n", start, end + 3))
        pos = end + 3


def _is_invisible(ch: str) -> bool:
    return unicodedata.category(ch) == "Cf"


def _is_confusable(ch: str) -> bool:
    return ord(ch) > 127 and unicodedata.name(ch, "").startswith(_CONFUSABLE_SCRIPTS)


def _is_ascii_letter(ch: str) -> bool:
    return ch in _ASCII_LETTERS


def _mixed_script(line: str) -> bool:
    """A Greek/Cyrillic letter directly next to an ASCII letter (a look-alike inside a word)."""
    for i, ch in enumerate(line):
        if not _is_confusable(ch):
            continue
        if (i > 0 and _is_ascii_letter(line[i - 1])) or (
            i + 1 < len(line) and _is_ascii_letter(line[i + 1])
        ):
            return True
    return False


def _strip_invisible(line: str, *, first: bool) -> tuple[str, list[str]]:
    """Drop invisible characters. Only the dangerous ones are reported."""
    flagged = False
    kept: list[str] = []
    for i, ch in enumerate(line):
        if not _is_invisible(ch):
            kept.append(ch)
        elif ch in _HARD_HIDDEN or (ch == _BOM and not (first and i == 0)):
            flagged = True
    return "".join(kept), ["hidden_character"] if flagged else []


def _normalise(line: str, *, first: bool = False) -> tuple[str, str, list[str]]:
    """(invisible-stripped text, its NFKC form, char-level rules that fired).

    Headings are matched on the stripped text, content rules run on the NFKC form.
    """
    stripped, rules = _strip_invisible(line, first=first)
    if _mixed_script(stripped):
        rules.append("confusable_character")
    return stripped, unicodedata.normalize("NFKC", stripped), rules


def extract_behaviour(body: str) -> list[tuple[int, str]] | None:
    """(line number, text) pairs of the ## Behaviour section, comments blanked; None if absent."""
    parsed = _section(body)
    return None if parsed is None else [(n, text) for n, text, _ in parsed[0]]


def _section(
    body: str,
) -> tuple[list[tuple[int, str, list[str]]], int | None, list[str], int] | None:
    """(section lines, unterminated-comment line, heading-line rules, heading line) or None."""
    unified = body[:MAX_BODY_CHARS].replace("\r\n", "\n").replace("\r", "\n")
    blanked, open_line = _blank_comments(unified)
    lines = blanked.split("\n")
    normalised = [
        _normalise(line[: MAX_LINE_CHARS + 1], first=i == 0) for i, line in enumerate(lines)
    ]
    start = next((i for i, (raw, _, _) in enumerate(normalised) if _HEADING_RE.match(raw)), None)
    if start is None:
        return None
    section: list[tuple[int, str, list[str]]] = []
    for i in range(start + 1, len(lines)):
        raw, text, rules = normalised[i]
        if _NEXT_HEADING_RE.match(raw):
            break
        if len(lines[i]) > MAX_LINE_CHARS:
            rules = [*rules, "line_too_long"]
        section.append((i + 1, text, rules))
    return section, open_line, normalised[start][2], start + 1


def _line_findings(number: int, text: str, part: str | None, tagged: bool) -> list[Finding]:
    clean = _URL_RE.sub("", text)
    shown = text.strip()[:_TEXT_CAP]
    found = [Finding(number, rule, shown) for rule, pattern in _RULES if pattern.search(clean)]
    numeric = part in _NUMERIC_PARTS and not (tagged and part == "Owner decision")
    if numeric and _DIGIT_RE.search(_ALLOWED_NUMBERS_RE.sub("", clean)):
        found.append(Finding(number, "numeric_expected_value", shown))
    return found


def _structure(seen: list[str]) -> list[Finding]:
    found = [Finding(0, "missing_label", label) for label in _REQUIRED if label not in seen]
    if seen and seen[0] != "Owner intent":
        found.append(Finding(0, "owner_intent_not_first", seen[0]))
    return found


def lint(body: str) -> list[Finding]:
    if len(body) > MAX_BODY_CHARS:
        return [Finding(0, "input_too_large", f"more than {MAX_BODY_CHARS} characters")]
    parsed = _section(body)
    if parsed is None:
        return [Finding(0, "missing_section", "## Behaviour")]
    section, open_line, heading_rules, heading_line = parsed
    findings = [Finding(heading_line, rule, "## Behaviour") for rule in heading_rules]
    if open_line is not None:
        findings.append(Finding(open_line, "unterminated_comment", "<!--"))
    seen: list[str] = []
    part: str | None = None
    for number, text, char_rules in section:
        findings += [Finding(number, rule, text.strip()[:_TEXT_CAP]) for rule in char_rules]
        if not text.strip():
            continue
        label = _LABEL_RE.match(text)
        if label:
            part = _CANONICAL[label.group(1).lower()]
            seen.append(part)
        elif part is None:
            findings.append(Finding(number, "text_before_owner_intent", text.strip()[:_TEXT_CAP]))
        findings += _line_findings(number, text[:MAX_LINE_CHARS], part, tagged=label is not None)
    return findings + _structure(seen)


def report(body: str) -> dict[str, Any]:
    """The verdict in the record's gates format."""
    findings = lint(body)
    return {
        "framing_lint": "fail" if findings else "pass",
        "findings": [asdict(f) for f in findings],
    }
