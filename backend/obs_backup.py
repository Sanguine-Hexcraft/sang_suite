"""Commit OBS's scene collections and profiles to git on every startup.

OBS keeps its whole setup (scenes, sources, filters, profiles) as plain JSON
and INI under `obs-studio/basic/`, a folder that is its own git repo. Every
time the backend boots, anything that changed since the last boot is committed,
so a broken scene can be rolled back with ordinary git:

    git log -- scenes/Untitled.json
    git checkout <commit> -- scenes/Untitled.json     (with OBS closed)

It only ever commits. It never pushes, because `profiles/*/service.json`
holds the stream key.

`git` runs as a subprocess, which blocks, so `backup()` is a plain function
that lifespan runs through `asyncio.to_thread`, keeping the event loop free.
"""

import os
import subprocess
from datetime import datetime
from pathlib import Path

# The Flatpak OBS keeps its config here rather than in ~/.config/obs-studio.
DEFAULT_DIR = "~/.var/app/com.obsproject.Studio/config/obs-studio/basic"

# A git that hangs (a stuck lock, a signing prompt) must not hang startup.
GIT_TIMEOUT = 30


def _git(repo: Path, *args: str) -> str:
    """Run one git command in `repo` and return its stdout.

    `check=True` turns a non-zero exit into CalledProcessError, so a failed
    `add` can't fall through to a `commit` of half the changes.
    """
    result = subprocess.run(
        ["git", *args],
        cwd=repo,
        capture_output=True,
        text=True,
        check=True,
        timeout=GIT_TIMEOUT,
        # Never sit waiting for a username/password nobody will type.
        env={**os.environ, "GIT_TERMINAL_PROMPT": "0"},
    )
    return result.stdout


def backup() -> str:
    """Commit any changes in the OBS config repo. Returns a log line.

    Raises on a real failure (no repo, git error); the caller logs it, because
    a missed backup should never stop the backend from starting.
    """
    repo = Path(os.getenv("OBS_CONFIG_DIR", DEFAULT_DIR)).expanduser()
    if not (repo / ".git").is_dir():
        return f"skipped, {repo} is not a git repo"

    # --porcelain is git's stable, script-friendly format: one line per
    # changed or untracked file, and nothing at all when the tree is clean.
    # That emptiness is the whole "has anything changed?" check.
    status = _git(repo, "status", "--porcelain")
    if not status.strip():
        return "no changes"

    # -A also stages deletions and new files (a new scene collection is a new
    # file), not just edits to files git already knows about.
    _git(repo, "add", "-A")

    # The subject says when; the body lists what, so `git log` reads as a
    # history of the setup without opening each diff. The porcelain lines
    # carry a two-letter code (M modified, A added, D deleted, ?? untracked).
    changed = status.rstrip().splitlines()
    stamp = datetime.now().strftime("%Y-%m-%d %H:%M")
    message = f"auto-backup on sang_suite start, {stamp}\n\n" + "\n".join(changed)
    _git(repo, "commit", "-m", message)

    return f"committed {len(changed)} changed file(s)"
