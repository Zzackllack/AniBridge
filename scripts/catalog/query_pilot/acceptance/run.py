"""One real Sonarr grab -> production AniBridge job -> generated-file import."""

import argparse
import hashlib
import json
import os
import sqlite3
import subprocess
import time
import xml.etree.ElementTree as ET
from collections.abc import Callable
from pathlib import Path

import httpx
from catalog_core import magnet


def digest(path: Path) -> str:
    with path.open("rb") as stream:
        return hashlib.file_digest(stream, "sha256").hexdigest()


def wait[T](check: Callable[[], T], seconds: int) -> T:
    deadline = time.monotonic() + seconds
    while time.monotonic() < deadline:
        result = check()
        if result:
            return result
        time.sleep(2)
    raise TimeoutError("finite acceptance wait expired")


def fields(body: dict, values: dict) -> dict:
    for field in body["fields"]:
        if field["name"] in values:
            field["value"] = values[field["name"]]
    return body


def env_value(path: Path, name: str) -> str | None:
    for line in path.read_text().splitlines():
        key, separator, value = line.partition("=")
        if separator and key.strip() == name:
            return value.strip()
    return None


def login(api: httpx.Client) -> dict:
    assert api.get("/api/v2/torrents/info").status_code == 403
    auth = json.loads(Path("/auth/qbit.json").read_text())
    assert set(auth) == {"username", "password"}
    response = api.post("/api/v2/auth/login", data=auth)
    assert response.status_code == 200 and "SID" in api.cookies
    return auth


def swapped_grab(api: httpx.Client) -> tuple[str, str]:
    """Cross-check both sides of the permutation before trusting Sonarr's grab."""
    selected = []
    for canonical, native in ((1, 2), (2, 1)):
        response = api.get(
            "/torznab/api",
            params={"t": "tvsearch", "tvdbid": 81189, "season": 1, "ep": canonical},
        )
        response.raise_for_status()
        items = ET.fromstring(response.content).findall("./channel/item")
        assert len(items) == 2
        for item in items:
            uri = item.findtext("link")
            infohash, payload, label = magnet.decode(uri)
            assert payload["native_episode"] == native and payload["native_season"] == 1
            assert payload["canonical"] == {
                "namespace": "tvdb",
                "external_id": "81189",
                "season": 1,
                "episode": canonical,
            }
            assert f".S01E{canonical:02d}." in label
            if canonical == 1 and payload["language"] == "en-sub":
                selected.append((infohash, uri))
    assert len(selected) == 1
    return selected[0]


def check_moved(api: httpx.Client, row: dict) -> None:
    assert row["progress"] == 1 and row["state"] == "pausedUP"
    assert row["anibridge_output_missing"] and not row["content_path"]
    files = api.get("/api/v2/torrents/files", params={"hash": row["hash"]})
    files.raise_for_status()
    assert files.json() == []


def main(*, numbering_move: bool) -> None:
    source_id = env_value(Path("/config/client.env"), "CATALOG_SOURCE_ID")
    assert source_id == "private-fixture", "fresh generated project required"
    assert Path("/generated/generated.mp4").is_file()
    assert not list(Path("/library").rglob("*.mkv")), "fresh library required"
    with httpx.Client(base_url="http://api:8000", trust_env=False, timeout=15) as api:

        def ready() -> bool:
            try:
                return api.get("/health", timeout=2).status_code == 200
            except httpx.HTTPError:
                return False

        wait(ready, 60)
        auth = login(api) if numbering_move else {"username": "", "password": ""}
        if numbering_move:
            expected_hash, _ = swapped_grab(api)

        def jobs() -> list[dict]:
            response = api.get("/api/v2/torrents/info")
            response.raise_for_status()
            return response.json()

        assert jobs() == [], "do not run against existing grabs"
        # Existing client helper registers/tests both indexers and an unmonitored
        # TVDB 81189 descriptor. It never grabs and does not mutate job state.
        subprocess.run(
            ["python", "/pilot/clients.py", "--episode-search"],
            check=True,
            timeout=180,
        )
        key = ET.parse("/sonarr-config/config.xml").findtext("ApiKey")
        with httpx.Client(
            base_url="http://sonarr:8989/api/v3",
            headers={"X-Api-Key": key},
            trust_env=False,
            timeout=30,
        ) as sonarr:

            def call(
                method: str, path: str, body: dict | None = None, **params: object
            ) -> dict | list | None:
                response = sonarr.request(method, path, json=body, params=params)
                response.raise_for_status()
                return response.json() if response.content else None

            # Make Prowlarr part of the actual Sonarr search/grab chain, without
            # adding another sync/app setup or exposing either client's key.
            prowlarr_key = ET.parse("/prowlarr-config/config.xml").findtext("ApiKey")
            with httpx.Client(trust_env=False, timeout=15) as http:
                response = http.get(
                    "http://prowlarr:9696/api/v1/indexer",
                    headers={"X-Api-Key": prowlarr_key},
                )
                response.raise_for_status()
                indexers = response.json()
                assert len(indexers) == 1
            indexer = call("GET", "/indexer")[0]
            fields(
                indexer,
                {
                    "baseUrl": f"http://prowlarr:9696/{indexers[0]['id']}",
                    "apiPath": "/api",
                    "apiKey": prowlarr_key,
                },
            )
            call("POST", "/indexer/test", indexer)
            call("PUT", "/indexer/" + str(indexer["id"]), indexer)

            assert call("GET", "/downloadclient") == []
            template = next(
                row
                for row in call("GET", "/downloadclient/schema")
                if row["implementation"] == "QBittorrent"
            )
            fields(
                template,
                {
                    "host": "api",
                    "port": 8000,
                    "useSsl": False,
                    "urlBase": "",
                    **auth,
                    "tvCategory": "acceptance",
                    "initialState": 0,
                },
            )
            template.update(
                name="Generated production-path acceptance",
                enable=True,
                priority=1,
                tags=[],
                removeCompletedDownloads=False,
            )
            call("POST", "/downloadclient/test", template)
            call("POST", "/downloadclient", template)
            settings = call("GET", "/config/downloadclient")
            settings["enableCompletedDownloadHandling"] = not numbering_move
            call("PUT", "/config/downloadclient", settings)
            call("POST", "/rootfolder", {"path": "/library"})
            series = next(
                row for row in call("GET", "/series") if row["tvdbId"] == 81189
            )
            series.update(
                rootFolderPath="/library", path="/library/" + Path(series["path"]).name
            )
            call("PUT", "/series/" + str(series["id"]), series)
            episode = next(
                row
                for row in call("GET", "/episode", seriesId=series["id"])
                if row["seasonNumber"] == 1 and row["episodeNumber"] == 1
            )
            releases = call("GET", "/release", episodeId=episode["id"])
            language = (
                ".English.Dub"
                if os.environ.get("CATALOG_SITES") == "s.to"
                else ".English.Sub"
            )
            release = next(row for row in releases if language in row["title"])
            assert release["approved"] and release["quality"]["quality"]["id"] == 0
            # This is the sole grab. Sonarr calls the real qBittorrent add route;
            # only production Runner/Executor can create completion/output.
            call(
                "POST",
                "/release",
                {"guid": release["guid"], "indexerId": release["indexerId"]},
            )

            intermediate = []
            sonarr_progress = []

            def completed() -> dict | None:
                rows = jobs()
                assert len(rows) <= 1
                if rows and rows[0]["state"] == "error":
                    raise RuntimeError(
                        "production job failed; retain state for diagnosis"
                    )
                if rows and 0 < rows[0]["progress"] < 1:
                    active = rows[0]
                    intermediate.append(
                        {key: active[key] for key in ("progress", "size", "downloaded")}
                    )
                    assert (
                        active["size"] > 0
                        and 0 < active["downloaded"] <= active["size"]
                    )
                    if not sonarr_progress:
                        command = call(
                            "POST", "/command", {"name": "RefreshMonitoredDownloads"}
                        )

                        def refreshed_active():
                            record = call("GET", "/command/" + str(command["id"]))
                            return (
                                record
                                if record["status"] in {"completed", "failed"}
                                else None
                            )

                        assert wait(refreshed_active, 15)["status"] == "completed"
                        queue = call("GET", "/queue", includeUnknownSeriesItems="true")
                        for queued in queue["records"]:
                            if (
                                str(queued.get("downloadId", "")).lower()
                                == active["hash"].lower()
                            ):
                                size, left = queued["size"], queued["sizeleft"]
                                if size > 0 and 0 < left < size:
                                    sonarr_progress.append(
                                        {
                                            "size": size,
                                            "sizeleft": left,
                                            "status": queued["status"],
                                        }
                                    )
                return rows[0] if rows and rows[0]["progress"] == 1 else None

            row = wait(completed, 180)
            assert intermediate, "no intermediate qBittorrent progress observed"
            assert sonarr_progress, (
                "real Sonarr never reported intermediate remaining bytes"
            )
            output = Path(row["content_path"])
            assert output.is_file() and output.is_relative_to(Path("/downloads"))
            receipt = json.loads(output.with_name(".verified-output.json").read_text())
            output_digest = digest(output)
            assert (
                receipt["sha256"] == output_digest
                and receipt["size"] == output.stat().st_size
            )
            if numbering_move:
                assert row["hash"] == expected_hash
            with sqlite3.connect(
                "file:/data/anibridge_jobs.db?mode=ro", uri=True
            ) as db:
                record = db.execute(
                    "SELECT j.status,d.attempts FROM job j JOIN durable_request d ON j.id=d.job_id "
                    "JOIN clienttask c ON j.id=c.job_id WHERE c.hash=?",
                    (row["hash"],),
                ).fetchone()
                assert record == ("completed", 1)
            events = [
                json.loads(line)
                for line in Path("/data/acceptance-http-events.jsonl")
                .read_text()
                .splitlines()
            ]
            assert {event["input"] for event in events} >= {
                "provider",
                "player",
                "media",
            }
            assert all(event["process"] == "job_child.py" for event in events)

            native = 2 if numbering_move else 1
            assert {
                event["path"] for event in events if event["input"] == "provider"
            } == {
                ("/serie" if os.environ.get("CATALOG_SITES") == "s.to" else "/anime")
                + f"/generated-client-fixture/staffel-1/episode-{native}"
            }
            scan = {"name": "RefreshMonitoredDownloads"}
            if numbering_move:
                scan = {
                    "name": "DownloadedEpisodesScan",
                    "path": str(output),
                    "downloadClientId": row["hash"].upper(),
                    "importMode": "Move",
                }
            command = call("POST", "/command", scan)

            def refreshed() -> dict | None:
                record = call("GET", "/command/" + str(command["id"]))
                return record if record["status"] in {"completed", "failed"} else None

            assert wait(refreshed, 60)["status"] == "completed"

            def imported() -> dict | None:
                files = call("GET", "/episodefile", seriesId=series["id"])
                return next(
                    (
                        file
                        for file in files
                        if file["id"]
                        in {
                            row["episodeFileId"]
                            for row in call("GET", "/episode", seriesId=series["id"])
                            if row["id"] == episode["id"] and row["hasFile"]
                        }
                    ),
                    None,
                )

            file = wait(imported, 180)
            destination = Path(file["path"])
            assert destination.is_file() and destination.is_relative_to(
                Path("/library")
            )
            assert digest(destination) == output_digest
            if numbering_move:
                assert not output.exists()
                check_moved(api, jobs()[0])
            else:
                assert output.is_file()
            probe = subprocess.run(
                [
                    "ffprobe",
                    "-v",
                    "error",
                    "-show_entries",
                    "stream=codec_type:format=duration",
                    "-of",
                    "json",
                    str(destination),
                ],
                capture_output=True,
                check=True,
                timeout=20,
            )
            inspected = json.loads(probe.stdout)
            assert float(inspected["format"]["duration"]) > 600
            assert {stream["codec_type"] for stream in inspected["streams"]} >= {
                "video",
                "audio",
            }
            result = {
                "acceptance": "passed",
                "provider": os.environ.get("CATALOG_SITES", "aniworld.to"),
                "job_status": "completed",
                "attempts": 1,
                "qbit_progress": 1,
                "numbering_move": numbering_move,
                "native_episode": native,
                "imported_episode": "TVDB 81189 S01E01",
                "library_file": str(destination),
                "media": "generated test pattern/sine",
                "network": "fixture DNS/TLS/HTTP inputs; no live extraction proof",
                "hash": row["hash"],
                "series_id": series["id"],
                "episode_id": episode["id"],
                "sha256": output_digest,
                "intermediate_qbit": intermediate,
                "intermediate_sonarr": sonarr_progress,
                "restart": "not_checked",
            }
            Path("/data/acceptance-result.json").write_text(
                json.dumps(result, indent=2) + "\n"
            )
            print(json.dumps(result))


def verify_restart() -> None:
    """Run after restarting only this disposable project's API container."""
    path = Path("/data/acceptance-result.json")
    result = json.loads(path.read_text())
    assert result["acceptance"] == "passed"
    assert Path(result["library_file"]).is_file()
    assert digest(Path(result["library_file"])) == result["sha256"]
    key = ET.parse("/sonarr-config/config.xml").findtext("ApiKey")
    with httpx.Client(base_url="http://api:8000", trust_env=False, timeout=10) as api:

        def ready() -> bool:
            try:
                return api.get("/health", timeout=2).status_code == 200
            except httpx.HTTPError:
                return False

        wait(ready, 30)
        if result["numbering_move"]:
            login(api)
            expected_hash, uri = swapped_grab(api)
            assert expected_hash == result["hash"]
            retry = api.post(
                "/api/v2/torrents/add", data={"urls": uri, "category": "acceptance"}
            )
            assert retry.status_code == 200 and retry.text == "Ok."
        for _ in range(3):
            response = api.get("/api/v2/torrents/info")
            response.raise_for_status()
            rows = response.json()
            assert len(rows) == 1 and rows[0]["hash"] == result["hash"]
            row = rows[0]
            assert row["progress"] == 1 and row["state"] == "pausedUP"
            if result["numbering_move"]:
                check_moved(api, row)
            else:
                assert Path(row["content_path"]).is_file()
            with sqlite3.connect(
                "file:/data/anibridge_jobs.db?mode=ro", uri=True
            ) as db:
                assert db.execute(
                    "SELECT j.status,d.attempts FROM job j JOIN durable_request d ON j.id=d.job_id"
                ).fetchall() == [("completed", 1)]
            time.sleep(2)
    with httpx.Client(
        base_url="http://sonarr:8989/api/v3",
        headers={"X-Api-Key": key},
        trust_env=False,
        timeout=10,
    ) as sonarr:
        response = sonarr.get("/episode/" + str(result["episode_id"]))
        response.raise_for_status()
        assert response.json()["hasFile"]
    result["restart"] = {
        "passed": True,
        "attempts": 1,
        "state": row["state"],
        "window_s": 6,
    }
    path.write_text(json.dumps(result, indent=2) + "\n")
    print(json.dumps(result))


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--verify-restart", action="store_true")
    parser.add_argument("--numbering-move", action="store_true")
    args = parser.parse_args()
    verify_restart() if args.verify_restart else main(
        numbering_move=args.numbering_move
    )
