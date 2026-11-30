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
    cfg = config.load(REPO, bootstrap=True)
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
    cmd = config.load(REPO, bootstrap=True).adapter.command("I9001a", tmp_path / "r.xml")
    assert cmd[:7] == ["pixi", "run", "-e", "ci", "test", "-k", "I9001a"]
    assert f"--junitxml={tmp_path / 'r.xml'}" in cmd
    assert "--no-cov" in cmd


@pytest.mark.parametrize("bad", ["I9001a; rm -rf /", "I9001a\n", "I9001a -k x", "", "i9001a"])
def test_adapter_command_rejects_row_ids_outside_the_pattern(tmp_path: Path, bad: str) -> None:
    with pytest.raises(config.ConfigError, match="does not match"):
        config.load(REPO, bootstrap=True).adapter.command(bad, tmp_path / "r.xml")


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


def test_load_reads_the_trusted_ref_and_ignores_the_work_tree(tmp_path: Path) -> None:
    repo = h.init_repo(tmp_path / "repo")
    h.commit(repo, {".acceptance.yml": yaml.safe_dump(h.config_data())}, "config")
    (repo / ".acceptance.yml").write_text(yaml.safe_dump(h.config_data(schema=2)))
    assert config.load(repo, ref="main").integration_branch == "main"


def test_load_unknown_ref_raises_instead_of_using_the_work_tree(tmp_path: Path) -> None:
    repo = h.init_repo(tmp_path / "repo")
    h.commit(repo, {".acceptance.yml": yaml.safe_dump(h.config_data())}, "config")
    with pytest.raises(config.ConfigError, match="no-such-ref"):
        config.load(repo, ref="no-such-ref")


def test_load_bootstrap_falls_back_with_a_warning(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    repo = h.init_repo(tmp_path / "repo")
    h.commit(repo, {"README.md": "x"}, "no config yet")
    data = h.config_data()
    data["owner"] = "boot"
    (repo / ".acceptance.yml").write_text(yaml.safe_dump(data))
    assert config.load(repo, ref="main", bootstrap=True).owner == "boot"
    assert "bootstrap" in capsys.readouterr().err


def test_load_without_bootstrap_never_uses_the_work_tree_copy(tmp_path: Path) -> None:
    repo = h.init_repo(tmp_path / "repo")
    h.commit(repo, {"README.md": "x"}, "no config yet")
    (repo / ".acceptance.yml").write_text(yaml.safe_dump(h.config_data()))
    with pytest.raises(config.ConfigError) as caught:
        config.load(repo, ref="main")
    assert str(caught.value) == (
        ".acceptance.yml not found at main; the work tree copy is used only with --bootstrap"
    )


def test_symlinked_work_tree_config_is_rejected(tmp_path: Path) -> None:
    repo = h.init_repo(tmp_path / "repo")
    real = tmp_path / "real.yml"
    real.write_text(yaml.safe_dump(h.config_data()))
    (repo / ".acceptance.yml").symlink_to(real)
    with pytest.raises(config.ConfigError, match="symlink"):
        config.load(repo, bootstrap=True)


@pytest.mark.parametrize("ref", [None, ""])
def test_load_requires_a_ref_unless_bootstrap(tmp_path: Path, ref: str | None) -> None:
    repo = h.init_repo(tmp_path / "repo")
    (repo / ".acceptance.yml").write_text(yaml.safe_dump(h.config_data()))
    with pytest.raises(config.ConfigError) as caught:
        config.load(repo, ref=ref)
    assert str(caught.value) == (
        ".acceptance.yml: no trusted ref given; the work tree copy is read only with --bootstrap"
    )
    assert config.load(repo, ref=ref, bootstrap=True).owner == "gate-owner"


def test_owner_id_is_optional_and_must_be_a_positive_integer() -> None:
    assert config.parse(h.config_data()).owner_id is None
    assert config.parse(h.config_data(owner_id=7)).owner_id == 7
    for bad in (0, -1, "7", True, 1.5):
        with pytest.raises(config.ConfigError, match="owner_id"):
            config.parse(h.config_data(owner_id=bad))


def test_symlinked_config_at_the_ref_is_rejected(tmp_path: Path) -> None:
    repo = h.init_repo(tmp_path / "repo")
    h.commit(repo, {"real.yml": yaml.safe_dump(h.config_data())}, "real")
    (repo / ".acceptance.yml").symlink_to("real.yml")
    h.git_run(repo, "add", ".acceptance.yml")
    h.git_run(repo, "commit", "-q", "-m", "link")
    with pytest.raises(config.ConfigError, match="symlink"):
        config.load(repo, ref="main")


def test_unknown_keys_are_rejected() -> None:
    with pytest.raises(config.ConfigError, match="ownre"):
        config.parse({**h.config_data(), "ownre": "x"})
    data = h.config_data()
    data["adapter"]["run_extras"] = ["x"]
    with pytest.raises(config.ConfigError, match="run_extras"):
        config.parse(data)
    data = h.config_data()
    data["checks"]["per_row_coment"] = True
    with pytest.raises(config.ConfigError, match="per_row_coment"):
        config.parse(data)


def test_non_blob_config_at_the_ref_fails_closed(tmp_path: Path) -> None:
    repo = h.init_repo(tmp_path / "repo")
    h.commit(repo, {".acceptance.yml/inner.txt": "x"}, "dir named like the config")
    with pytest.raises(config.ConfigError, match="not a regular file"):
        config.load(repo, ref="main")


def test_unhashable_yaml_key_is_a_config_error() -> None:
    with pytest.raises(config.ConfigError, match="key"):
        config.parse_text("? [a]\n: 1\n")


def test_duplicate_yaml_keys_are_rejected() -> None:
    with pytest.raises(config.ConfigError, match="duplicate"):
        config.parse_text("schema: 1\nschema: 1\n")


def test_paths_are_normalized_and_unsafe_entries_rejected() -> None:
    data = h.config_data()
    data["protected"]["paths"] = ["./derivations//**", "demo.feature"]
    cfg = config.parse(data)
    assert cfg.protected_paths[0] == "derivations/**"
    assert cfg.is_guarded("./derivations/a.yaml")
    assert cfg.is_guarded("derivations/x/../a.yaml")
    assert cfg.is_derivation("./derivations/a.yaml")
    for bad in ("/etc/passwd", "../outside", "a/../../b"):
        data = h.config_data()
        data["protected"]["paths"] = [bad]
        with pytest.raises(config.ConfigError, match="protected.paths"):
            config.parse(data)


def test_check_flags_must_be_booleans() -> None:
    data = h.config_data()
    data["checks"]["per_row_comment"] = "false"
    with pytest.raises(config.ConfigError, match="per_row_comment"):
        config.parse(data)
