"""Local diagnostics. A missing first publication must never fail liveness."""

import argparse
import json
import os
import subprocess
import time
from http.client import HTTPConnection, HTTPException
from pathlib import Path

from .indexing import explain


def request(
    host: str,
    port: int,
    path: str,
    body: bytes | None = None,
    token: str = "",
    *,
    timeout: float = 1,
) -> tuple[int, bytes]:
    # No redirect following or environment proxies for local credentials.
    client = HTTPConnection(host, port, timeout=timeout)
    try:
        headers = {"Authorization": f"Bearer {token}"} if token else {}
        client.request("GET" if body is None else "POST", path, body, headers)
        response = client.getresponse()
        return response.status, response.read(2 * 1024**2 + 1)
    finally:
        client.close()


def check_processes(aio: bool) -> str | None:
    if aio:
        result = subprocess.run(
            ["supervisorctl", "-c", "/etc/supervisor/supervisord.conf", "status"],
            capture_output=True,
            text=True,
            timeout=2,
            check=False,
        )
        states = {
            fields[0]: fields[1]
            for line in result.stdout.splitlines()
            if len(fields := line.split()) >= 2
        }
        if any(
            states.get(role) in {"FATAL", "STOPPED", "EXITED"}
            for role in ("api", "metadata", "collector")
        ):
            return "failed: inspect supervisorctl status and container logs"
        if any(
            states.get(role) != "RUNNING" for role in ("api", "metadata", "collector")
        ):
            return "starting: waiting for supervised processes"
    if request("127.0.0.1", 8000, "/health")[0] != 200:
        return "failed: API health check"
    # Check routing and authentication without touching a catalog or submitting work.
    if (
        request("127.0.0.1" if aio else "metadata", 8080, "/catalog/v1/query", b"{}")[0]
        != 401
    ):
        return "failed: private reader authentication check"
    return None


def publication(host: str, site: str, token: str) -> tuple[str, bool]:
    body = json.dumps(
        {"operation": "recent", "provider": site, "params": {"t": "search"}, "limit": 1}
    ).encode()
    code, raw = request(host, 8080, "/catalog/v1/query", body, token, timeout=4)
    if code == 503 and json.loads(raw) == {"error": "catalog_pending"}:
        return "no readable publication yet", False
    if code != 200:
        return f"reader returned HTTP {code}", False
    row = json.loads(raw)
    return f"revision {row['revision']}, {row['total']} recent releases", bool(
        row["rows"]
    )


def progress() -> dict:
    # Let the worker interpret its private schema. Run the read-only status
    # command as the data owner even when invoked via a root Docker exec.
    command = [
        "/opt/worker/bin/python",
        "-m",
        "catalog_worker.cli",
        "--config",
        "/config/worker.json",
        "--status",
    ]
    if os.getuid() == 0:
        owner = Path("/state").stat()
        command[:0] = ["gosu", f"{owner.st_uid}:{owner.st_gid}"]
    result = subprocess.run(command, capture_output=True, timeout=15, check=True)
    return json.loads(result.stdout)["providers"]


def report(aio: bool) -> None:
    config = json.loads(Path("/config/worker.json").read_text())
    token = Path("/config/metadata-token").read_text().strip()
    ledgers = progress() if aio else {}
    print(f"Indexing profile {config.get('indexing_profile', 'legacy')}")
    explain()
    available = 0
    failed = False
    for site in config["providers"]:
        detail, ready = publication("127.0.0.1" if aio else "metadata", site, token)
        available += int(ready)
        pointer = (
            Path("/read") / ("" if site == "aniworld.to" else site) / "current.json"
        )
        failed |= detail.startswith("reader returned") or (
            aio and not ready and pointer.exists() and detail.startswith("no readable")
        )
        print(f"{site}: {detail}")
        if (ledger := ledgers.get(site)) and "counts" in ledger:
            mapping = ledger["mapping"]
            outcome = ledger["state"]
            failed |= ledger["operational_state"] == "blocked" or outcome in {
                "clock_error",
                "transport_error",
                "parser_error",
                "storage_full",
            }
            print(
                f"  {ledger['counts']['title']} discovered, {mapping['title_mapped']} mapped, "
                f"{mapping['episode_mapped']} mapped episodes, "
                f"{ledger['counts']['release']} observed releases, last state {outcome}"
            )
            if ledger["blocked_until"] > time.time():
                print(
                    f"  Provider cooldown. Retry in {int(ledger['blocked_until'] - time.time()) + 1}s."
                )
            if not ledger["listing_checked_at"]:
                print("  Initial listing incomplete. Missing titles may still appear.")
            queue = ledger["progress"]["canonical_queue"]
            if config.get("indexing_profile") == "lightweight":
                print(f"  {queue['never_checked']} titles awaiting a mapping request")
            print(
                f"  {queue['due_now']} mapping checks due, {mapping['ambiguous_ids']} ambiguous IDs, {ledger['failed_pages']} failed pages"
            )
    if failed or 0 < available < len(config["providers"]):
        print("degraded: inspect collector logs and retry the specific search")
    elif available:
        print("ready: confirm the requested ID and language with household.prepare")
    else:
        print("indexing: check collector progress and retry after discovery")


def main() -> None:
    parser = argparse.ArgumentParser()
    parser.add_argument(
        "--health", action="store_true", help="process and HTTP checks only"
    )
    args = parser.parse_args()
    aio = Path("/opt/worker/bin/python").exists()
    try:
        problem = check_processes(aio)
        if problem:
            raise SystemExit(problem)
        if not args.health:
            report(aio)
    except OSError, HTTPException, ValueError, KeyError, subprocess.SubprocessError:
        raise SystemExit(
            "unavailable: check startup, volume permissions and service logs"
        ) from None


if __name__ == "__main__":
    main()
