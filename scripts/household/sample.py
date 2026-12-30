"""Run inside each disposable container. Sample its whole cgroup, including children."""

import json
import time
from pathlib import Path


def publishing() -> bool:
    # Observe the real export child, without introducing delays in publication.
    for path in Path("/proc").glob("[0-9]*/cmdline"):
        try:
            if b"catalog_worker.query_publish" in path.read_bytes().split(b"\0"):
                return True
        except FileNotFoundError, PermissionError, ProcessLookupError:
            continue
    return False


def main() -> None:
    group = Path("/sys/fs/cgroup")
    start = time.monotonic()
    while time.monotonic() - start < 300:
        total = int((group / "memory.current").read_text())
        stats = dict(
            line.split() for line in (group / "memory.stat").read_text().splitlines()
        )
        used = total - int(stats["inactive_file"])
        print(json.dumps([time.time(), used, publishing()]), flush=True)
        time.sleep(0.05)


if __name__ == "__main__":
    main()
