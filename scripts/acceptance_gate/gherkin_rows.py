"""Find a row's Gherkin scenario through the adapter and split its steps by section."""

from __future__ import annotations

import re
from collections.abc import Iterator
from dataclasses import dataclass
from pathlib import Path
from typing import Any

from gherkin.errors import ParserError  # type: ignore[import-untyped]
from gherkin.parser import Parser  # type: ignore[import-untyped]
from gherkin.token_scanner import TokenScanner  # type: ignore[import-untyped]

from scripts.acceptance_gate.config import Config
from scripts.acceptance_gate.literals import Key, Literal, find_literals

_SECTIONS = ("given", "when", "then")
_CONJUNCTIONS = ("and", "but", "*")
MAX_FEATURE_BYTES = 1_000_000


class SpecError(ValueError):
    """A row cannot be located unambiguously in the spec files."""


@dataclass(frozen=True)
class Step:
    section: str
    text: str
    line: int  # 1-based line in the feature file


@dataclass(frozen=True)
class Scenario:
    row_id: str
    name: str
    path: Path
    steps: tuple[Step, ...]  # Background steps first

    def section(self, name: str) -> list[Step]:
        return [s for s in self.steps if s.section == name]

    def literals(self, *sections: str) -> list[Literal]:
        return [lit for s in self.steps if s.section in sections for lit in find_literals(s.text)]

    def keys(self, *sections: str) -> list[Key]:
        return sorted(lit.key for lit in self.literals(*sections))


def _steps(raw_steps: list[dict[str, Any]]) -> list[Step]:
    steps: list[Step] = []
    current = "given"
    for raw in raw_steps:
        keyword = raw["keyword"].strip().lower()
        if keyword in _SECTIONS:
            current = keyword
        elif keyword not in _CONJUNCTIONS:
            raise SpecError(f"unsupported step keyword {raw['keyword']!r}")
        steps.append(Step(current, raw["text"], raw["location"]["line"]))
    return steps


def _walk(
    children: list[dict[str, Any]], background: list[dict[str, Any]]
) -> Iterator[tuple[list[dict[str, Any]], dict[str, Any]]]:
    for child in children:
        if "background" in child:
            background = child["background"]["steps"]
        elif "scenario" in child:
            yield background, child["scenario"]
        elif "rule" in child:
            yield from _walk(child["rule"]["children"], background)


def _parse(path: Path) -> dict[str, Any]:
    try:
        if path.stat().st_size > MAX_FEATURE_BYTES:
            raise SpecError(f"{path}: feature file too large (> {MAX_FEATURE_BYTES} bytes)")
        text = path.read_text(encoding="utf-8", errors="replace")
        document: dict[str, Any] = Parser().parse(TokenScanner(text))
    except OSError as exc:
        raise SpecError(f"{path}: cannot read feature file: {exc}") from exc
    except ParserError as exc:
        raise SpecError(f"{path}: invalid Gherkin: {exc}") from exc
    return document


def scenarios_in(path: Path, name_re: re.Pattern[str]) -> list[Scenario]:
    feature = _parse(path).get("feature")
    if not feature:
        return []
    found = []
    for background, scenario in _walk(feature["children"], []):
        match = name_re.match(scenario["name"])
        if not match:
            continue
        if scenario.get("examples"):
            raise SpecError(
                f"{path}:{scenario['location']['line']}: row {match['row_id']} is a Scenario "
                "Outline; the pilot adapter supports plain scenarios only"
            )
        steps = _steps(background) + _steps(scenario["steps"])
        found.append(Scenario(match["row_id"], scenario["name"], path, tuple(steps)))
    return found


def spec_files(repo: Path, cfg: Config) -> list[Path]:
    files: set[Path] = set()
    for pattern in cfg.spec_paths:
        for path in repo.glob(pattern):
            if path.is_symlink():
                raise SpecError(f"{path}: feature file is a symlink")
            if path.is_file():
                files.add(path)
    return sorted(files)


def find_scenario(repo: Path, cfg: Config, row_id: str) -> Scenario:
    if not re.fullmatch(cfg.adapter.row_id_pattern, row_id):
        raise SpecError(
            f"row id {row_id!r} does not match adapter pattern {cfg.adapter.row_id_pattern!r}"
        )
    hits = [
        s
        for path in spec_files(repo, cfg)
        for s in scenarios_in(path, cfg.adapter.scenario_name)
        if s.row_id == row_id
    ]
    if len(hits) != 1:
        raise SpecError(
            f"row {row_id}: expected exactly one scenario named '{row_id}: ...', found {len(hits)}"
        )
    return hits[0]
