"""The gh CLI, for the few checks that read GitHub state (commit statuses, issue bodies)."""

from __future__ import annotations

import os
import subprocess


def gh(*args: str) -> str:
    proc = subprocess.run(["gh", *args], capture_output=True, text=True, check=False)
    if proc.returncode != 0:
        raise RuntimeError(f"gh {' '.join(args)} failed: {proc.stderr.strip()}")
    return proc.stdout


def repo_slug() -> str:
    slug = os.environ.get("GITHUB_REPOSITORY")
    if not slug:
        raise RuntimeError("GITHUB_REPOSITORY is not set (the GitHub lookups run in CI only)")
    return slug
