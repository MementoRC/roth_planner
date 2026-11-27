"""git helpers against a synthetic repo."""

from __future__ import annotations

from pathlib import Path

from scripts.acceptance_gate import gitutil
from tests import acceptance_gate_helpers as h


def test_history_queries(tmp_path: Path) -> None:
    repo = h.init_repo(tmp_path / "repo")
    base = h.commit(repo, {"a.txt": "1"}, "base")
    h.git_run(repo, "checkout", "-q", "-b", "feature")
    one = h.commit(repo, {"b.txt": "1"}, "one")
    two = h.commit(repo, {"a.txt": "2"}, "two")

    assert gitutil.rev_parse(repo, "main") == base
    assert gitutil.changed_paths(repo, "main") == ["a.txt", "b.txt"]
    assert gitutil.diff_paths(repo, one, two) == ["a.txt"]
    assert gitutil.commits_since(repo, "main") == [one, two]
    assert gitutil.commits_touching(repo, "main", "HEAD", "a.txt") == [two]
    assert gitutil.files_in_commit(repo, one) == ["b.txt"]
    assert gitutil.files_in_commit(repo, base) == ["a.txt"]
    assert gitutil.commit_message(repo, two).strip() == "two"
    assert gitutil.show(repo, base, "a.txt") == "1"
    assert gitutil.show(repo, base, "missing.txt") is None
    assert gitutil.exists_at(repo, "HEAD", "b.txt")
    assert not gitutil.exists_at(repo, base, "b.txt")
    assert gitutil.is_ancestor(repo, base, "HEAD")
    assert not gitutil.is_ancestor(repo, two, base)
