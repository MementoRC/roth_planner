"""Per-row PR comment: quote first, 3 lines max, all record text escaped."""

from __future__ import annotations

import dataclasses
from pathlib import Path
from typing import Any

import pytest

from scripts.acceptance_gate import comment, record
from tests import acceptance_gate_helpers as h

URL = "https://github.com/example/repo/issues/9001#issuecomment-1"
ZW = "\u200b"


def _rec(tmp_path: Path, issue: int = 9001, **gates: Any) -> record.Record:
    data = h.record_data(issue=issue, rows=[h.row_data(**gates)])
    return record.load_record(h.write_record(tmp_path, issue, data), h.ROW_ID)


def _quoted(row: record.Row, quote: str) -> record.Row:
    source = {**row.raw["sources"][0], "quote": quote}
    return dataclasses.replace(row, raw={**row.raw, "sources": [source]})


def test_three_lines_quote_first(tmp_path: Path) -> None:
    text = comment.row_comment(_rec(tmp_path).rows[0], "assertion")
    assert text.splitlines() == [
        '> "The result is twice the number." (Synthetic Handbook \\(2026\\), section 1, table A)',
        "**D1a** expects \\$42: 21 doubled is 42, so \\$42; red at base: assertion",
        "Codex: quotes agree, values agree; dispute: none",
    ]


def test_long_text_is_clipped_with_a_marker(tmp_path: Path) -> None:
    source = {"locator": "L", "quote": "word\n" * 200, "retrieved": "2026-11-27"}
    text = comment.row_comment(_rec(tmp_path, sources=[source]).rows[0], None)
    lines = text.splitlines()
    assert len(lines) == 3
    assert lines[0] == '> "' + "word " * 32 + '...[truncated]" (L)'


def test_markup_in_a_quote_is_inert(tmp_path: Path) -> None:
    nasty = "hi @bob <b>x</b> ![i](http://e.co/p) `c` | z #12\n```\n| a |"
    row = _quoted(_rec(tmp_path).rows[0], nasty)
    line = comment.row_comment(row, None).splitlines()[0]
    assert line == (
        f'> "hi @{ZW}bob &lt;b&gt;x&lt;/b&gt; \\!\\[i\\]\\(http&#58;//e.co/p\\) '
        '\\`c\\` \\| z &#35;12 \\`\\`\\` \\| a \\|" '
        "(Synthetic Handbook \\(2026\\), section 1, table A)"
    )


def test_only_comment_urls_render_as_links(tmp_path: Path) -> None:
    row = _rec(tmp_path).rows[0]
    bad = "https://evil.example/x) ![p](https://evil.example/i.png"
    ruled: dict[str, Any] = {"status": "ruled", "ruling": "<i>ok</i>", "ruled_by": "owner"}
    good = dataclasses.replace(
        row,
        dispute_status="ruled",
        raw={**row.raw, "dispute": {**ruled, "issue_comment_url": URL}},
    )
    evil = dataclasses.replace(
        row,
        dispute_status="ruled",
        raw={**row.raw, "dispute": {**ruled, "issue_comment_url": bad}},
    )
    tail = "Codex: quotes agree, values agree; dispute: ruled"
    assert comment.row_comment(good, None).splitlines()[2] == (
        f'{tail} "&lt;i&gt;ok&lt;/i&gt;" ([comment]({URL}))'
    )
    assert comment.row_comment(evil, None).splitlines()[2] == (
        f'{tail} "&lt;i&gt;ok&lt;/i&gt;" (unverified link: https&#58;//evil.example/x\\) '
        "\\!\\[p\\]\\(https&#58;//evil.example/i.png)"
    )


def test_malformed_row_is_an_error_entry(tmp_path: Path) -> None:
    row = dataclasses.replace(_rec(tmp_path).rows[0], raw={"sources": "nope"})
    assert comment.row_comment(row, None) == "**D1a** error: malformed row; no comment rendered"


def test_findings_are_escaped_on_line_three(tmp_path: Path) -> None:
    row = _rec(tmp_path).rows[0]
    text = comment.row_comment(row, None, [{"b": "@x", "a": "<y>"}, "plain"])
    assert text.splitlines()[2] == (
        "Codex: quotes agree, values agree; dispute: none; "
        f"findings: a=&lt;y&gt;, b=@{ZW}x \\| plain"
    )


def test_body_has_a_marker_and_one_block_per_row(tmp_path: Path) -> None:
    rec = _rec(tmp_path)
    expected = comment.MARKER + "\n" + comment.row_comment(rec.rows[0], "assertion")
    assert comment.body([rec], {"D1a": "assertion"}) == expected


def test_body_passes_record_findings_to_each_row(tmp_path: Path) -> None:
    data = h.record_data()
    data["gates"] = {**data["gates"], "findings": [{"k": "v"}]}
    rec = record.load_record(h.write_record(tmp_path, 9001, data), h.ROW_ID)
    expected = comment.MARKER + "\n" + comment.row_comment(rec.rows[0], None, [{"k": "v"}])
    assert comment.body([rec], {}) == expected
    assert expected.endswith("; findings: k=v")


def test_body_order_is_stable_by_issue_then_row(tmp_path: Path) -> None:
    late = _rec(tmp_path, issue=9002, id="D2a")
    early = _rec(tmp_path, issue=9001)
    expected = (
        comment.MARKER
        + "\n"
        + comment.row_comment(early.rows[0], None)
        + "\n\n"
        + comment.row_comment(late.rows[0], None)
    )
    assert comment.body([late, early], {}) == expected
    assert comment.body([early, late], {}) == expected


def test_body_is_capped_with_an_omitted_footer(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    first = _rec(tmp_path, issue=9001)
    second = _rec(tmp_path, issue=9002, id="D2a")
    one = comment.row_comment(first.rows[0], None)
    monkeypatch.setattr(comment, "MAX_BODY", len(comment.MARKER) + 1 + len(one) + 120)
    assert comment.body([second, first], {}) == (
        comment.MARKER + "\n" + one + "\n\n... 1 more row(s) omitted"
    )
