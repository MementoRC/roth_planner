"""The gh CLI, for the few checks that read GitHub state (commit statuses, issue bodies)."""

from __future__ import annotations

import os
import subprocess

_TIMEOUT_SECONDS = 60


def gh(*args: str) -> str:
    try:
        proc = subprocess.run(
            ["gh", *args],
            capture_output=True,
            text=True,
            encoding="utf-8",
            errors="replace",
            timeout=_TIMEOUT_SECONDS,
            check=False,
        )
    except (OSError, subprocess.TimeoutExpired) as exc:
        raise RuntimeError(f"gh {' '.join(args)} could not run: {exc}") from exc
    if proc.returncode != 0:
        raise RuntimeError(f"gh {' '.join(args)} failed: {proc.stderr.strip()}")
    return proc.stdout


def repo_slug() -> str:
    slug = os.environ.get("GITHUB_REPOSITORY")
    if not slug:
        raise RuntimeError("GITHUB_REPOSITORY is not set (the GitHub lookups run in CI only)")
    return slug
