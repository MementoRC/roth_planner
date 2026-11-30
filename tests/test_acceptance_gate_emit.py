"""Workflow-command safe output: untrusted text must never open a command."""

from __future__ import annotations

import json

import pytest

from scripts.acceptance_gate import emit

HOSTILE = "x\n::set-output name=a::b"


def test_escape_uses_githubs_data_rules() -> None:
    assert emit.escape("a%b\r\nc") == "a%25b%0D%0Ac"


def test_escape_defuses_every_double_colon() -> None:
    assert emit.escape("::add-mask::s") == ":%3Aadd-mask:%3As"
    assert "::" not in emit.escape(":" * 7)


def test_error_never_lets_text_start_a_second_command(capsys: pytest.CaptureFixture[str]) -> None:
    emit.error(HOSTILE)
    assert capsys.readouterr().out == "::error::x%0A:%3Aset-output name=a:%3Ab\n"


def test_warning_escapes_its_properties(capsys: pytest.CaptureFixture[str]) -> None:
    emit.warning("m::n", file="a:b,c\n.py", line=3)
    assert capsys.readouterr().out == "::warning file=a%3Ab%2Cc%0A.py,line=3::m:%3An\n"


def test_line_and_notice_are_sanitised(capsys: pytest.CaptureFixture[str]) -> None:
    emit.line("::stop-commands::x")
    emit.notice("y\n::z")
    assert capsys.readouterr().out == ":%3Astop-commands:%3Ax\n::notice::y%0A:%3Az\n"


def test_dumps_is_sorted_and_cannot_open_a_command() -> None:
    value = {"b": "x\n::add-mask::y", "a": [2, 1]}
    text = emit.dumps(value)
    assert text == json.dumps(value, indent=2, sort_keys=True)
    assert not any(row.startswith("::") for row in text.splitlines())
