from __future__ import annotations

import json
from pathlib import Path

import httpx
from session import job_record, poll, qbit_jobs
from upstream import pilot_filmo, pilot_run


def summarize_samples(samples: list[dict], limit: int = 12) -> list[dict]:
    if len(samples) <= limit:
        return list(samples)
    half = limit // 2
    return samples[:half] + samples[-half:]


def media_digest(path: Path) -> str:
    return pilot_run.digest(path)


def assert_receipt(path: Path) -> str:
    digest_value = media_digest(path)
    receipt = json.loads(path.with_name(".verified-output.json").read_text())
    assert receipt["sha256"] == digest_value and receipt["size"] == path.stat().st_size
    return digest_value


def wait_download(
    api: httpx.Client,
    client: httpx.Client,
    kind: str,
    expected_hash: str,
    *,
    timeout: int,
) -> tuple[dict, list[dict], list[dict]]:
    intermediate_api: list[dict] = []
    intermediate_client: list[dict] = []
    refreshed = False

    def completed():
        nonlocal refreshed
        rows = qbit_jobs(api)
        assert len(rows) <= 1, "unexpected multiple qBittorrent tasks"
        if rows and rows[0]["state"] == "error":
            raise RuntimeError("production job failed; retained state")
        if rows and rows[0]["hash"].lower() != expected_hash:
            raise AssertionError("client grabbed an unexpected hash")
        if not rows:
            return None
        row = rows[0]
        if row["state"] == "error":
            raise RuntimeError("production job entered error state")
        if 0 < row["progress"] < 1:
            intermediate_api.append(
                {
                    key: row[key]
                    for key in (
                        "progress",
                        "size",
                        "downloaded",
                        "anibridge_size_estimated",
                    )
                    if key in row
                }
            )
            assert row["size"] > 0 and 0 < row["downloaded"] <= row["size"]
            if kind == "tv":
                if not refreshed:
                    command = pilot_filmo.request_json(
                        client,
                        "POST",
                        "/command",
                        {"name": "RefreshMonitoredDownloads"},
                    )
                    refreshed = True
                    command_id = command["id"]

                    def refreshed_command():
                        record = pilot_filmo.get_json(client, f"/command/{command_id}")
                        if record["status"] in {"completed", "failed", "aborted"}:
                            return record
                        return None

                    refresh_record = poll(
                        refreshed_command, 20, 1, "Sonarr refresh command timed out"
                    )
                    if refresh_record["status"] != "completed":
                        raise RuntimeError(
                            "Sonarr refresh command ended with status "
                            f"{refresh_record['status']}"
                        )
                queue = pilot_filmo.get_json(
                    client, "/queue", includeUnknownSeriesItems="true"
                )
                for queued in queue["records"]:
                    if (
                        str(queued.get("downloadId", "")).lower() == expected_hash
                        and queued["size"] > 0
                        and 0 < queued["sizeleft"] < queued["size"]
                    ):
                        intermediate_client.append(
                            {
                                "size": queued["size"],
                                "sizeleft": queued["sizeleft"],
                                "status": queued["status"],
                            }
                        )
            else:
                queue = pilot_filmo.get_json(client, "/queue", page=1, pageSize=100)
                for queued in queue["records"]:
                    if (
                        str(queued.get("downloadId", "")).lower() == expected_hash
                        and queued["size"] > 0
                        and 0 < queued["sizeleft"] < queued["size"]
                    ):
                        intermediate_client.append(
                            {
                                "size": queued["size"],
                                "sizeleft": queued["sizeleft"],
                                "status": queued["status"],
                            }
                        )
        return row if row["progress"] == 1 else None

    row = poll(completed, timeout, 0.5, f"{kind} download did not complete")
    assert intermediate_api, "no intermediate AniBridge byte progress observed"
    assert intermediate_client, f"no intermediate {kind} client queue progress observed"
    return row, intermediate_api, intermediate_client


def cleanup_torrent(api: httpx.Client, expected_hash: str, library_file: Path) -> dict:
    before_digest = media_digest(library_file)
    response = api.post(
        "/api/v2/torrents/delete",
        data={"hashes": expected_hash, "deleteFiles": "true"},
    )
    assert response.status_code == 200 and response.text.strip() == "Ok.", (
        response.status_code,
        response.text[:120],
    )

    def removed():
        rows = [row for row in qbit_jobs(api) if row["hash"].lower() == expected_hash]
        return not rows

    poll(removed, 45, 0.5, "qBittorrent cleanup did not remove the alias")
    assert library_file.is_file() and media_digest(library_file) == before_digest
    assert not any(path.is_file() for path in Path("/downloads").rglob("*")), (
        "downloads volume still contains scheduled files after cleanup"
    )
    record = job_record(hash_value=expected_hash)
    assert record is None, "cleanup retained a clienttask alias"
    return {
        "http_status": response.status_code,
        "aliases_remaining": 0,
        "library_unchanged": True,
    }
