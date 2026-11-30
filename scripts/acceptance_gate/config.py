"""The protected per-project acceptance config (.acceptance.yml) and its path rules."""

from __future__ import annotations

import posixpath
import re
import sys
from collections.abc import Iterable
from dataclasses import dataclass
from functools import cache
from pathlib import Path
from typing import Any

import yaml  # type: ignore[import-untyped]

from scripts.acceptance_gate import emit, gitutil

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


def normalize(path: str) -> str:
    """Collapse ``./``, ``//`` and ``x/..`` so a spelling variant cannot dodge a rule."""
    return posixpath.normpath(path)


def matches(path: str, patterns: Iterable[str]) -> bool:
    path = normalize(path)
    return any(glob_regex(p).match(path) for p in patterns)


@dataclass(frozen=True)
class Adapter:
    row_id_pattern: str
    scenario_name: re.Pattern[str]
    run: tuple[str, ...]
    run_extra: tuple[str, ...]

    def command(self, row_id: str, junit: Path) -> list[str]:
        if not re.fullmatch(self.row_id_pattern, row_id):
            raise ConfigError(
                f"row id {row_id!r} does not match adapter pattern {self.row_id_pattern!r}"
            )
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
    owner_id: int | None = None

    def is_spec(self, path: str) -> bool:
        return matches(path, self.spec_paths)

    def is_glue(self, path: str) -> bool:
        return matches(path, self.glue_paths)

    def is_derivation(self, path: str) -> bool:
        return normalize(path).startswith(self.derivations_dir + "/")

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


def _safe_path(dotted: str, value: str) -> str:
    if value.startswith("/") or ".." in value.split("/"):
        raise ConfigError(
            f"{CONFIG_NAME}: {dotted!r} entry {value!r} must be repo-relative, no '..'"
        )
    return normalize(value)


def _paths(data: dict[str, Any], dotted: str) -> tuple[str, ...]:
    return tuple(_safe_path(dotted, v) for v in _strings(data, dotted))


_KEYS: dict[str, set[str]] = {
    "": {
        "schema",
        "owner",
        "owner_id",
        "integration_branch",
        "accept_branch_prefix",
        "spec",
        "glue",
        "derivations",
        "protected",
        "red_at_base",
        "adapter",
        "sources",
        "domain_notes",
        "checks",
    },
    "spec": {"format", "paths"},
    "glue": {"paths"},
    "derivations": {"dir"},
    "protected": {"paths"},
    "red_at_base": {"overlay"},
    "adapter": {"row_id_pattern", "scenario_name", "run", "run_extra"},
    "checks": {"per_row_comment"},
}


def _reject_unknown_keys(data: dict[str, Any]) -> None:
    for section, allowed in _KEYS.items():
        node = data.get(section) if section else data
        if node is None and section:
            continue
        if not isinstance(node, dict):
            raise ConfigError(f"{CONFIG_NAME}: {section!r} must be a mapping")
        unknown = sorted(str(k) for k in node if k not in allowed)
        if unknown:
            where = f"{section}." if section else ""
            raise ConfigError(f"{CONFIG_NAME}: unknown key(s) {where}{', '.join(unknown)}")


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
    _reject_unknown_keys(data)
    flag = (data.get("checks") or {}).get("per_row_comment", False)
    if not isinstance(flag, bool):
        raise ConfigError(f"{CONFIG_NAME}: 'checks.per_row_comment' must be a boolean")
    owner_id = data.get("owner_id")
    if owner_id is not None and (
        not isinstance(owner_id, int) or isinstance(owner_id, bool) or owner_id <= 0
    ):
        raise ConfigError(f"{CONFIG_NAME}: 'owner_id' must be a positive integer")
    return Config(
        owner=_string(data, "owner"),
        integration_branch=_string(data, "integration_branch"),
        accept_prefix=_string(data, "accept_branch_prefix"),
        spec_paths=_paths(data, "spec.paths"),
        glue_paths=_paths(data, "glue.paths"),
        derivations_dir=_safe_path("derivations.dir", _string(data, "derivations.dir")),
        protected_paths=_paths(data, "protected.paths"),
        overlay_paths=_paths(data, "red_at_base.overlay"),
        adapter=_adapter(data),
        per_row_comment=flag,
        owner_id=owner_id,
    )


class _UniqueKeyLoader(yaml.SafeLoader):
    """A SafeLoader that rejects duplicate mapping keys instead of keeping the last."""

    label = CONFIG_NAME

    def construct_mapping(self, node: yaml.MappingNode, deep: bool = False) -> dict[Any, Any]:
        seen: set[Any] = set()
        for key_node, _ in node.value:
            key = self.construct_object(key_node, deep=True)
            try:
                is_duplicate = key in seen
            except TypeError as exc:
                raise ConfigError(f"{self.label}: unhashable mapping key {key!r}") from exc
            if is_duplicate:
                raise ConfigError(f"{self.label}: duplicate key {key!r}")
            seen.add(key)
        mapping: dict[Any, Any] = super().construct_mapping(node, deep=deep)
        return mapping


def load_unique_yaml(text: str, label: str) -> object:
    """Safely parse YAML, rejecting duplicate keys; every failure is a ConfigError(label: ...)."""
    loader = type("_Loader", (_UniqueKeyLoader,), {"label": label})
    try:
        return yaml.load(text, Loader=loader)  # noqa: S506 - SafeLoader subclass
    except ConfigError:
        raise
    except (yaml.YAMLError, ValueError, RecursionError) as exc:
        raise ConfigError(f"{label}: invalid YAML: {exc}") from exc


def parse_text(text: str) -> Config:
    return parse(load_unique_yaml(text, CONFIG_NAME))


_REGULAR_MODES = frozenset({"100644", "100755"})


def load(repo: Path, ref: str | None = None, bootstrap: bool = False) -> Config:
    """Load the config from *ref* (the trusted integration branch), else from the work tree.

    A *ref* that lacks the config is an error unless *bootstrap* is set: a PR must never
    be able to supply the config that judges it.
    """
    if not ref and not bootstrap:
        raise ConfigError(
            f"{CONFIG_NAME}: no trusted ref given; the work tree copy is read only with --bootstrap"
        )
    if ref:
        if not gitutil.commit_exists(repo, ref):
            raise ConfigError(
                f"trusted ref {ref!r} not found; fetch it before loading {CONFIG_NAME}"
            )
        mode = gitutil.blob_mode(repo, ref, CONFIG_NAME)
        if mode == "120000":
            raise ConfigError(f"{CONFIG_NAME} at {ref} is a symlink")
        if mode is not None:
            if mode not in _REGULAR_MODES:
                raise ConfigError(f"{CONFIG_NAME} at {ref} is not a regular file (mode {mode})")
            text = gitutil.show(repo, ref, CONFIG_NAME)
            if text is not None:
                return parse_text(text)
        if not bootstrap:
            raise ConfigError(
                f"{CONFIG_NAME} not found at {ref}; the work tree copy is used only with --bootstrap"
            )
        # The integration branch predates the gate (the config PR itself): explicit bootstrap.
        print(
            f"warning: {emit.escape(CONFIG_NAME)} not found at {emit.escape(ref)}; "
            "using the work tree copy (bootstrap)",
            file=sys.stderr,
        )
    path = repo / CONFIG_NAME
    if path.is_symlink():
        raise ConfigError(f"{CONFIG_NAME} in the work tree is a symlink")
    return parse_text(path.read_text(encoding="utf-8"))
