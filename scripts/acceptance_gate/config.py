"""The protected per-project acceptance config (.acceptance.yml) and its path rules."""

from __future__ import annotations

import re
import sys
from collections.abc import Iterable
from dataclasses import dataclass
from functools import cache
from pathlib import Path
from typing import Any

import yaml  # type: ignore[import-untyped]

from scripts.acceptance_gate import gitutil

CONFIG_NAME = ".acceptance.yml"


class ConfigError(ValueError):
    """The config is missing a key or has a wrong type."""


@cache
def glob_regex(pattern: str) -> re.Pattern[str]:
    """Translate a repo-relative glob (``*``, ``?``, ``**``) to an anchored regex."""
    out: list[str] = []
    i = 0
    while i < len(pattern):
        if pattern.startswith("**/", i):
            out.append("(?:.*/)?")
            i += 3
        elif pattern.startswith("**", i):
            out.append(".*")
            i += 2
        else:
            out.append({"*": "[^/]*", "?": "[^/]"}.get(pattern[i], re.escape(pattern[i])))
            i += 1
    return re.compile("".join(out) + r"\Z")


def matches(path: str, patterns: Iterable[str]) -> bool:
    return any(glob_regex(p).match(path) for p in patterns)


@dataclass(frozen=True)
class Adapter:
    row_id_pattern: str
    scenario_name: re.Pattern[str]
    run: tuple[str, ...]
    run_extra: tuple[str, ...]

    def command(self, row_id: str, junit: Path) -> list[str]:
        fields = {"row_id": row_id, "junit": str(junit)}
        return [part.format(**fields) for part in (*self.run, *self.run_extra)]


@dataclass(frozen=True)
class Config:
    owner: str
    integration_branch: str
    accept_prefix: str
    spec_paths: tuple[str, ...]
    glue_paths: tuple[str, ...]
    derivations_dir: str
    protected_paths: tuple[str, ...]
    overlay_paths: tuple[str, ...]
    adapter: Adapter
    per_row_comment: bool

    def is_spec(self, path: str) -> bool:
        return matches(path, self.spec_paths)

    def is_glue(self, path: str) -> bool:
        return matches(path, self.glue_paths)

    def is_derivation(self, path: str) -> bool:
        return path.startswith(self.derivations_dir + "/")

    def is_record(self, path: str) -> bool:
        return matches(path, (f"{self.derivations_dir}/*.yaml",))

    def is_guarded(self, path: str) -> bool:
        """Paths that must stay byte-identical after the first owner approval."""
        return (
            matches(path, self.protected_paths)
            or self.is_spec(path)
            or self.is_glue(path)
            or self.is_derivation(path)
        )


def _require(data: dict[str, Any], dotted: str) -> Any:
    node: Any = data
    for part in dotted.split("."):
        if not isinstance(node, dict) or part not in node:
            raise ConfigError(f"{CONFIG_NAME}: missing key {dotted!r}")
        node = node[part]
    return node


def _string(data: dict[str, Any], dotted: str) -> str:
    value = _require(data, dotted)
    if not isinstance(value, str) or not value:
        raise ConfigError(f"{CONFIG_NAME}: {dotted!r} must be a non-empty string")
    return value


def _strings(data: dict[str, Any], dotted: str) -> tuple[str, ...]:
    value = _require(data, dotted)
    if not isinstance(value, list) or not value or not all(isinstance(v, str) and v for v in value):
        raise ConfigError(f"{CONFIG_NAME}: {dotted!r} must be a non-empty list of strings")
    return tuple(value)


def _adapter(data: dict[str, Any]) -> Adapter:
    adapter = Adapter(
        row_id_pattern=_string(data, "adapter.row_id_pattern"),
        scenario_name=re.compile(_string(data, "adapter.scenario_name")),
        run=_strings(data, "adapter.run"),
        run_extra=_strings(data, "adapter.run_extra"),
    )
    if "row_id" not in adapter.scenario_name.groupindex:
        raise ConfigError(f"{CONFIG_NAME}: adapter.scenario_name needs a (?P<row_id>...) group")
    return adapter


def parse(data: object) -> Config:
    if not isinstance(data, dict) or data.get("schema") != 1:
        raise ConfigError(f"{CONFIG_NAME}: expected a mapping with schema: 1")
    checks = data.get("checks") or {}
    return Config(
        owner=_string(data, "owner"),
        integration_branch=_string(data, "integration_branch"),
        accept_prefix=_string(data, "accept_branch_prefix"),
        spec_paths=_strings(data, "spec.paths"),
        glue_paths=_strings(data, "glue.paths"),
        derivations_dir=_string(data, "derivations.dir").rstrip("/"),
        protected_paths=_strings(data, "protected.paths"),
        overlay_paths=_strings(data, "red_at_base.overlay"),
        adapter=_adapter(data),
        per_row_comment=bool(checks.get("per_row_comment", False)),
    )


def load(repo: Path, ref: str | None = None) -> Config:
    """Load the config from *ref* (the trusted integration branch), else from the work tree."""
    text: str | None = None
    if ref and gitutil.commit_exists(repo, ref):
        text = gitutil.show(repo, ref, CONFIG_NAME)
    if text is None:
        if ref:
            print(
                f"warning: {CONFIG_NAME} not found at {ref}; using the work tree copy (bootstrap)",
                file=sys.stderr,
            )
        text = (repo / CONFIG_NAME).read_text(encoding="utf-8")
    return parse(yaml.safe_load(text))
