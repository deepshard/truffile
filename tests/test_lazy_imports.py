import importlib
import subprocess
import sys
from pathlib import Path
from types import ModuleType

import pytest

import truffile


REPO_ROOT = Path(__file__).resolve().parent.parent


def test_import_truffile_does_not_eagerly_load_heavy_deps():
    code = (
        "import sys, truffile; "
        "loaded = [m for m in ('truffile.sdk', 'truffile.app_runtime', 'mcp', 'pydantic', 'aiohttp', 'grpc') if m in sys.modules]; "
        "assert not loaded, f'eagerly imported: {loaded}'"
    )
    proc = subprocess.run(
        [sys.executable, "-c", code],
        cwd=str(REPO_ROOT),
        env={"PYTHONPATH": str(REPO_ROOT)},
        capture_output=True,
        text=True,
        check=False,
    )
    assert proc.returncode == 0, proc.stderr or proc.stdout


def test_lazy_sdk_attr_resolves_when_sdk_available_and_raises_attribute_error_otherwise(monkeypatch):
    fake_sdk = ModuleType("truffile.sdk")
    marker = object()
    fake_sdk.ForegroundApp = marker

    truffile.__dict__.pop("ForegroundApp", None)
    monkeypatch.setitem(sys.modules, "truffile.sdk", fake_sdk)
    try:
        assert truffile.ForegroundApp is marker
    finally:
        truffile.__dict__.pop("ForegroundApp", None)

    def missing_sdk(name, package=None):
        if (package == "truffile" and name == ".sdk") or name == "truffile.sdk":
            raise ImportError("no bundled app_runtime")
        return real_import_module(name, package)

    real_import_module = importlib.import_module
    monkeypatch.setattr(importlib, "import_module", missing_sdk)
    monkeypatch.delitem(sys.modules, "truffile.sdk", raising=False)

    with pytest.raises(AttributeError):
        _ = truffile.ForegroundApp


def test_app_runtime_alias_loads_lazily_without_shadowing(monkeypatch):
    fake_pkg = ModuleType("truffile.app_runtime")
    fake_pkg.__path__ = []
    fake_sub = ModuleType("truffile.app_runtime.background")
    fake_sub.BackgroundWorkerApp = object()
    fake_pkg.background = fake_sub

    monkeypatch.delitem(sys.modules, "app_runtime", raising=False)
    monkeypatch.delitem(sys.modules, "app_runtime.background", raising=False)
    monkeypatch.setitem(sys.modules, "truffile.app_runtime", fake_pkg)
    monkeypatch.setitem(sys.modules, "truffile.app_runtime.background", fake_sub)
    monkeypatch.setattr(
        importlib.machinery.PathFinder,
        "find_spec",
        classmethod(lambda cls, name, path=None, target=None: None),
    )

    imported_pkg = importlib.import_module("app_runtime")
    imported_sub = importlib.import_module("app_runtime.background")
    assert imported_pkg is fake_pkg
    assert imported_sub is fake_sub
    assert imported_sub.BackgroundWorkerApp is fake_sub.BackgroundWorkerApp
