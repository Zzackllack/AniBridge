"""Test-only fixture dispatcher for isolated AIO client acceptance.

Mounted read-only at /fixture during the household acceptance run. The AIO
image contains two separate Python environments: the API/job environment and
the catalog worker environment. Each process gets only the fixture appropriate
for it. No fixture code is packaged into any runtime image.
"""

from __future__ import annotations

import os
import runpy
import sys
from pathlib import Path


def _worker_command() -> bool:
    try:
        command = (
            Path("/proc/self/cmdline")
            .read_bytes()
            .replace(b"\0", b" ")
            .decode("utf-8", "replace")
        )
    except OSError:
        return False
    return (
        "--serve" not in command
        and "--status" not in command
        and ("catalog_worker.cli" in command or "anibridge-catalog-worker" in command)
    )


def _install() -> None:
    # API/job environment: reuse the existing generated-media input hooks.
    # The supervised job child strips custom environment variables, so fall
    # back to a scenario marker written by the test driver on fixture-control.
    if sys.prefix == "/app/.venv":
        hook = os.environ.get("HOUSEHOLD_AIO_DOWNLOAD_HOOK")
        if not hook:
            marker = Path("/fixture-control/scenario")
            try:
                scenario = marker.read_text().strip()
            except OSError:
                return
            hook = "filmo" if scenario == "movie" else "hook"
        directory = "filmo_hooks" if hook == "filmo" else "hooks"
        path = Path("/query-pilot-acceptance") / directory / "sitecustomize.py"
        if path.is_file():
            runpy.run_path(str(path), run_name="household_acceptance_download_hook")
        return
    if not os.environ.get("HOUSEHOLD_AIO_FIXTURE"):
        return
    # Catalog worker environment: install the cold provider/canonical fixture.
    if sys.prefix == "/opt/worker" and _worker_command():
        fixture_dir = str(Path(__file__).resolve().parent)
        if fixture_dir not in sys.path:
            sys.path.insert(0, fixture_dir)
        import worker_fixture  # noqa: PLC0415

        worker_fixture.install()


_install()
