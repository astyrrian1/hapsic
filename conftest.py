"""Pytest conftest — makes hapsic_controller importable without __init__.py.

AppDaemon resolves `module: hapsic_controller` to the *file*
hapsic_controller.py.  If an __init__.py sits next to it, Python treats
the directory as a package and AppDaemon loads the (empty) __init__
instead → MissingAppClass crash.

This conftest uses importlib to load the .py file directly, so:
  • No __init__.py is needed anywhere under apps/
  • `import hapsic_controller` works in every test
  • The real module path stays out of sys.path (no accidental shadowing)
"""

import importlib.util
import json
import os
import shutil
import subprocess
import sys
import time
import types
from pathlib import Path

import pytest

_REAL_TIME = time.time
_NATIVE_ADAPTER_BINARY = None


def get_native_adapter_runner(tmp_path_factory):
    """Compile tests/native/adapter.cpp once per pytest session across all importers."""
    global _NATIVE_ADAPTER_BINARY
    root = Path(__file__).resolve().parent
    if _NATIVE_ADAPTER_BINARY is None or not _NATIVE_ADAPTER_BINARY.is_file():
        build = tmp_path_factory.mktemp("native-firmware")
        adapter = root / "tests/native/adapter.cpp"
        assert adapter.is_file(), "actual-source native adapter is not implemented"
        binary = build / "hapsic-native"
        compiler = ["ccache", "c++"] if (shutil.which("ccache") and not os.environ.get("CCACHE_DISABLE")) else ["c++"]
        subprocess.run(
            [
                *compiler,
                "-std=c++17",
                "-g",
                "-O1",
                "-fsanitize=address,undefined",
                "-fno-omit-frame-pointer",
                "-I",
                str(root / "tests/native/include"),
                "-I",
                str(root),
                str(adapter),
                "-o",
                str(binary),
            ],
            check=True,
            capture_output=True,
            text=True,
        )
        _NATIVE_ADAPTER_BINARY = binary

    binary = _NATIVE_ADAPTER_BINARY

    def run(commands):
        result = subprocess.run([str(binary)], input=commands, text=True, capture_output=True, check=True)
        return [json.loads(line) for line in result.stdout.splitlines()]

    return run


@pytest.fixture(autouse=True)
def isolate_legacy_clock(monkeypatch):
    """Legacy standalone helpers assign time.time directly; restore it per test."""
    monkeypatch.setattr(time, "time", _REAL_TIME)

# ---------------------------------------------------------------------------
# 1. Stub appdaemon before anything tries to import it
# ---------------------------------------------------------------------------
_appdaemon = types.ModuleType("appdaemon")
sys.modules["appdaemon"] = _appdaemon

_plugins = types.ModuleType("appdaemon.plugins")
_appdaemon.plugins = _plugins
sys.modules["appdaemon.plugins"] = _plugins

_hass = types.ModuleType("appdaemon.plugins.hass")
_plugins.hass = _hass
sys.modules["appdaemon.plugins.hass"] = _hass

_hassapi = types.ModuleType("appdaemon.plugins.hass.hassapi")
_hass.hassapi = _hassapi
sys.modules["appdaemon.plugins.hass.hassapi"] = _hassapi


class _MockHass:
    """Minimal stub so HapsicController can be instantiated."""

    def __init__(self):
        self.states = {}
        self.args = {}

    def get_state(self, entity_id, attribute=None):
        return self.states.get(entity_id)

    def call_service(self, service, **kwargs):
        pass

    def log(self, msg, level="INFO"):
        pass

    def turn_on(self, entity_id, **kwargs):
        pass

    def turn_off(self, entity_id, **kwargs):
        pass

    def run_every(self, callback, start, interval):
        pass

    def listen_state(self, cb, entity_id):
        pass


_hassapi.Hass = _MockHass

# ---------------------------------------------------------------------------
# 2. Load hapsic_controller.py by file path (no __init__.py required)
# ---------------------------------------------------------------------------
_controller_path = Path(__file__).parent / "apps" / "hapsic-controller" / "hapsic_controller.py"
def load_controller(name="hapsic_controller", register=sys.modules.__setitem__):
    """Load the sole controller source with isolated globals when requested."""
    spec = importlib.util.spec_from_file_location(name, _controller_path)
    module = importlib.util.module_from_spec(spec)
    register(name, module)
    spec.loader.exec_module(module)
    return module


_mod = load_controller()
