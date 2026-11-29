"""Derivation-record schema (spec 2026-11-27 Sec 4 Output)."""

from __future__ import annotations

import datetime as dt
from pathlib import Path
from typing import Any

import pytest

from scripts.acceptance_gate import config, record
from tests import acceptance_gate_helpers as h

_GATES = {"framing_lint": "pass", "findings": [], "intent_check": "ok", "note": ""}
_SOURCE = {"locator": "L", "quote": "Q", "retrieved": "2026-11-27"}
_CODEX = {"quotes": [], "expected": ["$42"], "quote_agree": True, "value_agree": True}
_DISPUTE = {"status": "none", "ruling": None, "ruled_by": None, "issue_comment_url": None}
_NO_AGREE = {"quotes": ["x"], "expected": ["$40"], "quote_agree": True, "value_agree": False}
_OWNER_OVERRIDE = {"override_by": "owner", "comment_url": h.COMMENT_URL}
_COST_MSG = "cost needs tokens, wall_clock_minutes and web_fetches, all >= 0"
_DATE_MSG = "rows[0]: sources[0].retrieved must be a YYYY-MM-DD date"
_SOURCE_MSG = "rows[0]: sources[0] needs a locator and a quote"
_LITERAL_MSG = "must be a money or percent literal, or a non-empty list of them"
_INPUTS_MSG = "rows[0]: inputs must be a non-empty mapping with non-empty string keys"
_RULED_ONLY_MSG = (
    "rows[0]: dispute.ruling, ruled_by and issue_comment_url must be empty unless ruled"
)


def _errors(data: object) -> list[str]:
    return record.validate(data, h.ROW_ID)


def _row_record(**row: Any) -> dict[str, Any]:
    return h.record_data(rows=[h.row_data(**row)])


def test_valid_record_loads(tmp_path: Path) -> None:
    loaded = record.load_record(h.write_record(tmp_path, 9001, h.record_data()), h.ROW_ID)
    assert loaded.issue == 9001
    assert [r.row_id for r in loaded.rows] == ["D1a"]
    assert loaded.rows[0].expected == ("$42",)
    assert loaded.rows[0].dispute_status == "none"


def test_scalar_expected_becomes_a_list(tmp_path: Path) -> None:
    data = h.record_data(rows=[h.row_data(expected="$42")])
    loaded = record.load_record(h.write_record(tmp_path, 9001, data), h.ROW_ID)
    assert loaded.rows[0].expected == ("$42",)


def test_a_ruled_row_with_an_owner_comment_is_valid() -> None:
    dispute = {
        "status": "ruled",
        "ruling": "oracle derivation",
        "ruled_by": "owner",
        "issue_comment_url": h.COMMENT_URL,
    }
    assert _errors(_row_record(codex=_NO_AGREE, dispute=dispute)) == []


@pytest.mark.parametrize(
    ("url", "matches"),
    [
        (h.COMMENT_URL, True),
        ("https://github.com/example/repo/pull/7#discussion_r12", True),
        ("https://github.com/example/repo/issues/9001#issuecomment-١", False),
        ("https://github.com/example/repo/issues/٩#issuecomment-1", False),
        ("https://github.com/../repo/issues/1#issuecomment-1", False),
        ("https://github.com/example/../issues/1#issuecomment-1", False),
        ("https://github.com/./repo/issues/1#issuecomment-1", False),
        ("https://github.com/.x/..y/issues/1#issuecomment-1", True),
    ],
)
def test_comment_url_is_ascii_and_has_no_dot_segments(url: str, matches: bool) -> None:
    assert (record.COMMENT_URL_RE.fullmatch(url) is not None) is matches


def test_an_owner_override_is_valid() -> None:
    gates = {**_GATES, "framing_lint": "fail", "override": _OWNER_OVERRIDE}
    assert _errors(h.record_data(gates=gates)) == []


def test_findings_may_be_mappings() -> None:
    gates = {**_GATES, "findings": [{"line": 7, "rule": "numeric_expected_value", "text": "x"}]}
    assert _errors(h.record_data(gates=gates)) == []


def test_a_disputed_row_with_no_ruling_is_valid() -> None:
    dispute = {**_DISPUTE, "status": "disputed"}
    assert _errors(_row_record(codex=_NO_AGREE, dispute=dispute)) == []


def test_a_date_value_for_retrieved_is_valid() -> None:
    source = {**_SOURCE, "retrieved": dt.date(2026, 11, 27)}
    assert _errors(_row_record(sources=[source])) == []


@pytest.mark.parametrize(
    ("data", "expected_errors"),
    [
        (h.record_data(config_sha="abc"), ["config_sha must be a 40-hex commit SHA"]),
        (h.record_data(issue=0), ["issue must be a positive integer"]),
        (
            h.record_data(gates={**_GATES, "framing_lint": "maybe"}),
            ["gates.framing_lint must be pass or fail"],
        ),
        (
            h.record_data(gates={**_GATES, "override": {"override_by": "owner"}}),
            ["gates.override.comment_url must be a GitHub comment URL"],
        ),
        (
            h.record_data(gates={**_GATES, "override": {**_OWNER_OVERRIDE, "override_by": "bot"}}),
            ["gates.override.override_by must be 'owner'"],
        ),
        (
            h.record_data(cost={"tokens": -1, "wall_clock_minutes": 1, "web_fetches": 0}),
            [_COST_MSG],
        ),
        (h.record_data(rows=[]), ["rows must be a non-empty list"]),
        (h.record_data(rows=[h.row_data(), h.row_data()]), ["row ids must be unique"]),
        (_row_record(id="row-1"), [f"rows[0]: id must match {h.ROW_ID}"]),
        (_row_record(expected=["42"]), [f"rows[0]: expected {_LITERAL_MSG}"]),
        (_row_record(probes=["$42"]), ["rows[0]: probes must not repeat an expected value"]),
        (_row_record(sources=[]), ["rows[0]: sources must be a non-empty list"]),
        (_row_record(sources=[{**_SOURCE, "retrieved": "yesterday"}]), [_DATE_MSG]),
        (
            _row_record(codex={**_CODEX, "expected": ["$40"]}),
            ["rows[0]: codex.value_agree is true but codex.expected differs from expected"],
        ),
        (
            _row_record(codex={**_CODEX, "quote_agree": False}),
            ["rows[0]: codex disagrees, so dispute.status cannot be none"],
        ),
        (
            _row_record(dispute={"status": "ruled", "ruling": "x", "ruled_by": "owner"}),
            ["rows[0]: dispute.issue_comment_url must be a GitHub comment URL"],
        ),
        (h.record_data(schema=2), ["schema must be 1"]),
        ("not a mapping", ["record must be a mapping"]),
        (["a"], ["record must be a mapping"]),
    ],
)
def test_schema_violations_are_reported(data: object, expected_errors: list[str]) -> None:
    assert _errors(data) == expected_errors


@pytest.mark.parametrize(
    ("data", "expected_errors"),
    [
        (h.record_data(extra=1), ["record: unknown key(s) extra"]),
        (h.record_data(gates={**_GATES, "extra": 1}), ["gates: unknown key(s) extra"]),
        (
            h.record_data(gates={**_GATES, "override": {**_OWNER_OVERRIDE, "x": 1}}),
            ["gates.override: unknown key(s) x"],
        ),
        (
            h.record_data(cost={"tokens": 1, "wall_clock_minutes": 1, "web_fetches": 0, "x": 1}),
            ["cost: unknown key(s) x"],
        ),
        (_row_record(extra=1), ["rows[0]: row: unknown key(s) extra"]),
        (_row_record(sources=[{**_SOURCE, "x": 1}]), ["rows[0]: sources[0]: unknown key(s) x"]),
        (_row_record(codex={**_CODEX, "x": 1}), ["rows[0]: codex: unknown key(s) x"]),
        (_row_record(dispute={**_DISPUTE, "x": 1}), ["rows[0]: dispute: unknown key(s) x"]),
        (h.record_data(schema=True), ["schema must be 1"]),
        (h.record_data(issue=True), ["issue must be a positive integer"]),
        (
            h.record_data(cost={"tokens": True, "wall_clock_minutes": 1, "web_fetches": 0}),
            [_COST_MSG],
        ),
        (
            _row_record(codex={**_CODEX, "quote_agree": "yes", "value_agree": "yes"}),
            [
                "rows[0]: codex.quote_agree and codex.value_agree must be booleans",
                "rows[0]: codex disagrees, so dispute.status cannot be none",
            ],
        ),
        (
            _row_record(sources=[{**_SOURCE, "retrieved": dt.datetime(2026, 11, 27, 1, 2)}]),
            [_DATE_MSG],
        ),
        (_row_record(sources=[{**_SOURCE, "retrieved": "20261127"}]), [_DATE_MSG]),
        (_row_record(sources=[{**_SOURCE, "retrieved": "2026-W48-5"}]), [_DATE_MSG]),
        (_row_record(sources=[{**_SOURCE, "locator": ""}]), [_SOURCE_MSG]),
        (_row_record(sources=[{**_SOURCE, "quote": "  "}]), [_SOURCE_MSG]),
        (_row_record(sources=[{**_SOURCE, "locator": 5}]), [_SOURCE_MSG]),
        (_row_record(inputs={"": "1"}), [_INPUTS_MSG]),
        (_row_record(inputs={1: "1"}), [_INPUTS_MSG]),
        (
            h.record_data(gates={**_GATES, "findings": [""]}),
            ["gates.findings must be a list of non-empty mappings"],
        ),
        (
            _row_record(codex={**_CODEX, "quotes": [1]}),
            ["rows[0]: codex.quotes must be a list of non-empty strings"],
        ),
        (_row_record(expected=[" $42"]), [f"rows[0]: expected {_LITERAL_MSG}"]),
        (_row_record(probes=["$7 "]), [f"rows[0]: probes {_LITERAL_MSG}"]),
        (_row_record(dispute={**_DISPUTE, "ruling": "x"}), [_RULED_ONLY_MSG]),
        (
            _row_record(
                codex=_NO_AGREE,
                dispute={**_DISPUTE, "status": "disputed", "ruled_by": "owner"},
            ),
            [_RULED_ONLY_MSG],
        ),
    ],
)
def test_untrusted_shapes_are_rejected(data: object, expected_errors: list[str]) -> None:
    assert _errors(data) == expected_errors


def test_load_raises_with_the_path(tmp_path: Path) -> None:
    path = h.write_record(tmp_path, 9001, h.record_data(config_sha="abc"))
    with pytest.raises(record.RecordError, match="9001.yaml"):
        record.load_record(path, h.ROW_ID)


def test_a_record_whose_filename_names_another_issue_is_rejected(tmp_path: Path) -> None:
    path = h.write_record(tmp_path, 9002, h.record_data(issue=9001))
    with pytest.raises(record.RecordError, match="filename names issue 9002.*issue 9001"):
        record.load_record(path, h.ROW_ID)


def test_a_symlinked_record_is_rejected(tmp_path: Path) -> None:
    real = h.write_record(tmp_path, 9001, h.record_data())
    link = real.with_name("9002.yaml")
    link.symlink_to(real)
    with pytest.raises(record.RecordError, match="symlink"):
        record.load_record(link, h.ROW_ID)


def test_a_directory_is_not_a_record(tmp_path: Path) -> None:
    (tmp_path / "9001.yaml").mkdir()
    with pytest.raises(record.RecordError, match="not a regular file"):
        record.load_record(tmp_path / "9001.yaml", h.ROW_ID)


def test_an_oversized_record_is_rejected(tmp_path: Path) -> None:
    path = tmp_path / "9001.yaml"
    path.write_text("a: 1\n" + "# pad\n" * 50_000, encoding="utf-8")
    with pytest.raises(record.RecordError, match="too large"):
        record.load_record(path, h.ROW_ID)


def test_duplicate_yaml_keys_are_rejected(tmp_path: Path) -> None:
    path = h.write_record(tmp_path, 9001, h.record_data())
    path.write_text(path.read_text(encoding="utf-8") + "issue: 9002\n", encoding="utf-8")
    with pytest.raises(record.RecordError, match=r"9001\.yaml: duplicate key 'issue'"):
        record.load_record(path, h.ROW_ID)


@pytest.mark.parametrize(
    "text",
    ["a: [unclosed\n", "d: 2026-13-45\n", "a: " + "[" * 5000 + "]" * 5000 + "\n"],
    ids=["syntax", "impossible-date", "deep-nesting"],
)
def test_unparseable_yaml_is_a_record_error(tmp_path: Path, text: str) -> None:
    path = tmp_path / "9001.yaml"
    path.write_text(text, encoding="utf-8")
    with pytest.raises(record.RecordError, match=r"9001\.yaml: invalid YAML"):
        record.load_record(path, h.ROW_ID)


def test_load_unique_yaml_labels_its_errors() -> None:
    with pytest.raises(config.ConfigError, match=r"^my label: duplicate key 'a'"):
        config.load_unique_yaml("a: 1\na: 2\n", "my label")
    with pytest.raises(config.ConfigError, match=r"^my label: unhashable"):
        config.load_unique_yaml("? [a]\n: 1\n", "my label")
    assert config.load_unique_yaml("a: 1\n", "x") == {"a": 1}
