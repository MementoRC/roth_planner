"""Derivation-record schema (spec 2026-11-27 Sec 4 Output)."""

from __future__ import annotations

from pathlib import Path
from typing import Any

import pytest

from scripts.acceptance_gate import record
from tests import acceptance_gate_helpers as h

_GATES = {"framing_lint": "pass", "findings": [], "intent_check": "ok", "note": ""}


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
    row = h.row_data(
        codex={"quotes": ["x"], "expected": ["$40"], "quote_agree": True, "value_agree": False},
        dispute={
            "status": "ruled",
            "ruling": "oracle derivation",
            "ruled_by": "owner",
            "issue_comment_url": h.COMMENT_URL,
        },
    )
    assert record.validate(h.record_data(rows=[row]), h.ROW_ID) == []


def test_an_owner_override_is_valid() -> None:
    gates = {
        **_GATES,
        "framing_lint": "fail",
        "override": {"override_by": "owner", "comment_url": h.COMMENT_URL},
    }
    assert record.validate(h.record_data(gates=gates), h.ROW_ID) == []


@pytest.mark.parametrize(
    ("data", "message"),
    [
        (h.record_data(config_sha="abc"), "config_sha"),
        (h.record_data(issue=0), "issue"),
        (h.record_data(gates={**_GATES, "framing_lint": "maybe"}), "framing_lint"),
        (h.record_data(gates={**_GATES, "override": {"override_by": "owner"}}), "comment_url"),
        (h.record_data(cost={"tokens": -1, "wall_clock_minutes": 1, "web_fetches": 0}), "cost"),
        (h.record_data(rows=[]), "rows must be a non-empty list"),
        (h.record_data(rows=[h.row_data(), h.row_data()]), "unique"),
        (h.record_data(rows=[h.row_data(id="row-1")]), "id must match"),
        (h.record_data(rows=[h.row_data(expected=["42"])]), "expected must be"),
        (h.record_data(rows=[h.row_data(probes=["$42"])]), "probes must not repeat"),
        (h.record_data(rows=[h.row_data(sources=[])]), "sources must be a non-empty list"),
        (
            h.record_data(
                rows=[
                    h.row_data(sources=[{"locator": "L", "quote": "Q", "retrieved": "yesterday"}])
                ]
            ),
            "retrieved",
        ),
        (
            h.record_data(
                rows=[
                    h.row_data(
                        codex={
                            "quotes": [],
                            "expected": ["$40"],
                            "quote_agree": True,
                            "value_agree": True,
                        }
                    )
                ]
            ),
            "value_agree is true",
        ),
        (
            h.record_data(
                rows=[
                    h.row_data(
                        codex={
                            "quotes": [],
                            "expected": ["$42"],
                            "quote_agree": False,
                            "value_agree": True,
                        }
                    )
                ]
            ),
            "dispute.status cannot be none",
        ),
        (
            h.record_data(
                rows=[h.row_data(dispute={"status": "ruled", "ruling": "x", "ruled_by": "owner"})]
            ),
            "issue_comment_url",
        ),
    ],
)
def test_schema_violations_are_reported(data: dict[str, Any], message: str) -> None:
    assert any(message in e for e in record.validate(data, h.ROW_ID))


def test_load_raises_with_the_path(tmp_path: Path) -> None:
    path = h.write_record(tmp_path, 9001, h.record_data(config_sha="abc"))
    with pytest.raises(record.RecordError, match="9001.yaml"):
        record.load_record(path, h.ROW_ID)


_SOURCE = {"locator": "L", "quote": "Q", "retrieved": "2026-11-27"}


@pytest.mark.parametrize(
    ("data", "message"),
    [
        (h.record_data(extra=1), "unknown key"),
        (h.record_data(gates={**_GATES, "extra": 1}), "gates: unknown key"),
        (
            h.record_data(
                gates={
                    **_GATES,
                    "override": {"override_by": "owner", "comment_url": h.COMMENT_URL, "x": 1},
                }
            ),
            "override: unknown key",
        ),
        (
            h.record_data(cost={"tokens": 1, "wall_clock_minutes": 1, "web_fetches": 0, "x": 1}),
            "cost: unknown key",
        ),
        (h.record_data(rows=[h.row_data(extra=1)]), "row: unknown key"),
        (
            h.record_data(rows=[h.row_data(sources=[{**_SOURCE, "x": 1}])]),
            "sources[0]: unknown key",
        ),
        (
            h.record_data(
                rows=[
                    h.row_data(
                        codex={
                            "quotes": [],
                            "expected": ["$42"],
                            "quote_agree": True,
                            "value_agree": True,
                            "x": 1,
                        }
                    )
                ]
            ),
            "codex: unknown key",
        ),
        (
            h.record_data(
                rows=[
                    h.row_data(
                        dispute={
                            "status": "none",
                            "ruling": None,
                            "ruled_by": None,
                            "issue_comment_url": None,
                            "x": 1,
                        }
                    )
                ]
            ),
            "dispute: unknown key",
        ),
        (h.record_data(schema=True), "schema must be 1"),
        (h.record_data(issue=True), "issue"),
        (h.record_data(cost={"tokens": True, "wall_clock_minutes": 1, "web_fetches": 0}), "cost"),
        (
            h.record_data(
                rows=[
                    h.row_data(
                        codex={
                            "quotes": [],
                            "expected": ["$42"],
                            "quote_agree": "yes",
                            "value_agree": "yes",
                        }
                    )
                ]
            ),
            "booleans",
        ),
    ],
)
def test_untrusted_shapes_are_rejected(data: dict[str, Any], message: str) -> None:
    assert any(message in e for e in record.validate(data, h.ROW_ID))


def test_a_symlinked_record_is_rejected(tmp_path: Path) -> None:
    real = h.write_record(tmp_path, 9001, h.record_data())
    link = real.with_name("9002.yaml")
    link.symlink_to(real)
    with pytest.raises(record.RecordError, match="symlink"):
        record.load_record(link, h.ROW_ID)


def test_duplicate_yaml_keys_are_rejected(tmp_path: Path) -> None:
    path = h.write_record(tmp_path, 9001, h.record_data())
    path.write_text(path.read_text(encoding="utf-8") + "issue: 9002\n", encoding="utf-8")
    with pytest.raises(record.RecordError, match="duplicate key"):
        record.load_record(path, h.ROW_ID)


def test_invalid_yaml_is_a_record_error(tmp_path: Path) -> None:
    path = tmp_path / "9001.yaml"
    path.write_text("a: [unclosed\n", encoding="utf-8")
    with pytest.raises(record.RecordError, match="invalid YAML"):
        record.load_record(path, h.ROW_ID)
