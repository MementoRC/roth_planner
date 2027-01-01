"""Tax year 2026 acceptance for the Form 1040 PDF parser (synthetic text only).

Layout modelled on the IRS DRAFT 2026 Form 1040: new line 11b and the split of
line 24 into 24a / 24b / 24c.
"""

from __future__ import annotations

import pytest

from engine.tax_return_pdf import (
    ANCHORS,
    SUPPORTED_YEARS,
    Form1040ParseError,
    parse_form_1040_text,
)

_F1040_2026 = """\
Form 1040 (2026)  U.S. Individual Income Tax Return

2a  Tax-exempt interest . .  2a  1,000   b  Taxable interest  2b  200
3a  Qualified dividends . .  3a  300   b  Ordinary dividends  3b  400
6   Social security benefits  6b  0
11a  Subtract line 10 from line 9. This is your adjusted gross income  123,000
11b  Amount from line 11a  11b  77,777
"""

_SCH1 = "Schedule 1  (Form 1040)   Additional Income and Adjustments\n"

_PAGE2_2026 = """\
Form 1040 (2026) Page 2
23 Other taxes, including self-employment tax, from Schedule 2, line 21 . . . 23 0.
24a Add lines 22 and 23. This is your total tax . . . . . . . . 24a 30,000.
24b Amount from Form 1062, line 15 . . . . . . . . 24b 5,000.
24c Add lines 24a and 24b . . . . . . . . . . . . . . . 24c 35,000.
"""


def test_tax_return_pdf_2026_is_supported() -> None:
    assert 2026 in SUPPORTED_YEARS
    assert 2026 in ANCHORS


def test_tax_return_pdf_2026_parses() -> None:
    rec = parse_form_1040_text([_F1040_2026, _SCH1])
    assert rec.tax_year == 2026
    assert rec.tax_exempt_interest == pytest.approx(1_000.0)
    assert rec.qualified_dividends == pytest.approx(300.0)
    assert rec.ordinary_dividends == pytest.approx(400.0)


def test_tax_return_pdf_2026_line_11b_does_not_disturb_agi() -> None:
    rec = parse_form_1040_text([_F1040_2026, _SCH1])
    assert rec.agi == pytest.approx(123_000.0)


def test_tax_return_pdf_2026_total_tax_reads_line_24c() -> None:
    rec = parse_form_1040_text([_F1040_2026, _PAGE2_2026, _SCH1])
    assert rec.total_federal_tax == pytest.approx(35_000.0)


def test_tax_return_pdf_2026_total_tax_not_24a_when_24c_missing() -> None:
    page2 = "\n".join(ln for ln in _PAGE2_2026.splitlines() if "24c" not in ln) + "\n"
    rec = parse_form_1040_text([_F1040_2026, page2, _SCH1])
    assert rec.total_federal_tax == 0.0


def test_tax_return_pdf_2026_total_tax_amount_wrapped_to_next_line() -> None:
    page2 = "Form 1040 (2026) Page 2\n24c Add lines 24a and 24b . . . . . . . . 24c\n35,000.\n"
    rec = parse_form_1040_text([_F1040_2026, page2, _SCH1])
    assert rec.total_federal_tax == pytest.approx(35_000.0)


def test_tax_return_pdf_2026_neighbour_tokens_after_label_not_taken() -> None:
    page2 = (
        "Form 1040 (2026) Page 2\nAdd lines 24a and 24b . . 24a 30,000. 24b 5,000. 24c 35,000.\n"
    )
    rec = parse_form_1040_text([_F1040_2026, page2, _SCH1])
    assert rec.total_federal_tax == pytest.approx(35_000.0)


def test_tax_return_pdf_2026_only_24a_24b_after_label_is_not_total() -> None:
    page2 = "Form 1040 (2026) Page 2\nAdd lines 24a and 24b . . 24a 30,000. 24b 5,000.\n"
    rec = parse_form_1040_text([_F1040_2026, page2, _SCH1])
    assert rec.total_federal_tax == 0.0


def test_tax_return_pdf_2026_blank_24c_does_not_read_next_row_line_number() -> None:
    page2 = (
        "Form 1040 (2026) Page 2\n"
        "24c Add lines 24a and 24b . . . . . . . 24c\n"
        "25 Federal income tax withheld from:\n"
    )
    rec = parse_form_1040_text([_F1040_2026, page2, _SCH1])
    assert rec.total_federal_tax == 0.0


def test_tax_return_pdf_2026_missing_24c_marker_does_not_cross_rows() -> None:
    page2 = "Form 1040 (2026) Page 2\nAdd lines 24a and 24b . . . . Check line 24c\n9,500.\n"
    rec = parse_form_1040_text([_F1040_2026, page2, _SCH1])
    assert rec.total_federal_tax == pytest.approx(9_500.0)
    page2 = "Form 1040 (2026) Page 2\nAdd lines 24a and 24b . . . .\nCheck line 24c\n9,500.\n"
    rec = parse_form_1040_text([_F1040_2026, page2, _SCH1])
    assert rec.total_federal_tax == 0.0


@pytest.mark.parametrize("wrapped", ["35", "35 Other text"])
def test_tax_return_pdf_2026_wrapped_non_money_rejected(wrapped: str) -> None:
    page2 = f"Form 1040 (2026) Page 2\nAdd lines 24a and 24b . . 24c\n{wrapped}\n"
    rec = parse_form_1040_text([_F1040_2026, page2, _SCH1])
    assert rec.total_federal_tax == 0.0


def test_tax_return_pdf_2025_total_tax_anchor_unchanged() -> None:
    assert ANCHORS[2025]["total_federal_tax"]["line"] == "24"
    assert ANCHORS[2026]["total_federal_tax"]["line"] == "24c"


def test_tax_return_pdf_unsupported_year_still_rejected() -> None:
    pages = ["Form 1040 (2019)  U.S. Individual Income Tax Return\n11  100,000"]
    with pytest.raises(Form1040ParseError, match="2019.*not supported"):
        parse_form_1040_text(pages)
