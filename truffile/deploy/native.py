"""Bundle uploads and account setup through the firmware's native installer."""

from __future__ import annotations

import asyncio
import contextlib
import fnmatch
import hashlib
import math
import os
import re
import shutil
import tempfile
import zipfile
from dataclasses import dataclass
from pathlib import Path, PurePosixPath

import grpc
import httpx
import yaml
from truffle.os.installer_pb2 import AppInstallRequest, APP_INSTALL_SOURCE_TYPE_FILE

MAX_BUNDLE_BYTES = 200 * 1024 * 1024
_CHUNK_BYTES = 1024 * 1024
_EXCLUDED = {".git", ".venv", "venv", "__pycache__", ".pytest_cache", ".mypy_cache", ".ruff_cache"}


def _manifest(raw: str) -> dict:
    config = yaml.safe_load(raw)
    if not isinstance(config, dict) or not isinstance(config.get("metadata"), dict):
        raise ValueError("truffile.yaml must contain a metadata mapping")
    version = config.get("truffile_version", 1)
    if isinstance(version, bool) or not isinstance(version, int) or version < 1:
        raise ValueError("truffile_version must be a positive integer")
    for key in ("name", "bundle_id"):
        if not isinstance(config["metadata"].get(key), str) or not config["metadata"][key].strip():
            raise ValueError(f"metadata.{key} is required")
    return config


def _safe_member(name: str) -> bool:
    path = PurePosixPath(name)
    return bool(name) and not path.is_absolute() and ".." not in path.parts and "\\" not in name


def _is_ignored_dir(rel_dir: str, patterns: list[str]) -> bool:
    for p in patterns:
        prefix = p.rstrip("/")
        if rel_dir == prefix or rel_dir.startswith(prefix + "/"):
            return True
    return False


def bundle_files(directory: Path):
    ignore = directory / ".truffleignore"
    patterns = [line.strip() for line in ignore.read_text().splitlines()
                if line.strip() and not line.lstrip().startswith("#")] if ignore.exists() else []
    collected: list[tuple[Path, str]] = []
    for dirpath, dirnames, filenames in os.walk(directory, followlinks=False):
        root_path = Path(dirpath)
        kept_dirs: list[str] = []
        for name in dirnames:
            entry = root_path / name
            rel = entry.relative_to(directory).as_posix()
            if name in _EXCLUDED or _is_ignored_dir(rel, patterns):
                continue
            if entry.is_symlink():
                raise ValueError(f"Bundle symlinks are not supported: {rel}")
            kept_dirs.append(name)
        dirnames[:] = kept_dirs

        for name in filenames:
            entry = root_path / name
            rel = entry.relative_to(directory).as_posix()
            if name in {".env", ".DS_Store", ".truffleignore"} or name.startswith(".env.") or entry.suffix == ".truffle":
                continue
            if any(fnmatch.fnmatchcase(rel, p) or rel.startswith(p.rstrip("/") + "/") for p in patterns):
                continue
            if entry.is_symlink():
                raise ValueError(f"Bundle symlinks are not supported: {rel}")
            if entry.is_file():
                collected.append((entry, rel))

    collected.sort(key=lambda item: item[0])
    yield from collected


def _copy_and_hash(source: Path, dest: Path, *, max_bytes: int) -> str:
    digest = hashlib.sha256()
    written = 0
    with source.open("rb") as src_fh, dest.open("wb") as dst_fh:
        while chunk := src_fh.read(_CHUNK_BYTES):
            written += len(chunk)
            if written > max_bytes:
                raise ValueError("Bundle exceeds the 200 MiB limit")
            digest.update(chunk)
            dst_fh.write(chunk)
    return digest.hexdigest()


@dataclass
class NativeBundle:
    path: Path
    config: dict
    sha256: str


@contextlib.contextmanager
def prepare_bundle(source: Path, *, exclude_paths=()):
    """Package without rewriting the manifest. Firmware performs semantic validation."""
    source = source.resolve()
    excluded = {Path(path).resolve() for path in exclude_paths if path}
    with tempfile.TemporaryDirectory(prefix="truffile-bundle-") as temporary:
        archive = Path(temporary) / "app.truffle"
        if source.is_dir():
            config = _manifest((source / "truffile.yaml").read_text())
            total = 0
            with zipfile.ZipFile(archive, "w", compression=zipfile.ZIP_DEFLATED) as output:
                for path, rel in bundle_files(source):
                    if excluded and path.resolve() in excluded:
                        continue
                    st = path.stat()
                    total += st.st_size
                    if total > MAX_BUNDLE_BYTES:
                        raise ValueError("Bundle exceeds the 200 MiB limit")
                    info = zipfile.ZipInfo(rel, date_time=(1980, 1, 1, 0, 0, 0))
                    info.external_attr = (st.st_mode & 0xFFFF) << 16
                    info.compress_type = zipfile.ZIP_DEFLATED
                    with path.open("rb") as src_fh, output.open(info, "w") as dst_fh:
                        shutil.copyfileobj(src_fh, dst_fh, _CHUNK_BYTES)
            with archive.open("rb") as fh:
                sha256 = hashlib.file_digest(fh, "sha256").hexdigest()
        elif source.is_file():
            if source.stat().st_size > MAX_BUNDLE_BYTES:
                raise ValueError("Bundle exceeds the 200 MiB limit")
            # Snapshot the supplied bundle so its hash and uploaded bytes agree.
            sha256 = _copy_and_hash(source, archive, max_bytes=MAX_BUNDLE_BYTES)
            config = None
        else:
            raise ValueError(f"App directory or .truffle bundle not found: {source}")
        with zipfile.ZipFile(archive) as contents:
            entries = contents.infolist()
            if sum(item.file_size for item in entries) > MAX_BUNDLE_BYTES:
                raise ValueError("Expanded bundle exceeds the 200 MiB limit")
            if any(not _safe_member(item.filename) or (item.external_attr >> 16) & 0o170000 == 0o120000 for item in entries):
                raise ValueError("Bundle contains an unsafe path or symlink")
            if len({item.filename for item in entries}) != len(entries):
                raise ValueError("Bundle contains duplicate file paths")
            config = _manifest(contents.read("truffile.yaml").decode("utf-8"))
        yield NativeBundle(archive, config, sha256)


async def install_native(client, *, mode: str, handle_modal, progress=None,
                         bundle: NativeBundle | None = None, app_uuid: str | None = None,
                         connection_id: str | None = None, timeout: float = 900) -> dict:
    """Run one install operation; never automatically retry a mutation."""
    if not client.stub:
        raise RuntimeError("not connected")
    if not math.isfinite(timeout) or timeout <= 0:
        raise ValueError("timeout must be a positive finite number")
    if mode not in {"install", "update", "replace", "add", "reconnect"}:
        raise ValueError("unknown install mode")
    if mode != "install" and not app_uuid:
        raise ValueError("app_uuid is required")
    if mode == "reconnect" and not connection_id:
        raise ValueError("connection_id is required")
    if mode in {"install", "update", "replace"} and bundle is None:
        raise ValueError("bundle is required")
    if mode in {"add", "reconnect"} and bundle is not None:
        raise ValueError("account setup uses the installed bundle; do not supply a bundle")
    metadata = list(client._metadata)
    if mode in {"update", "replace"}:
        if not await client.supports_developer_uploads():
            raise RuntimeError("This firmware does not expose developer uploads. Upgrade PyFW before using --update or --replace; no app was changed.")
        metadata.append(("truffile-developer-upload", "1"))
    initial = AppInstallRequest()
    if mode in {"install", "replace"}:
        source = initial.start_new.source
        if mode == "replace":
            initial.start_new.replace_app_uuid = app_uuid
    elif mode == "update":
        initial.start_update.app_uuid = app_uuid
        source = initial.start_update.source
    elif mode == "add":
        initial.start_add_connection.app_uuid = app_uuid
    else:
        initial.start_reconnect.app_uuid = app_uuid
        initial.start_reconnect.connection_id = connection_id
    if bundle is not None:
        source.source_type = APP_INSTALL_SOURCE_TYPE_FILE
        source.release.bundle_sha256 = bundle.sha256
        source.release.display_version = f"local-{bundle.sha256[:12]}"

    stream = client.stub.Apps_InstallApp(metadata=metadata)
    finished = False
    uploaded = False
    read_task = None
    prompt_task = None
    async def abort():
        request = AppInstallRequest()
        request.user_action.abort.SetInParent()
        with contextlib.suppress(Exception):
            await asyncio.wait_for(stream.write(request), 2)
    try:
        async with asyncio.timeout(timeout):
            await stream.write(initial)
            read_task = asyncio.create_task(stream.read())
            while True:
                waiting = {read_task}
                if prompt_task is not None:
                    waiting.add(prompt_task)
                done, _ = await asyncio.wait(waiting, return_when=asyncio.FIRST_COMPLETED)
                # Firmware can expire or finish setup while the terminal is
                # waiting for input. A received terminal response takes
                # precedence over any paste that is also ready.
                if read_task not in done:
                    action = prompt_task.result()
                    prompt_task = None
                    if action is not None:
                        request = AppInstallRequest()
                        request.user_action.CopyFrom(action)
                        await stream.write(request)
                    continue
                response = read_task.result()
                read_task = None
                if response is grpc.aio.EOF:
                    raise RuntimeError("Installer disconnected before completion. Inspect the app before retrying.")
                if response.HasField("install_error"):
                    raise RuntimeError(response.install_error.error_message)
                if response.HasField("install_loading") and progress:
                    progress(response.install_loading.loading_message)
                if not response.HasField("install_modal"):
                    read_task = asyncio.create_task(stream.read())
                    continue
                modal = response.install_modal
                if prompt_task is not None:
                    # A newer modal replaces the previous interaction. Its
                    # cleanup also closes any localhost callback listener.
                    prompt_task.cancel()
                    await asyncio.gather(prompt_task, return_exceptions=True)
                    prompt_task = None
                if modal.HasField("upload_file_modal"):
                    route = modal.upload_file_modal.upload_uri_path
                    if bundle is None or uploaded or not re.fullmatch(r"/containers/[A-Za-z0-9_-]+/source/upload", route):
                        raise RuntimeError("Installer returned an unexpected upload request")
                    base = client.address if "://" in client.address else f"http://{client.address}"
                    async with httpx.AsyncClient(timeout=90, trust_env=False) as http:
                        with bundle.path.open("rb") as data:
                            result = await http.post(base.rstrip("/") + route,
                                files={"file": ("app.truffle", data, "application/zip")},
                                headers=dict(client._metadata))
                        result.raise_for_status()
                    uploaded = True
                elif modal.HasField("finish_modal"):
                    finish = modal.finish_modal
                    finished = True
                    if bundle is not None and not uploaded:
                        raise RuntimeError("Firmware completed without receiving the bundle. Inspect the app; the requested code was not uploaded.")
                    # A finish modal is terminal; some firmware closes the stream
                    # immediately. Never write another action after it.
                    return {"app_uuid": finish.app_uuid, "connection_id": finish.connection_id,
                            "mode": mode, "bundle_sha256": bundle.sha256 if bundle else None}
                else:
                    prompt_task = asyncio.create_task(handle_modal(modal))
                read_task = asyncio.create_task(stream.read())
    except TimeoutError as exc:
        raise RuntimeError("Installer timed out. Cancellation was requested; inspect the app before retrying.") from exc
    finally:
        if prompt_task is not None:
            prompt_task.cancel()
            await asyncio.gather(prompt_task, return_exceptions=True)
        if not finished:
            await abort()
        stream.cancel()
        if read_task is not None:
            read_task.cancel()
            await asyncio.gather(read_task, return_exceptions=True)
