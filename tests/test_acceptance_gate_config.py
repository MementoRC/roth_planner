"""The protected acceptance config and its path rules."""

from __future__ import annotations

from pathlib import Path

import pytest
import yaml

from scripts.acceptance_gate import config
from tests import acceptance_gate_helpers as h

REPO = Path(__file__).resolve().parent.parent


def test_glob_semantics() -> None:
    assert config.matches("tests/acceptance/features/rmd.feature", ["tests/acceptance/**"])
    assert config.matches("tests/acceptance/test_rmd.py", ["tests/acceptance/test_*.py"])
    assert not config.matches("tests/acceptance/sub/test_rmd.py", ["tests/acceptance/test_*.py"])
    assert config.matches("a/b/c.yaml", ["**/c.yaml"])
    assert config.matches("c.yaml", ["**/c.yaml"])
    assert not config.matches("tests/acceptance.sha256x", ["tests/acceptance.sha256"])


def test_repo_config_parses_and_classifies_paths() -> None:
    cfg = config.load(REPO)
    assert cfg.owner == "MementoRC"
    assert cfg.integration_branch == "development"
    assert cfg.accept_prefix == "accept/"
    assert cfg.is_spec("tests/acceptance/features/irmaa.feature")
    assert cfg.is_glue("tests/acceptance/dsl.py")
    assert cfg.is_glue("tests/acceptance/test_irmaa.py")
    assert cfg.is_record("tests/acceptance/derivations/137.yaml")
    assert not cfg.is_record("tests/acceptance/derivations/137/sources/p550.html")
    assert cfg.is_derivation("tests/acceptance/derivations/137/sources/p550.html")
    assert cfg.is_guarded("tests/acceptance.sha256")
    assert cfg.is_guarded("scripts/acceptance_gate/runner.py")
    assert cfg.is_guarded(".github/workflows/acceptance-gate.yml")
    assert cfg.is_guarded(".github/actions/acceptance-setup/action.yml")
    assert not cfg.is_guarded(".github/workflows/ci.yml")
    assert not cfg.is_guarded("engine/tax.py")
    assert not cfg.per_row_comment
    match = cfg.adapter.scenario_name.match("I135a: The harvest in the year after a loss year")
    assert match is not None
    assert match["row_id"] == "I135a"


def test_adapter_command_substitutes_row_and_junit(tmp_path: Path) -> None:
    cmd = config.load(REPO).adapter.command("I9001a", tmp_path / "r.xml")
    assert cmd[:7] == ["pixi", "run", "-e", "ci", "test", "-k", "I9001a"]
    assert f"--junitxml={tmp_path / 'r.xml'}" in cmd
    assert "--no-cov" in cmd


def test_missing_key_is_reported() -> None:
    data = h.config_data()
    del data["adapter"]["run"]
    with pytest.raises(config.ConfigError, match="adapter.run"):
        config.parse(data)


def test_scenario_name_needs_a_row_id_group() -> None:
    data = h.config_data()
    data["adapter"]["scenario_name"] = "^D"
    with pytest.raises(config.ConfigError, match="row_id"):
        config.parse(data)


def test_load_prefers_the_trusted_ref_and_falls_back_for_bootstrap(tmp_path: Path) -> None:
    repo = h.init_repo(tmp_path / "repo")
    h.commit(repo, {".acceptance.yml": yaml.safe_dump(h.config_data())}, "config")
    (repo / ".acceptance.yml").write_text(yaml.safe_dump(h.config_data(schema=2)))
    assert config.load(repo, ref="main").integration_branch == "main"
    with pytest.raises(config.ConfigError, match="schema"):
        config.load(repo, ref="no-such-ref")
