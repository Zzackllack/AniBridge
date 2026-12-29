"""Enter one packaged role. Legacy API and worker entrypoints stay independent."""

import argparse
import os
from pathlib import Path

from catalog_core.files import ProcessLock

from .settings import api_environment


def main() -> None:
    parser = argparse.ArgumentParser()
    parser.add_argument("role", choices=("api", "metadata", "collector"))
    parser.add_argument("mode", choices=("aio", "split"))
    args = parser.parse_args()
    if not os.getuid() or not os.getgid():
        parser.error("household roles require a non-root PUID and PGID")
    os.umask(0o027)
    if args.role == "api":
        # The normal query-runtime lock comes *after* migration and job cleanup.
        # Keep a lifetime lock across exec, before either can touch a live API.
        owner = ProcessLock(Path("/data/household-api.lock"))
        os.set_inheritable(owner.file.fileno(), True)
        os.environ.update(api_environment(args.mode))
        os.environ.update(
            ANIBRIDGE_RELOAD="false",
            ANIBRIDGE_HOST="0.0.0.0",
            ANIBRIDGE_PORT="8000",
            DB_MIGRATE_ON_STARTUP="true",
            ANIBRIDGE_UPDATE_CHECK="false",
            DATA_DIR="/data",
            DOWNLOAD_DIR="/downloads",
            ANIBRIDGE_LOG_PATH="/dev/null",
        )
        os.execl("/app/.venv/bin/python", "/app/.venv/bin/python", "-m", "app.main")

    worker = "/opt/worker" if args.mode == "aio" else "/app/.venv"
    config = (
        "/run/reader" if args.mode == "aio" and args.role == "metadata" else "/config"
    )
    command = [
        f"{worker}/bin/python",
        "-m",
        "catalog_worker.cli",
        "--config",
        f"{config}/worker.json",
    ]
    if args.role == "metadata":
        os.environ.pop("CATALOG_DEMAND_DIR", None)
        command.extend(["--serve", "--token-file", f"{config}/metadata-token"])
    else:
        os.environ["CATALOG_DEMAND_DIR"] = "/demand"
    os.execv(command[0], command)


if __name__ == "__main__":
    main()
