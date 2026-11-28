"""Output for the CLI that untrusted text cannot turn into a GitHub Actions workflow command.

Records, row ids, paths and error texts all come from the PR. A runner treats a stdout line that
starts with ``::`` as a command (``::add-mask::``, ``::set-output``, ``::stop-commands::``). So
every untrusted value goes through :func:`escape` before it is printed: ``%``, CR and LF use
GitHub's own escapes (so a value is always one line), and every ``::`` is broken, so no output
line can open a command except the ``::error::``/``::warning::``/``::notice::`` prefix this
module writes itself. The broken form ``:%3A`` is shown literally in the log.

JSON goes through :func:`dumps` (sorted keys, ASCII only, one indent level per line), which
cannot start a line with ``::`` either.
"""

from __future__ import annotations

import json
from typing import Any


def escape(text: object) -> str:
    """One safe line: GitHub's data escapes, plus every ``::`` broken."""
    out = str(text).replace("%", "%25").replace("\r", "%0D").replace("\n", "%0A")
    return out.replace("::", ":%3A")


def escape_property(text: object) -> str:
    """Like :func:`escape`, and also safe inside ``::cmd key=value::`` (no ``:`` or ``,``)."""
    return escape(text).replace(":", "%3A").replace(",", "%2C")


def line(text: object) -> None:
    print(escape(text))


def error(text: object) -> None:
    print(f"::error::{escape(text)}")


def notice(text: object) -> None:
    print(f"::notice::{escape(text)}")


def warning(text: object, *, file: str | None = None, line: int | None = None) -> None:
    props = []
    if file is not None:
        props.append(f"file={escape_property(file)}")
    if line is not None:
        props.append(f"line={escape_property(line)}")
    head = "::warning" + (" " + ",".join(props) if props else "")
    print(f"{head}::{escape(text)}")


def dumps(value: Any) -> str:
    """Deterministic JSON: sorted keys, two-space indent, ASCII only."""
    return json.dumps(value, indent=2, sort_keys=True)
