"""Provision a fresh household or validate an existing installation before startup."""

import argparse
import hashlib
import json
import os
import re
import secrets
import shutil
import stat
import tempfile
from contextlib import ExitStack, closing, contextmanager
from pathlib import Path

from catalog_core.files import ProcessLock, atomic_write, fsync_directory

from .settings import (
    CREDENTIALS,
    DEFAULTS,
    generated_worker_config,
    load_settings,
    worker_config,
)

MANAGED = ("config", "data", "state", "read", "demand")
MARKER = ".household-v1"
MIN_FREE = 2_000_000_000


def identity(name: str) -> int:
    value = os.getenv(name, "1000")
    if not re.fullmatch(r"[1-9][0-9]{0,9}", value) or int(value) >= 2**31:
        raise ValueError(f"{name} must be a positive numeric ID below 2147483648")
    return int(value)


def prepare_mounts(root: Path, uid: int, gid: int) -> None:
    mounts = set()
    for name in (*MANAGED, "downloads"):
        path = root / name
        path.mkdir(exist_ok=True)
        info = path.lstat()
        if not stat.S_ISDIR(info.st_mode) or (info.st_dev, info.st_ino) in mounts:
            raise ValueError(f"use a distinct directory for /{name}")
        mounts.add((info.st_dev, info.st_ino))
        expected_mode = 0o750 if name == "read" else 0o700
        if not any(path.iterdir()):
            # Never descend into user content and never retake a populated mount.
            os.chown(path, uid, gid, follow_symlinks=False)
            if name != "downloads":
                path.chmod(expected_mode)
        elif name != "downloads" and (
            (info.st_uid, info.st_gid) != (uid, gid)
            or stat.S_IMODE(info.st_mode) != expected_mode
        ):
            raise ValueError(
                f"/{name} must belong to PUID:PGID with mode {expected_mode:04o}. Restore the original IDs"
            )


def regular(path: Path, *, private: bool = False) -> bool:
    try:
        info = path.lstat()
    except FileNotFoundError:
        return False
    if (
        not stat.S_ISREG(info.st_mode)
        or info.st_nlink != 1
        or info.st_uid != os.getuid()
        or info.st_size > 65536
        or (private and info.st_mode & 0o077)
    ):
        raise ValueError(
            f"unsafe {path.name}. Restore a private regular file owned by PUID"
        )
    return True


def json_bytes(data: dict) -> bytes:
    return (json.dumps(data, indent=2) + "\n").encode()


def write_json(path: Path, data: dict) -> None:
    atomic_write(path, json_bytes(data))


def check_storage(root: Path) -> None:
    for name in (*MANAGED, "downloads"):
        path = root / name
        with tempfile.TemporaryFile(dir=path) as probe:
            probe.write(b"ok")
            probe.flush()
            os.fsync(probe.fileno())
        if shutil.disk_usage(path).free < MIN_FREE:
            raise ValueError(
                f"insufficient space on /{name}. Free at least 2 GB for startup"
            )


def has_foreign_files(directory: Path, allowed: set[str], target: str) -> bool:
    # atomic_write may be interrupted before its final rename. Only the
    # specific temporary name for this step is safe to leave behind.
    pattern = rf"\.{re.escape(target)}\.[0-9a-f]{{32}}\.tmp"
    return any(
        path.name not in allowed and not re.fullmatch(pattern, path.name)
        for path in directory.iterdir()
    )


def provision(root: Path, mode: str) -> None:
    config = root / "config"
    pending = config / ".initializing"
    settings = config / "settings.json"
    bearer = config / "metadata-token"
    credentials = root / "data/credentials.json"
    worker = config / "worker.json"
    initialized = regular(config / MARKER)
    interrupted = regular(pending)
    if not initialized and not interrupted:
        for name in MANAGED:
            allowed = {"setup.lock", "settings.json"} if name == "config" else set()
            if has_foreign_files(root / name, allowed, pending.name):
                raise ValueError(
                    f"unrecognized /{name}. Use empty volumes or restore the complete household backup"
                )
        atomic_write(pending, secrets.token_hex(16).encode())
    identity_file = config / MARKER if initialized else pending
    installation = identity_file.read_bytes()
    if not re.fullmatch(rb"[0-9a-f]{32}", installation):
        raise ValueError("invalid installation marker. Restore the complete backup")
    for name in MANAGED[1:]:
        marker = root / name / MARKER
        if not regular(marker) and not initialized:
            if has_foreign_files(marker.parent, set(), MARKER):
                raise ValueError(
                    f"unexpected contents in /{name} during initialization"
                )
            atomic_write(marker, installation)
        if not marker.exists() or marker.read_bytes() != installation:
            raise ValueError(
                f"/{name} belongs to another installation. Restore matching volumes"
            )
    for path in (settings, credentials, bearer, worker):
        if not regular(path, private=path in (credentials, bearer)) and initialized:
            raise ValueError(f"missing {path.name}. Restore the complete backup")
    if not settings.exists():
        write_json(settings, DEFAULTS)
    preferences = load_settings(settings)
    if not credentials.exists():
        write_json(credentials, {key: secrets.token_urlsafe(32) for key in CREDENTIALS})
    if not bearer.exists():
        atomic_write(bearer, (secrets.token_urlsafe(32) + "\n").encode())
    keys = json.loads(credentials.read_bytes())
    if (
        not isinstance(keys, dict)
        or keys.keys() != set(CREDENTIALS)
        or not all(
            isinstance(key, str) and re.fullmatch(r"[\w-]{43}", key, re.ASCII)
            for key in [*keys.values(), bearer.read_text().strip()]
        )
    ):
        raise ValueError("invalid credentials. Restore the private files from backup")
    # A valid profile in worker.json could be a manual edit or a previously
    # generated choice. Record the bytes we are about to generate so an
    # interrupted receipt write remains recoverable before another settings
    # change, while any other digest is still rejected as a manual edit.
    receipt = config / "worker.sha256"
    intent = config / "worker.intent"
    recorded = receipt.read_bytes() if regular(receipt) else None
    intent_digest = intent.read_bytes() if regular(intent) else None
    desired = worker_config(preferences, mode)
    desired_bytes = json_bytes(desired)
    if not worker.exists() or json.loads(worker.read_bytes()) != desired:
        if worker.exists():
            # Settings and topology can change, but never silently overwrite
            # edits made directly to an advanced worker configuration.
            previous = json.loads(worker.read_bytes())
            if not isinstance(previous, dict) or not isinstance(
                previous.get("providers"), dict
            ):
                raise ValueError(
                    "unrecognized worker.json. Restore the generated configuration"
                )
            current = hashlib.sha256(worker.read_bytes()).hexdigest().encode()
            edited = (
                recorded is not None
                and current != recorded
                and current != intent_digest
            )
            if edited or not generated_worker_config(previous, preferences):
                raise ValueError(
                    "worker.json was edited. Restore it and edit settings.json instead"
                )
        atomic_write(intent, hashlib.sha256(desired_bytes).hexdigest().encode())
        write_json(worker, desired)
    # A crash after replacing worker.json is safe: matching desired contents
    # repair a missing or stale receipt without touching the worker file.
    digest = hashlib.sha256(worker.read_bytes()).hexdigest().encode()
    if digest != recorded:
        atomic_write(receipt, digest)
    intent.unlink(missing_ok=True)
    if not initialized:
        os.replace(pending, config / MARKER)
        fsync_directory(config)


@contextmanager
def locked_setup(root: Path, *, repeat_split: bool = False):
    """Only an already configured, unchanged split project can skip writer locks."""
    config = root / "config"
    lock = config / "setup.lock"
    regular(lock)
    with closing(ProcessLock(lock)), ExitStack() as stack:
        worker = config / "worker.json"
        settings = config / "settings.json"
        unchanged = (
            repeat_split
            and regular(config / MARKER)
            and regular(worker)
            and regular(settings)
            and json.loads(worker.read_bytes())
            == worker_config(load_settings(settings), "split")
        )
        if not unchanged:
            for path in (root / "state/worker.lock", root / "data/household-api.lock"):
                if regular(path):
                    stack.enter_context(closing(ProcessLock(path)))
        yield


def initialize(mode: str, root: Path = Path("/")) -> None:
    os.umask(0o077)
    uid, gid = identity("PUID"), identity("PGID")
    prepare_mounts(root, uid, gid)
    if os.getuid() == 0:
        os.setgroups([])
        os.setgid(gid)
        os.setuid(uid)
    if (os.getuid(), os.getgid()) != (uid, gid):
        raise ValueError("initializer must run as root or configured PUID:PGID")
    with locked_setup(root, repeat_split=mode == "split"):
        check_storage(root)
        provision(root, mode)


def main() -> None:
    parser = argparse.ArgumentParser()
    parser.add_argument("mode", choices=("aio", "split"))
    try:
        initialize(parser.parse_args().mode)
    except (OSError, RuntimeError, ValueError) as exc:
        raise SystemExit(
            f"Household setup failed: {exc}. Check mounts, permissions and stopped writers."
        ) from None
    print("Household storage ready. Run python -m household.status after startup.")


if __name__ == "__main__":
    main()
