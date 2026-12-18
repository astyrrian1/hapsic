"""Publish a verified, shallow Git source for PlatformIO's recursive clone."""

import hashlib
import os
import re
import subprocess
import sys
import tempfile
from pathlib import Path


def git(repo, *args):
    return subprocess.check_output(
        ["git", "--no-replace-objects", "-C", repo, *args],
        text=True, timeout=120, env=dict(os.environ, GIT_TERMINAL_PROMPT="0"),
    ).strip()


def cached_source(url, pin):
    if not url.startswith(("https://", "file:///")) or not re.fullmatch("[0-9a-f]{40}", pin):
        raise ValueError("Expected an M5GFX URL and a full commit hash")
    root = Path.home() / ".cache/hapsic/m5gfx-v1" / hashlib.sha256(url.encode()).hexdigest()
    root.mkdir(parents=True, exist_ok=True)
    dest = root / pin

    def verify(repo):
        if git(repo, "rev-parse", "--verify", "HEAD^{commit}") != pin or git(repo, "rev-list", "--all") != pin:
            raise ValueError(f"Unexpected M5GFX revision in {repo}")
        git(repo, "fsck", "--strict", "--no-dangling")

    if not dest.exists():
        with tempfile.TemporaryDirectory(dir=root) as tmp:
            stage = Path(tmp) / "repo"
            stage.mkdir()
            git(stage, "init", "--bare", "-q")
            git(stage, "fetch", "-q", "--depth=1", "--no-tags", url, pin)
            git(stage, "update-ref", "refs/heads/pinned", pin)
            git(stage, "symbolic-ref", "HEAD", "refs/heads/pinned")
            verify(stage)
            try:
                stage.rename(dest)
                return dest.as_uri()
            except OSError:
                if not dest.is_dir():  # Another build may have published first.
                    raise
    verify(dest)
    return dest.as_uri()


if __name__ == "__main__":
    print(cached_source(*sys.argv[1:]))
