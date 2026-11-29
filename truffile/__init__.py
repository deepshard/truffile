import os
import sys
from pathlib import Path

# Keep gRPC from enabling fork support in this CLI process.
os.environ["GRPC_ENABLE_FORK_SUPPORT"] = "false"


def _ensure_bundled_truffle_on_path() -> None:
    repo_root = Path(__file__).resolve().parent.parent
    bundled_truffle = repo_root / "truffle"
    if not bundled_truffle.is_dir():
        return

    repo_root_str = str(repo_root)
    if repo_root_str not in sys.path:
        sys.path.insert(0, repo_root_str)


_ensure_bundled_truffle_on_path()

try:
    from ._version import __version__
except ImportError:
    __version__ = "0.1.dev0"

# Lazy imports — the .client and .sdk (.app_runtime → mcp/pydantic/aiohttp) chains
# are heavy. Deferring them keeps CLI startup fast and avoids ugly tracebacks if
# the user hits Ctrl-C before main() even starts.
_SDK_LAZY_ATTRS = frozenset({
    "ForegroundApp",
    "BackgroundWorkerApp",
    "tool",
    "ok",
    "err",
    "OAuth",
    "AppHarness",
    "ToolSpec",
})

_LAZY_ATTRS: dict[str, str] = {
    "TruffleClient": ".client",
    "ExecResult": ".client",
    "UploadResult": ".client",
    "resolve_mdns": ".client",
    "NewSessionStatus": ".client",
    "parse_runtime_policy": ".schedule",
    **{attr: ".sdk" for attr in _SDK_LAZY_ATTRS},
}


class _AppRuntimeAliasLoader:
    """Expose a truffile.app_runtime module under the legacy app_runtime name."""

    def __init__(self, module):
        self._module = module

    def create_module(self, spec):
        return self._module

    def exec_module(self, module):
        return None


class _AppRuntimeAliasFinder:
    """Lazily alias app_runtime.* to truffile.app_runtime.* when needed."""

    def find_spec(self, fullname: str, path=None, target=None):
        if fullname != "app_runtime" and not fullname.startswith("app_runtime."):
            return None

        import importlib
        import importlib.machinery
        import importlib.util

        if fullname == "app_runtime":
            if importlib.machinery.PathFinder.find_spec("app_runtime") is not None:
                return None
            target_name = "truffile.app_runtime"
        else:
            # Respect an already-imported standalone app_runtime package.
            loaded_alias = sys.modules.get("app_runtime")
            loaded_truffile = sys.modules.get("truffile.app_runtime")
            if loaded_alias is not None and loaded_alias is not loaded_truffile:
                return None
            target_name = f"truffile.{fullname}"

        try:
            module = sys.modules.get(target_name) or importlib.import_module(target_name)
        except ImportError:
            return None

        sys.modules[fullname] = module
        return importlib.util.spec_from_loader(
            fullname,
            _AppRuntimeAliasLoader(module),
            is_package=hasattr(module, "__path__"),
        )


if not any(isinstance(finder, _AppRuntimeAliasFinder) for finder in sys.meta_path):
    sys.meta_path.insert(0, _AppRuntimeAliasFinder())


def __getattr__(name: str):
    mod_path = _LAZY_ATTRS.get(name)
    if mod_path is not None:
        import importlib
        try:
            mod = importlib.import_module(mod_path, __name__)
            val = getattr(mod, name)
        except (ImportError, AttributeError) as exc:
            if mod_path == ".sdk":
                raise AttributeError(f"module {__name__!r} has no attribute {name!r}") from exc
            raise
        globals()[name] = val
        return val
    raise AttributeError(f"module {__name__!r} has no attribute {name!r}")

__all__ = [
    "__version__",
    "TruffleClient",
    "ExecResult",
    "UploadResult",
    "resolve_mdns",
    "NewSessionStatus",
    "parse_runtime_policy",
    "ForegroundApp",
    "BackgroundWorkerApp",
    "tool",
    "ok",
    "err",
    "OAuth",
    "AppHarness",
    "ToolSpec",
]
