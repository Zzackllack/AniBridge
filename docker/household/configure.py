"""Local settings import and client handoff. No HTTP management surface."""

import argparse
import json
import os
import sys
from pathlib import Path

from catalog_core.files import atomic_write

from .bootstrap import locked_setup
from .settings import load_settings


def apply(root: Path, raw: bytes) -> None:
    config = root / "config"
    if len(raw) > 65536:
        raise ValueError("settings.json exceeds 64 KiB")
    # Validate before replacing the live file. A rejected edit leaves both
    # the current settings and all generated credentials untouched.
    with locked_setup(root):
        draft = config / "settings.draft"
        try:
            atomic_write(draft, raw)
            load_settings(draft)
            atomic_write(config / "settings.json", raw)
        finally:
            draft.unlink(missing_ok=True)


def show_clients(credentials: Path) -> None:
    # Docker captures standard streams. Address the interactive terminal
    # directly and fail closed if the process has no controlling terminal.
    terminal = os.open("/dev/tty", os.O_WRONLY | os.O_NOCTTY)
    try:
        if not os.isatty(terminal):
            raise OSError("no controlling terminal")
        keys = json.loads(credentials.read_bytes())
        message = (
            f"Indexer key {keys['INDEXER_API_KEY']}\n"
            "qBittorrent user anibridge\n"
            f"qBittorrent password {keys['QBIT_PASSWORD']}\n"
        )
        os.write(terminal, message.encode())
    finally:
        os.close(terminal)


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("command", choices=("apply", "clients"))
    args = parser.parse_args()
    if args.command == "clients":
        if not sys.stdout.isatty():
            parser.error("use an interactive docker compose exec terminal")
        try:
            show_clients(Path("/data/credentials.json"))
        except (OSError, ValueError, KeyError):
            parser.error("check the interactive terminal and private credentials file")
        return
    if os.getuid() == 0:
        from .bootstrap import identity

        os.setgroups([])
        os.setgid(identity("PGID"))
        os.setuid(identity("PUID"))
    os.umask(0o077)
    try:
        apply(Path("/"), sys.stdin.buffer.read(65537))
    except (ValueError, RuntimeError, OSError) as exc:
        parser.error(str(exc))
    print("Saved settings. Start the household with docker compose up -d.")


if __name__ == "__main__":
    main()
