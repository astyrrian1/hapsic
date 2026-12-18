"""A cached validation environment still installs the requested packages."""

import os
import subprocess
from pathlib import Path

ROOT = Path(__file__).resolve().parent


def test_wheels_are_keyed_by_inputs_and_installed_offline(tmp_path):
    fake = tmp_path / "python"
    fake.write_text("""#!/bin/bash
case "$*" in
  *"pip wheel"*)
    echo resolve >> trace
    [[ -z "$FAIL_RESOLVE" ]] || exit 17
    echo wheel > "$5/test.whl" ;;
  *"pip install"*) echo "$*" >> trace ;;
  *) echo runtime ;;
esac
""")
    fake.chmod(0o755)
    requirements = tmp_path / "requirements.txt"
    script = ROOT / "scripts/install_ci_requirements.sh"

    def install(fail=""):
        return subprocess.run(["bash", str(script), str(fake), str(requirements)],
                              env=dict(os.environ, HOME=str(tmp_path), FAIL_RESOLVE=fail),
                              cwd=tmp_path, capture_output=True, text=True)

    requirements.write_text("one==1\n")
    assert install().returncode == 0
    assert install().returncode == 0
    requirements.write_text("one==2\n")
    assert install("yes").returncode == 17
    assert install().returncode == 0
    trace = (tmp_path / "trace").read_text().splitlines()
    assert trace.count("resolve") == 3
    assert sum("pip install --no-index" in line for line in trace) == 3
    assert "scripts/install_ci_requirements.sh" in (ROOT / ".github/actions/setup-hapsic/action.yml").read_text()
