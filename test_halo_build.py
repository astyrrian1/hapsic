"""The isolated Halo worker may compile firmware, never control hardware."""

import os
import runpy
import subprocess
from pathlib import Path

import pytest
import yaml

ROOT = Path(__file__).resolve().parent
HALO = ROOT / "provisioning/ci-runner/halo"


def test_cache_wraps_compilers_only():
    commands = {"CCCOM": "$CC -c", "CXXCOM": "$CXX -c", "LINKCOM": "$LINK", "ARCOM": "$AR"}
    runpy.run_path(str(ROOT / "scripts/cache_compile.py"),
                   init_globals={"Import": lambda name: None, "env": commands})
    assert commands == {"CCCOM": "ccache $CC -c", "CXXCOM": "ccache $CXX -c",
                        "LINKCOM": "$LINK", "ARCOM": "$AR"}
    gate = (ROOT / "run_presubmit.sh").read_text()
    assert 'PLATFORMIO_EXTRA_SCRIPTS="pre:$PWD/scripts/cache_compile.py"' in gate
    assert "CCACHE_COMPILERCHECK=content" in gate
    assert "CCACHE_MAXSIZE=" in gate
    assert "PLATFORMIO_BUILD_CACHE_DIR" not in gate
    assert "command -v ccache" in gate
    assert 'CCACHE_DISABLE' in gate


def test_halo_builds_have_a_fail_closed_boundary():
    unit = (HALO / "hapsic-build.container").read_text()
    for line in ("DropCapability=all", "NoNewPrivileges=true", "ReadOnly=true",
                 "Network=slirp4netns:allow_host_loopback=false,enable_ipv6=false,mtu=1500",
                 "MemoryMax=3G", "MemorySwapMax=0", "CPUQuota=400%", "CPUWeight=10",
                 "Volume=hapsic-build-state:/home/runner"):
        assert line in unit.splitlines()
    assert not any(key in unit for key in ("AddDevice=", "PublishPort=", "Network=host", "Privileged=true"))
    assert unit.count("Volume=") == 1
    assert "Restart=always" in unit and "StartLimitIntervalSec=0" in unit
    assert "halo-hapsic-build-2" in (HALO / "entrypoint.sh").read_text()
    boundary = (HALO / "entrypoint.sh").read_text()
    assert boundary.index("nft -f") < boundary.index("exec setpriv")
    assert "--bounding-set=-all" in boundary
    for block in ("10.0.0.0/8", "172.16.0.0/12", "192.168.0.0/16", "169.254.0.0/16",
                  "100.64.0.0/10", "policy drop", "ip daddr 10.0.2.3", "tcp dport 443",
                  "tcp dport 80 reject with tcp reset"):
        assert block in boundary
    image = (HALO / "Containerfile").read_text()
    assert "@sha256:" in image and "sha256sum --check" in image


def test_independent_ci_jobs_keep_the_whole_gate():
    workflow = yaml.safe_load((ROOT / ".github/workflows/ci.yml").read_text())
    jobs = workflow["jobs"]
    assert set(jobs) == {"python-tests", "esphome-validation", "firmware"}
    for name, flag in (("python-tests", "--native"), ("firmware", "--")):
        job = jobs[name]
        assert "needs" not in job
        steps = job["steps"]
        assert any(f"bash run_presubmit.sh {flag}" in step.get("run", "") for step in steps)
        assert any("actions/upload-artifact@" in step.get("uses", "") and
                   step["if"] == "always()" for step in steps)
        assert "github.event.pull_request.head.repo.full_name" in job["runs-on"]
        assert "ubuntu-24.04" in job["runs-on"]
    assert jobs["firmware"]["strategy"]["matrix"]["target"] == ["desk", "production"]
    gate = jobs["esphome-validation"]
    assert gate["needs"] == "firmware" and gate["if"] == "always()"
    assert "needs.firmware.result" in gate["steps"][0]["env"]["RESULT"]
    assert 'test "$RESULT" = success' in gate["steps"][0]["run"]
    assert "hapsic-build" in jobs["firmware"]["runs-on"]
    assert "HAPSIC_HALO_BUILDS" in jobs["firmware"]["runs-on"]


def test_hook_isolates_nested_git_and_propagates_failures(tmp_path):
    subprocess.run(["git", "init", "-q", str(tmp_path)], check=True)
    (tmp_path / "run_presubmit.sh").write_text(
        '[[ -z ${GIT_DIR+x} && -z ${GIT_WORK_TREE+x} && -z ${GIT_INDEX_FILE+x} ]] || exit 88\n'
        'exit 42\n'
    )
    env = dict(os.environ, GIT_DIR=str(tmp_path / ".git"), GIT_WORK_TREE=str(tmp_path),
               GIT_INDEX_FILE=str(tmp_path / ".git/index"))
    result = subprocess.run(["bash", str(ROOT / ".githooks/pre-push")], cwd=tmp_path,
                            env=env, capture_output=True, text=True)
    assert result.returncode == 42, result


def _prepare_mock_presubmit(tmp_path):
    import shutil
    for filename in ("run_presubmit.sh", "run_all_tests.sh", "run_cpp.sh", "verify.sh"):
        shutil.copy(ROOT / filename, tmp_path / filename)
    component = Path("components/hapsic/__init__.py")
    (tmp_path / component.parent).mkdir(parents=True)
    shutil.copy(ROOT / component, tmp_path / component)
    (tmp_path / "scripts").mkdir()
    (tmp_path / "scripts/cache_m5gfx.sh").write_text('echo "cache $1#$2" >> commands\n')
    local = tmp_path / ".venv/bin"
    local.mkdir(parents=True)
    (local / "activate").write_text('export PATH="$PWD/.venv/bin:$PATH"\n')
    for command in ("git", "ruff", "clang-format", "python3", "esphome"):
        script = local / command
        script.write_text('#!/bin/bash\necho "${0##*/} $*" >> commands\n'
                          'if [[ ${0##*/} == git ]]; then echo .githooks; fi\n')
        script.chmod(0o755)
    (tmp_path / "simulation_data_sorted.csv").touch()
    program = tmp_path / ".esphome/build/hapsic-scenarios/.pioenvs/hapsic-scenarios/program"
    program.parent.mkdir(parents=True)
    program.write_text('#!/bin/bash\necho "SCENARIO SIMULATION STARTED Sim Total CFM Loss"\n')
    program.chmod(0o755)
    return component


@pytest.mark.parametrize("mode", ["", "--firmware", "--native", "--desk", "--production"])
def test_presubmit_partitions_preserve_all_commands(tmp_path, mode):
    component = _prepare_mock_presubmit(tmp_path)
    env = dict(os.environ, CI="true")
    subprocess.run(["bash", "run_presubmit.sh"] + ([mode] if mode else []),
                   cwd=tmp_path, env=env, check=True, capture_output=True, text=True)
    commands = (tmp_path / "commands").read_text().splitlines()
    sources = [line for line in commands if line.startswith("cache ")]
    assert len(sources) == int(mode != "--native")
    if sources:
        assert sources[0].startswith("cache https://github.com/m5stack/M5GFX.git#")
        assert f'"{sources[0][6:]}"' in (ROOT / component).read_text()
    for command in ("python3 -m pytest -q", "python3 verify_legacy_control.py",
                    "python3 verify_diagnostic_control.py", "esphome compile tests_scenarios.yaml",
                    "python3 test_offline_parity.py"):
        assert commands.count(command) == int(mode in ("", "--native")), command
    for suffix in ("", "_desk", "_diagnostics", "_desk_diagnostics"):
        for operation in ("config", "clean", "compile"):
            command = f"esphome {operation} stamplc{suffix}.yaml"
            expected = mode in ("", "--firmware") or mode == ("--desk" if "_desk" in suffix else "--production")
            assert commands.count(command) == int(expected), command


def test_local_presubmit_uses_incremental_builds_and_discards_stale_binaries(tmp_path):
    _prepare_mock_presubmit(tmp_path)
    stale_bins = [
        tmp_path / ".esphome/build/hapsic-desk/.pioenvs/hapsic-desk/firmware.bin",
        tmp_path / ".esphome/.esphome/build/hapsic-desk-diagnostics/.pioenvs/hapsic-desk/firmware.elf",
        tmp_path / ".esphome/.esphome/build/hapsic-production-diagnostics/.pioenvs/stamplc-hapsic/firmware.factory.bin",
        tmp_path / ".esphome/build/stamplc-hapsic/.pioenvs/stamplc-hapsic/firmware.ota.bin",
    ]
    for path in stale_bins:
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_bytes(b"stale")
    env = {k: v for k, v in os.environ.items() if k not in ("CI", "HAPSIC_PRESUBMIT_CLEAN")}
    subprocess.run(["bash", "run_presubmit.sh", "--firmware"],
                   cwd=tmp_path, env=env, check=True, capture_output=True, text=True)
    commands = (tmp_path / "commands").read_text().splitlines()
    for path in stale_bins:
        assert not path.exists(), f"Stale binary was not discarded: {path}"
    for suffix in ("", "_desk", "_diagnostics", "_desk_diagnostics"):
        assert commands.count(f"esphome config stamplc{suffix}.yaml") == 1
        assert commands.count(f"esphome compile stamplc{suffix}.yaml") == 1
        assert commands.count(f"esphome clean stamplc{suffix}.yaml") == 0

    # Explicit --clean forces full clean builds even locally.
    (tmp_path / "commands").unlink()
    subprocess.run(["bash", "run_presubmit.sh", "--firmware", "--clean"],
                   cwd=tmp_path, env=env, check=True, capture_output=True, text=True)
    clean_commands = (tmp_path / "commands").read_text().splitlines()
    for suffix in ("", "_desk", "_diagnostics", "_desk_diagnostics"):
        assert clean_commands.count(f"esphome clean stamplc{suffix}.yaml") == 1
