"""Framing lint of an issue's ## Behaviour section (spec Sec 3, Resolved A/Q)."""

from __future__ import annotations

from scripts.acceptance_gate import framing_lint

GOOD = """## Summary
A carried-over loss is ignored.

## Behaviour

Owner intent: I want last year's carried-over loss to lower this year's income.

Symptom: The carried-over loss from the prior return is ignored.

Inputs: A married couple under 65 with a conversion this year and a long-term loss carried
over from last year's return.

Expected outcome: This year's income and taxable income are lower than without the carryover,
and next year's carryover shrinks by the part used in 2026, per §1212(b)(1).

<!-- Owner decision lines may hold numbers, e.g. a threshold. -->
Owner decision: the carryover is entered as one figure of 10,000 for the pilot.

## Notes for the implementer
compute_headroom in scenario.py
"""

BAD = """## Behaviour

Symptom: `compute_headroom` ignores it.

Owner intent: I want it fixed.

Inputs: see scenario.py.

Expected outcome: MAGI = AGI - 3,000, so it falls by $3,000.
"""

MINIMAL = (
    "## Behaviour\nOwner intent: keep it low.\nSymptom: it is high.\nInputs: a couple.\n"
    "Expected outcome: it falls.\n"
)


def _rules(body: str) -> set[str]:
    return {f.rule for f in framing_lint.lint(body)}


def _at(body: str) -> list[tuple[int, str]]:
    return [(f.line, f.rule) for f in framing_lint.lint(body)]


def test_a_qualitative_behaviour_passes() -> None:
    assert framing_lint.lint(GOOD) == []


def test_formulas_names_code_and_numbers_are_rejected() -> None:
    assert {
        "code",
        "identifier",
        "file_name",
        "formula",
        "numeric_expected_value",
        "owner_intent_not_first",
    } <= _rules(BAD)


def test_numbers_only_on_tagged_owner_decision_lines() -> None:
    body = (
        "## Behaviour\nOwner intent: keep it low.\nSymptom: it is high.\nInputs: a couple.\n"
        "Expected outcome: it falls.\nOwner decision: the cap is 3,000.\nand it rises to 4,000 later\n"
    )
    findings = framing_lint.lint(body)
    assert [(f.line, f.rule) for f in findings] == [(7, "numeric_expected_value")]


def test_missing_section_and_labels() -> None:
    assert _rules("## Summary\nnothing\n") == {"missing_section"}
    assert "missing_label" in _rules("## Behaviour\nOwner intent: x\n")


def test_report_shape() -> None:
    report = framing_lint.report(BAD)
    assert report["framing_lint"] == "fail"
    assert {"line", "rule", "text"} <= set(report["findings"][0])


def test_hardening_homoglyph_heading_is_not_accepted_as_the_section() -> None:
    assert _rules(MINIMAL.replace("Behaviour", "Behavi0ur")) == {"missing_section"}
    assert _rules(MINIMAL.replace("Behaviour", "Behaviоur")) == {"missing_section"}


def test_hardening_fullwidth_heading_is_not_accepted_as_the_section() -> None:
    fullwidth = MINIMAL.replace("## Behaviour", "＃＃ Ｂｅｈａｖｉｏｕｒ")
    assert _rules(fullwidth) == {"missing_section"}


def test_hardening_dangerous_hidden_characters_are_flagged_with_line_numbers() -> None:
    assert framing_lint.lint(MINIMAL) == []
    for char in ("​", "⁠", "‮", "⁦", "⁩", "‪"):
        body = MINIMAL.replace("it is high.", f"it is{char} high.")
        assert _at(body) == [(3, "hidden_character")], hex(ord(char))
    heading = MINIMAL.replace("Behaviour", "Behav​iour")
    assert _at(heading) == [(1, "hidden_character")]


def test_hardening_a_bom_is_flagged_only_when_not_at_the_start() -> None:
    assert framing_lint.lint("﻿" + MINIMAL) == []
    body = MINIMAL.replace("it is high.", "it is﻿ high.")
    assert _at(body) == [(3, "hidden_character")]


def test_hardening_benign_invisible_characters_are_stripped_not_flagged() -> None:
    for char in ("­", "‌", "‍", "‎", "‏"):
        body = MINIMAL.replace("it is high.", f"it is{char} high.")
        assert framing_lint.lint(body) == [], hex(ord(char))
    assert framing_lint.lint(MINIMAL.replace("Behaviour", "Behav­iour")) == []


def test_hardening_mixed_script_words_are_flagged() -> None:
    body = MINIMAL.replace("a couple", "a cоuplе")
    assert _at(body) == [(4, "confusable_character")]
    greek = MINIMAL.replace("a couple", "a couplε")
    assert _at(greek) == [(4, "confusable_character")]


def test_standalone_greek_and_cyrillic_letters_in_prose_pass() -> None:
    body = MINIMAL.replace("it falls.", "the Δ MAGI shrinks, the μ of returns rises (π, σ, β, α).")
    assert framing_lint.lint(body) == []
    assert framing_lint.lint(MINIMAL.replace("a couple", "a пара")) == []


def test_hardening_unicode_line_separators_do_not_shift_line_numbers() -> None:
    body = MINIMAL.replace("it is high.", "it is high. ratio_x")
    assert _at(body) == [(3, "identifier")]


def test_hardening_cr_and_crlf_give_the_same_line_numbers() -> None:
    plain = MINIMAL.replace("it is high.", "it is​ high.")
    assert _at(plain.replace("\n", "\r\n")) == _at(plain) == [(3, "hidden_character")]
    assert _at(plain.replace("\n", "\r")) == [(3, "hidden_character")]
    heading = MINIMAL.replace("Behaviour", "Behav​iour")
    assert _at("<!-- a\rb -->\r" + heading.replace("\n", "\r")) == [(3, "hidden_character")]


def test_hardening_nfkc_fullwidth_formula_sign_is_flagged() -> None:
    body = MINIMAL.replace("it falls.", "it falls by x ＝ y.")
    assert _at(body) == [(5, "formula")]


def test_hardening_input_size_boundary() -> None:
    def padded(total: int) -> str:
        base = MINIMAL + "<!--" + "-->"
        return MINIMAL + "<!--" + "x" * (total - len(base)) + "-->"

    assert len(padded(framing_lint.MAX_BODY_CHARS)) == framing_lint.MAX_BODY_CHARS
    assert framing_lint.lint(padded(framing_lint.MAX_BODY_CHARS)) == []
    over = padded(framing_lint.MAX_BODY_CHARS + 1)
    assert [f.rule for f in framing_lint.lint(over)] == ["input_too_large"]


def test_hardening_line_length_cap() -> None:
    assert framing_lint.MAX_LINE_CHARS == 5000
    long_paragraph = ("the loss carried over lowers income. " * 110)[:4000]
    assert len(long_paragraph) == 4000
    assert framing_lint.lint(MINIMAL.replace("it falls.", long_paragraph)) == []
    over = "word " * 1001
    assert _at(MINIMAL.replace("it falls.", over)) == [(5, "line_too_long")]


def test_hardening_hostile_input_is_bounded_and_flagged() -> None:
    body = MINIMAL + "Owner decision: " + "<!--" * 20000 + "\n" + "a_" * 2400 + "\n"
    assert len(body) <= framing_lint.MAX_BODY_CHARS
    findings = framing_lint.lint(body)
    assert {f.rule for f in findings} >= {"line_too_long", "unterminated_comment"}
    assert all(len(f.text) <= 200 for f in findings)


def test_hardening_unterminated_comment_cannot_hide_text() -> None:
    body = MINIMAL + "<!-- hidden compute_headroom = 3\n"
    assert {"unterminated_comment", "identifier"} <= _rules(body)


def test_hardening_unterminated_comment_is_flagged_anywhere() -> None:
    before = "<!-- never closed\n" + MINIMAL
    assert (1, "unterminated_comment") in _at(before)
    assert framing_lint.lint("<!-- closed -->\n" + MINIMAL) == []
