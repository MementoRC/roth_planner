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
        f'> "hi @{ZW}bob &lt;b&gt;x&lt;/b&gt; \\!\\[i\\]\\(http:{ZW}//e.co/p\\) '
        f'\\`c\\` \\| z #{ZW}12 \\`\\`\\` \\| a \\|" '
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
        f'{tail} "&lt;i&gt;ok&lt;/i&gt;" (unverified link: https:{ZW}//evil.example/x\\) '
        f"\\!\\[p\\]\\(https:{ZW}//evil.example/i.png)"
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
    assert comment.body([rec], {(9001, "D1a"): "assertion"}) == expected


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


LOCATOR = "(Synthetic Handbook \\(2026\\), section 1, table A)"
OMITTED = "... 1 more row(s) omitted"
ERROR = "**D1a** error: malformed row; no comment rendered"


def _line(tmp_path: Path, quote: str) -> str:
    row = _quoted(_rec(tmp_path).rows[0], quote)
    return comment.row_comment(row, None).splitlines()[0]


def _wrapped(text: str) -> str:
    return f'> "{text}" {LOCATOR}'


def _multi(root: Path, ids: list[str], issue: int = 9001) -> record.Record:
    data = h.record_data(issue=issue, rows=[h.row_data(id=i) for i in ids])
    return record.load_record(h.write_record(root, issue, data), h.ROW_ID)


def _disputed_row(tmp_path: Path, status: str) -> record.Row:
    row = _rec(tmp_path).rows[0]
    dispute = {
        "status": status,
        "ruling": "r",
        "ruled_by": "owner",
        "issue_comment_url": URL,
    }
    return dataclasses.replace(row, dispute_status=status, raw={**row.raw, "dispute": dispute})


class _Boom:
    def __str__(self) -> str:
        raise ValueError("boom")


def test_github_issue_prefixes_keep_case_and_are_broken(tmp_path: Path) -> None:
    assert _line(tmp_path, "GH-1 and gh-12 and gh-x") == _wrapped(
        f"GH{ZW}-1 and gh{ZW}-12 and gh-x"
    )


def test_long_hex_runs_are_broken_every_six_characters(tmp_path: Path) -> None:
    assert _line(tmp_path, "abcdef 0123456789abcdef abcdef0") == _wrapped(
        f"abcdef 012345{ZW}6789ab{ZW}cdef abcdef{ZW}0"
    )


def test_www_is_escaped_in_any_case(tmp_path: Path) -> None:
    assert _line(tmp_path, "www.a WWW.b Www.c") == _wrapped("www\\.a WWW\\.b Www\\.c")


def test_references_and_emoji_codes_are_broken_with_a_zero_width_space(tmp_path: Path) -> None:
    assert _line(tmp_path, "#12 :+1: owner/repo#1") == _wrapped(
        f"#{ZW}12 :{ZW}+1:{ZW} owner/repo#{ZW}1"
    )


def test_a_mid_escape_clip_leaves_no_partial_entity(tmp_path: Path) -> None:
    assert _line(tmp_path, "<" * 200) == _wrapped("&lt;" * 160 + "...[truncated]")


def test_unprintable_and_separator_characters_are_flattened(tmp_path: Path) -> None:
    assert _line(tmp_path, "a b c\rd\x00e‮f") == _wrapped("a b c d e f")


def test_a_zero_width_space_in_the_input_is_flattened(tmp_path: Path) -> None:
    assert _line(tmp_path, f"a{ZW}b @{ZW}c") == _wrapped(f"a b @{ZW} c")


def test_ampersand_star_underscore_tilde_backslash_are_escaped(tmp_path: Path) -> None:
    assert _line(tmp_path, "&*_~\\") == _wrapped("&amp;\\*\\_\\~\\\\")


@pytest.mark.parametrize("codex", ["nope", None])
def test_a_malformed_codex_block_is_an_error_entry(tmp_path: Path, codex: object) -> None:
    row = _rec(tmp_path).rows[0]
    raw = {k: v for k, v in row.raw.items() if k != "codex"}
    if codex is not None:
        raw["codex"] = codex
    assert comment.row_comment(dataclasses.replace(row, raw=raw), None) == ERROR


def test_findings_with_colliding_keys_do_not_raise(tmp_path: Path) -> None:
    text = comment.row_comment(_rec(tmp_path).rows[0], None, [{1: "a", "1": 2}])
    assert text.splitlines()[2] == (
        "Codex: quotes agree, values agree; dispute: none; findings: 1=2, 1=a"
    )


def test_a_row_that_raises_becomes_an_error_and_the_comment_survives(tmp_path: Path) -> None:
    bad = dataclasses.replace(_rec(tmp_path / "x", issue=9001), gates={"findings": [_Boom()]})
    good = _rec(tmp_path / "y", issue=9002, id="D2a")
    assert comment.body([good, bad], {}) == (
        comment.MARKER + "\n" + ERROR + "\n\n" + comment.row_comment(good.rows[0], None)
    )


def test_kinds_are_keyed_by_issue_and_row_id(tmp_path: Path) -> None:
    first = _rec(tmp_path / "x", issue=9001)
    second = _rec(tmp_path / "y", issue=9002)
    kinds = {(9002, "D1a"): "assertion"}
    assert comment.body([first, second], kinds) == (
        comment.MARKER
        + "\n"
        + comment.row_comment(first.rows[0], None)
        + "\n\n"
        + comment.row_comment(second.rows[0], "assertion")
    )


def test_a_hostile_red_at_base_kind_is_inert_in_the_body(tmp_path: Path) -> None:
    """The red-at-base JSON is produced by PR code; its kind text must not render as markup."""
    hostile = "<img src=x onerror=1> @owner [x](http://e.co) #7 ```"
    text = comment.body([_rec(tmp_path)], {(9001, "D1a"): hostile})
    assert "<img" not in text
    assert "@owner" not in text
    assert "](http" not in text
    assert "#7" not in text


def test_a_first_row_bigger_than_the_cap_leaves_only_the_footer(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(comment, "MAX_BODY", 100)
    assert comment.body([_rec(tmp_path)], {}) == comment.MARKER + "\n" + OMITTED


def test_rows_in_one_record_sort_naturally(tmp_path: Path) -> None:
    rec = _multi(tmp_path, ["D10a", "D2a", "D1a"])
    by_id = {row.row_id: comment.row_comment(row, None) for row in rec.rows}
    assert comment.body([rec], {}) == (
        comment.MARKER + "\n" + "\n\n".join(by_id[i] for i in ["D1a", "D2a", "D10a"])
    )


def test_records_with_the_same_issue_tie_break_on_path(tmp_path: Path) -> None:
    in_b = _multi(tmp_path / "b", ["D1a"])
    in_a = _multi(tmp_path / "a", ["D9a"])
    expected = (
        comment.MARKER
        + "\n"
        + comment.row_comment(in_a.rows[0], None)
        + "\n\n"
        + comment.row_comment(in_b.rows[0], None)
    )
    assert comment.body([in_b, in_a], {}) == expected


def test_a_ruling_renders_only_for_a_ruled_row(tmp_path: Path) -> None:
    tail = "Codex: quotes agree, values agree; dispute: "
    ruled = comment.row_comment(_disputed_row(tmp_path, "ruled"), None).splitlines()[2]
    open_ = comment.row_comment(_disputed_row(tmp_path, "disputed"), None).splitlines()[2]
    assert ruled == f'{tail}ruled "r" ([comment]({URL}))'
    assert open_ == f"{tail}disputed"


def test_ruling_arithmetic_and_findings_are_clipped(tmp_path: Path) -> None:
    row = _disputed_row(tmp_path, "ruled")
    dispute = {**row.raw["dispute"], "ruling": "z" * 150}
    row = dataclasses.replace(row, raw={**row.raw, "dispute": dispute, "arithmetic": "z" * 150})
    lines = comment.row_comment(row, None, ["z" * 200]).splitlines()
    marker = "...[truncated]"
    assert lines[1] == f"**D1a** expects \\$42: {'z' * 100}{marker}"
    assert lines[2] == (
        f'Codex: quotes agree, values agree; dispute: ruled "{"z" * 100}{marker}" '
        f"([comment]({URL})); findings: {'z' * 160}{marker}"
    )


def _with_ids(rec: record.Record, ids: list[str]) -> record.Record:
    rows = tuple(dataclasses.replace(rec.rows[0], row_id=i) for i in ids)
    return dataclasses.replace(rec, rows=rows)


def _expected_body(rec: record.Record, ids: list[str]) -> str:
    by_id = {row.row_id: comment.row_comment(row, None) for row in rec.rows}
    return comment.MARKER + "\n" + "\n\n".join(by_id[i] for i in ids)


def test_a_huge_digit_row_id_does_not_raise_and_sorts_after_a_small_one(tmp_path: Path) -> None:
    huge = "I" + "9" * 5000 + "a"
    rec = _with_ids(_rec(tmp_path), [huge, "I2a"])
    assert comment.body([rec], {}) == _expected_body(rec, ["I2a", huge])


def test_leading_zero_ids_order_the_same_whatever_the_input_order(tmp_path: Path) -> None:
    rec = _with_ids(_rec(tmp_path), ["D1a", "D01a"])
    flipped = dataclasses.replace(rec, rows=tuple(reversed(rec.rows)))
    expected = _expected_body(rec, ["D01a", "D1a"])
    assert comment.body([rec], {}) == expected
    assert comment.body([flipped], {}) == expected


def test_a_mixed_case_hex_run_is_broken(tmp_path: Path) -> None:
    assert _line(tmp_path, "DeadBeef12") == _wrapped(f"DeadBe{ZW}ef12")


def test_hex_runs_next_to_colon_and_hash_are_broken(tmp_path: Path) -> None:
    assert _line(tmp_path, "abcdef0:#1234567") == _wrapped(f"abcdef{ZW}0:{ZW}#{ZW}123456{ZW}7")


def test_a_mixed_case_gh_prefix_is_broken(tmp_path: Path) -> None:
    assert _line(tmp_path, "Gh-1") == _wrapped(f"Gh{ZW}-1")


def test_mailto_and_at_signs_are_broken(tmp_path: Path) -> None:
    assert _line(tmp_path, "mailto:x@y") == _wrapped(f"mailto:{ZW}x@{ZW}y")


def test_a_lone_angle_bracket_is_an_entity(tmp_path: Path) -> None:
    assert _line(tmp_path, ">") == _wrapped("&gt;")


def test_a_double_dot_after_www_keeps_the_second_dot(tmp_path: Path) -> None:
    assert _line(tmp_path, "www..") == _wrapped("www\\..")


def test_an_error_entry_escapes_its_row_id(tmp_path: Path) -> None:
    row = dataclasses.replace(_rec(tmp_path).rows[0], row_id="D1_a*", raw={})
    assert comment.row_comment(row, None) == (
        "**D1\\_a\\*** error: malformed row; no comment rendered"
    )
