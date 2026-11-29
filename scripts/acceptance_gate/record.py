"""Derivation-record (YAML) loader and validator; schema in spec 2026-11-27 Sec 4 Output."""

from __future__ import annotations

import datetime as dt
import re
from collections.abc import Iterable
from dataclasses import dataclass
from pathlib import Path
from typing import Any

from scripts.acceptance_gate import config, literals

SHA_RE = re.compile(r"[0-9a-f]{40}")
COMMENT_URL_RE = re.compile(
    r"https://github\.com/(?!\.{1,2}/)[\w.-]+/(?!\.{1,2}/)[\w.-]+/(?:issues|pull)/\d+"
    r"#(?:issuecomment-\d+|discussion_r\d+|pullrequestreview-\d+)",
    re.ASCII,
)
FRAMING = {"pass", "fail"}
INTENT = {"ok", "unattainable", "ill_posed"}
DISPUTE = {"none", "disputed", "ruled"}

_TOP_KEYS = {"schema", "issue", "config_sha", "gates", "cost", "rows"}
_GATES_KEYS = {"framing_lint", "findings", "intent_check", "note", "override"}
_OVERRIDE_KEYS = {"override_by", "comment_url"}
_COST_KEYS = {"tokens", "wall_clock_minutes", "web_fetches"}
_ROW_KEYS = {
    "id",
    "behaviour_ref",
    "inputs",
    "expected",
    "probes",
    "sources",
    "arithmetic",
    "assumptions",
    "codex",
    "dispute",
}
_SOURCE_KEYS = {"locator", "quote", "retrieved"}
_CODEX_KEYS = {"quotes", "expected", "quote_agree", "value_agree"}
_DISPUTE_KEYS = {"status", "ruling", "ruled_by", "issue_comment_url"}
_RULING_KEYS = ("ruling", "ruled_by", "issue_comment_url")
_DATE_RE = re.compile(r"\d{4}-\d{2}-\d{2}")
MAX_BYTES = 256 * 1024


class RecordError(ValueError):
    """A derivation record does not match the schema."""


@dataclass(frozen=True)
class Row:
    row_id: str
    expected: tuple[str, ...]
    probes: tuple[str, ...]
    inputs: dict[str, Any]
    dispute_status: str
    raw: dict[str, Any]


@dataclass(frozen=True)
class Record:
    path: Path
    issue: int
    config_sha: str
    gates: dict[str, Any]
    rows: tuple[Row, ...]


def as_list(value: object) -> list[Any] | None:
    """A scalar string becomes a one-item list; lists pass through; anything else is None."""
    if isinstance(value, str):
        return [value]
    return value if isinstance(value, list) else None


def _text(value: object) -> bool:
    return isinstance(value, str) and bool(value.strip())


def _int(value: object) -> int | None:
    return value if isinstance(value, int) and not isinstance(value, bool) else None


def _count(value: object) -> bool:
    number = _int(value)
    return number is not None and number >= 0


def _url(value: object) -> bool:
    return isinstance(value, str) and COMMENT_URL_RE.fullmatch(value) is not None


def _unknown(value: dict[Any, Any], allowed: Iterable[str], where: str) -> list[str]:
    extra = sorted(str(k) for k in value if k not in set(allowed))
    return [f"{where}: unknown key(s) {', '.join(extra)}"] if extra else []


def _header(data: dict[str, Any]) -> list[str]:
    errors = _unknown(data, _TOP_KEYS, "record")
    if _int(data.get("schema")) != 1:
        errors.append("schema must be 1")
    issue = _int(data.get("issue"))
    if issue is None or issue <= 0:
        errors.append("issue must be a positive integer")
    sha = data.get("config_sha")
    if not (isinstance(sha, str) and SHA_RE.fullmatch(sha)):
        errors.append("config_sha must be a 40-hex commit SHA")
    return errors


def _override(value: object) -> list[str]:
    if value is None:
        return []
    if not isinstance(value, dict) or value.get("override_by") != "owner":
        return ["gates.override.override_by must be 'owner'"]
    errors = _unknown(value, _OVERRIDE_KEYS, "gates.override")
    if not _url(value.get("comment_url")):
        errors.append("gates.override.comment_url must be a GitHub comment URL")
    return errors


def _gates(value: object) -> list[str]:
    if not isinstance(value, dict):
        return ["gates must be a mapping"]
    errors = _unknown(value, _GATES_KEYS, "gates")
    if value.get("framing_lint") not in FRAMING:
        errors.append("gates.framing_lint must be pass or fail")
    findings = value.get("findings")
    if not (isinstance(findings, list) and all(isinstance(f, dict) and f for f in findings)):
        errors.append("gates.findings must be a list of non-empty mappings")
    if value.get("intent_check") not in INTENT:
        errors.append("gates.intent_check must be ok, unattainable or ill_posed")
    if not isinstance(value.get("note"), str):
        errors.append("gates.note must be a string")
    return errors + _override(value.get("override"))


def _cost(value: object) -> list[str]:
    if not isinstance(value, dict):
        return ["cost must be a mapping"]
    errors = _unknown(value, _COST_KEYS, "cost")
    minutes = value.get("wall_clock_minutes")
    minutes_ok = (
        isinstance(minutes, (int, float)) and not isinstance(minutes, bool) and minutes >= 0
    )
    if _count(value.get("tokens")) and _count(value.get("web_fetches")) and minutes_ok:
        return errors
    return [*errors, "cost needs tokens, wall_clock_minutes and web_fetches, all >= 0"]


def _literal_list(value: object, name: str, *, required: bool) -> list[str]:
    if value is None and not required:
        return []
    items = as_list(value)
    if (
        items is None
        or (required and not items)
        or not all(literals.is_literal(v) and v == v.strip() for v in items)
    ):
        return [f"{name} must be a money or percent literal, or a non-empty list of them"]
    return []


def _keys(value: object) -> list[literals.Key]:
    return sorted(literals.key_of(v) for v in as_list(value) or [])


def _is_date(value: object) -> bool:
    if isinstance(value, dt.datetime):
        return False
    if isinstance(value, dt.date):
        return True
    if not isinstance(value, str):
        return False
    if not _DATE_RE.fullmatch(value):
        return False
    try:
        dt.date.fromisoformat(value)
    except ValueError:
        return False
    return True


def _sources(value: object) -> list[str]:
    if not isinstance(value, list) or not value:
        return ["sources must be a non-empty list"]
    errors = []
    for i, src in enumerate(value):
        if not (isinstance(src, dict) and _text(src.get("locator")) and _text(src.get("quote"))):
            errors.append(f"sources[{i}] needs a locator and a quote")
        else:
            errors += _unknown(src, _SOURCE_KEYS, f"sources[{i}]")
            if not _is_date(src.get("retrieved")):
                errors.append(f"sources[{i}].retrieved must be a YYYY-MM-DD date")
    return errors


def _codex(value: object, expected: object) -> list[str]:
    if not isinstance(value, dict):
        return ["codex must be a mapping"]
    errors = _unknown(value, _CODEX_KEYS, "codex")
    quotes = value.get("quotes")
    if not (isinstance(quotes, list) and all(_text(q) for q in quotes)):
        errors.append("codex.quotes must be a list of non-empty strings")
    errors += _literal_list(value.get("expected"), "codex.expected", required=True)
    flags = (value.get("quote_agree"), value.get("value_agree"))
    if not all(isinstance(flag, bool) for flag in flags):
        errors.append("codex.quote_agree and codex.value_agree must be booleans")
    elif (
        value["value_agree"]
        and not errors
        and expected is not None
        and _keys(value["expected"]) != _keys(expected)
    ):
        errors.append("codex.value_agree is true but codex.expected differs from expected")
    return errors


def _ruling(value: dict[str, Any]) -> list[str]:
    errors = []
    if not _text(value.get("ruling")):
        errors.append("dispute.ruling is required once ruled")
    if value.get("ruled_by") != "owner":
        errors.append("dispute.ruled_by must be owner")
    if not _url(value.get("issue_comment_url")):
        errors.append("dispute.issue_comment_url must be a GitHub comment URL")
    return errors


def _dispute(value: object, codex: object) -> list[str]:
    if not isinstance(value, dict) or value.get("status") not in DISPUTE:
        return ["dispute.status must be none, disputed or ruled"]
    errors = _unknown(value, _DISPUTE_KEYS, "dispute")
    if value["status"] == "ruled":
        return errors + _ruling(value)
    if any(value.get(k) not in (None, "") for k in _RULING_KEYS):
        errors.append("dispute.ruling, ruled_by and issue_comment_url must be empty unless ruled")
    agree = (
        isinstance(codex, dict)
        and codex.get("quote_agree") is True
        and codex.get("value_agree") is True
    )
    if value["status"] == "none" and not agree:
        errors.append("codex disagrees, so dispute.status cannot be none")
    return errors


def _row_fields(row: dict[str, Any], row_id_re: re.Pattern[str]) -> list[str]:
    errors = _unknown(row, _ROW_KEYS, "row")
    if not (isinstance(row.get("id"), str) and row_id_re.fullmatch(row["id"])):
        errors.append(f"id must match {row_id_re.pattern}")
    for key in ("behaviour_ref", "arithmetic"):
        if not _text(row.get(key)):
            errors.append(f"{key} must be a non-empty string")
    inputs = row.get("inputs")
    if not (isinstance(inputs, dict) and inputs and all(_text(k) for k in inputs)):
        errors.append("inputs must be a non-empty mapping with non-empty string keys")
    assumptions = row.get("assumptions")
    if not (isinstance(assumptions, list) and all(isinstance(a, str) for a in assumptions)):
        errors.append("assumptions must be a list of strings")
    return errors


def _row_values(row: dict[str, Any]) -> list[str]:
    errors = _literal_list(row.get("expected"), "expected", required=True)
    errors += _literal_list(row.get("probes"), "probes", required=False)
    if not errors and set(_keys(row.get("expected"))) & set(_keys(row.get("probes"))):
        errors.append("probes must not repeat an expected value")
    return errors


def _row(row: object, row_id_re: re.Pattern[str]) -> list[str]:
    if not isinstance(row, dict):
        return ["row must be a mapping"]
    value_errors = _row_values(row)
    return (
        _row_fields(row, row_id_re)
        + value_errors
        + _sources(row.get("sources"))
        + _codex(row.get("codex"), None if value_errors else row.get("expected"))
        + _dispute(row.get("dispute"), row.get("codex"))
    )


def validate(data: object, row_id_pattern: str) -> list[str]:
    """Every schema violation in *data*, as readable strings; [] when valid."""
    if not isinstance(data, dict):
        return ["record must be a mapping"]
    errors = _header(data) + _gates(data.get("gates")) + _cost(data.get("cost"))
    rows = data.get("rows")
    if not isinstance(rows, list) or not rows:
        return [*errors, "rows must be a non-empty list"]
    ids = [str(r.get("id")) for r in rows if isinstance(r, dict)]
    if len(ids) != len(set(ids)):
        errors.append("row ids must be unique")
    row_id_re = re.compile(row_id_pattern)
    for i, row in enumerate(rows):
        errors += [f"rows[{i}]: {e}" for e in _row(row, row_id_re)]
    return errors


def _parse_yaml(path: Path) -> object:
    """Parse with the config's duplicate-key-rejecting safe loader; errors become RecordError."""
    try:
        with path.open("rb") as handle:
            raw = handle.read(MAX_BYTES + 1)
        if len(raw) > MAX_BYTES:
            raise RecordError(f"{path}: record is too large (over {MAX_BYTES} bytes)")
        return config.load_unique_yaml(raw.decode("utf-8"), str(path))
    except config.ConfigError as exc:
        raise RecordError(str(exc)) from exc
    except (OSError, UnicodeDecodeError) as exc:
        raise RecordError(f"{path}: unreadable: {exc}") from exc


def load_record(path: Path, row_id_pattern: str) -> Record:
    if path.is_symlink():
        raise RecordError(f"{path}: record is a symlink")
    if not path.is_file():
        raise RecordError(f"{path}: record is not a regular file")
    data = _parse_yaml(path)
    errors = validate(data, row_id_pattern)
    if errors:
        raise RecordError(f"{path}: " + "; ".join(errors))
    assert isinstance(data, dict)  # noqa: S101 - validate() proved the shape
    if path.stem.isdigit() and int(path.stem) != data["issue"]:
        raise RecordError(
            f"{path}: the filename names issue {int(path.stem)} but the record says "
            f"issue {data['issue']}"
        )
    rows = tuple(
        Row(
            row_id=r["id"],
            expected=tuple(as_list(r["expected"]) or ()),
            probes=tuple(as_list(r.get("probes")) or ()),
            inputs=r["inputs"],
            dispute_status=r["dispute"]["status"],
            raw=r,
        )
        for r in data["rows"]
    )
    return Record(path, data["issue"], data["config_sha"], data["gates"], rows)
