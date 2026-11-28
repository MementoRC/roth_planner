"""Framing lint of an issue's ## Behaviour section (spec Sec 3, Resolved A/Q)."""

from __future__ import annotations

import time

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


def test_hardening_hidden_characters_are_flagged() -> None:
    assert framing_lint.lint(MINIMAL) == []
    heading = MINIMAL.replace("Behaviour", "Behav​iour")
    assert "hidden_character" in _rules(heading)
    body = MINIMAL.replace("it falls", "it fa​lls")
    assert "hidden_character" in _rules(body)


def test_hardening_confusable_letters_in_the_section_are_flagged() -> None:
    body = MINIMAL.replace("a couple", "a cоuplе")
    assert "confusable_character" in _rules(body)


def test_hardening_unicode_line_separators_do_not_shift_line_numbers() -> None:
    body = MINIMAL.replace("it is high.", "it is high. ratio_x")
    assert [(f.line, f.rule) for f in framing_lint.lint(body)] == [(3, "identifier")]


def test_hardening_oversized_input_is_rejected_without_scanning() -> None:
    start = time.monotonic()
    findings = framing_lint.lint("## Behaviour\n" + "a" * (framing_lint.MAX_BODY_CHARS + 1))
    assert [f.rule for f in findings] == ["input_too_large"]
    assert time.monotonic() - start < 1


def test_hardening_pathological_lines_stay_linear() -> None:
    start = time.monotonic()
    body = MINIMAL + "Owner decision: " + "<!--" * 20000 + "\n" + "a_" * 5000 + "\n"
    rules = _rules(body)
    assert time.monotonic() - start < 2
    assert "line_too_long" in rules
    assert "unterminated_comment" in rules


def test_hardening_unterminated_comment_cannot_hide_text() -> None:
    body = MINIMAL + "<!-- hidden compute_headroom = 3\n"
    assert {"unterminated_comment", "identifier"} <= _rules(body)
