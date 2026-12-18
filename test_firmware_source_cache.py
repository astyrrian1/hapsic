"""Cold and offline clones must both check out the pinned dependency."""

import os
import subprocess
from pathlib import Path

ROOT = Path(__file__).resolve().parent


def test_m5gfx_cache_uses_only_the_selected_revision(tmp_path):
    upstream = tmp_path / "upstream"
    upstream.mkdir()
    env = dict(os.environ, HOME=str(tmp_path), GIT_CONFIG_NOSYSTEM="1",
               GIT_AUTHOR_NAME="Test", GIT_AUTHOR_EMAIL="test@example.invalid",
               GIT_COMMITTER_NAME="Test", GIT_COMMITTER_EMAIL="test@example.invalid")

    def git(*args):
        return subprocess.check_output(["git", *args], cwd=upstream, env=env, text=True).strip()

    git("init", "-q")
    for tag in ("old", "release", "newer"):
        (upstream / "version").write_text(tag)
        git("add", "version")
        git("commit", "-qm", tag)
    pin = git("rev-parse", "HEAD~1")
    url = upstream.as_uri()
    wrapper = ROOT / "scripts/cache_m5gfx.sh"
    for run in ("cold", "offline"):
        out = tmp_path / run
        proc = subprocess.run(
            ["bash", "-ec", 'source "$1" "$2" "$3"; git clone -q --recursive "$2" "$4"',
             "test", str(wrapper), url, pin, str(out)],
            cwd=tmp_path, env=env, capture_output=True, text=True)
        assert proc.returncode == 0, proc.stderr
        assert (out / "version").read_text() == "release"
        assert subprocess.check_output(["git", "-C", out, "rev-parse", "HEAD"], text=True).strip() == pin
        assert subprocess.check_output(["git", "-C", out, "rev-list", "--all"], text=True).strip() == pin
        if run == "cold":
            upstream.rename(tmp_path / "removed")
    assert not (tmp_path / ".gitconfig").exists()

    # A damaged cache must fail before PlatformIO can use it, even offline.
    cached = next((tmp_path / ".cache/hapsic").rglob(pin))
    (cached / "HEAD").write_text("ref: refs/heads/missing\n")
    result = subprocess.run(
        ["bash", "-ec", 'source "$1" "$2" "$3"', "test", str(wrapper), url, pin],
        cwd=tmp_path, env=env, capture_output=True, text=True,
    )
    assert result.returncode != 0
    assert not (tmp_path / ".gitconfig").exists()
