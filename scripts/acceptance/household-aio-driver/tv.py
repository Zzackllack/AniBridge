from __future__ import annotations

import json
from pathlib import Path

from catalog_core import magnet
from clients import (
    add_tv_series,
    build_indexer,
    configure_download_client,
    configure_prowlarr,
    indexer_test,
    register_indexer,
    select_tv_release,
    update_indexer,
)
from imports import (
    assert_receipt,
    cleanup_torrent,
    media_digest,
    summarize_samples,
    wait_download,
)
from searches import (
    TV_PAIRS,
    assert_cold,
    assert_served,
    fetch_direct,
    fetch_prowlarr,
    poll_search,
    tv_check,
    write_marker,
)
from session import (
    AIO,
    config_hashes,
    credentials,
    job_record,
    poll,
    qbit_jobs,
    qbit_session,
    wait_aio,
    wait_client,
)
from upstream import pilot_filmo


def tv_main(result: dict) -> None:
    secrets = credentials()
    wait_aio()
    sonarr, sonarr_key = wait_client("sonarr", 8989, Path("/sonarr-config"), "/api/v3")
    prowlarr, prowlarr_key = wait_client(
        "prowlarr", 9696, Path("/prowlarr-config"), "/api/v1"
    )
    with sonarr, prowlarr, qbit_session() as api:
        assert qbit_jobs(api) == [], "fresh project required"
        # The control title is prepared by the shell before the driver starts.
        control = poll_search(
            lambda: fetch_direct(
                {"t": "tvsearch", "tvdbid": "123", "season": "1", "ep": "1"}
            ),
            2,
            tv_check(123, 1, 1),
            timeout=45,
        )
        result["control_prepare"] = {
            "title": "Control Show",
            "tvdb": 123,
            "pairs": sorted([list(pair) for pair in TV_PAIRS]),
            "seconds": control["seconds"],
        }
        cold_before = assert_cold(
            "aniworld.to", "/anime/stream/generated-client-fixture", "allow-tv-main"
        )
        result["cold_before_request"] = cold_before

        prowlarr_indexer = configure_prowlarr(prowlarr, secrets)
        direct_body = build_indexer(
            sonarr,
            kind="sonarr",
            name="AniBridge AIO direct registration",
            base_url=AIO,
            api_path="/torznab/api",
            api_key=secrets["indexer_key"],
            categories=[5070, 5000],
        )
        direct_test = indexer_test(sonarr, direct_body)
        direct_record = register_indexer(sonarr, direct_body)
        via_prowlarr = update_indexer(
            sonarr,
            direct_record,
            base_url=f"http://prowlarr:9696/{prowlarr_indexer['id']}",
            api_path="/api",
            api_key=prowlarr_key,
        )
        qbit_client = configure_download_client(sonarr, "tv", secrets)
        series, episode = add_tv_series(sonarr)
        result["registration"] = {
            "prowlarr_direct": prowlarr_indexer,
            "sonarr_direct": {"test": direct_test, "id": direct_record["id"]},
            "sonarr_via_prowlarr": via_prowlarr,
            "qbit_download_client": qbit_client,
            "series_id": series["id"],
            "episode_id": episode["id"],
        }

        # Recheck that client registration and metadata lookup did not touch target.
        result["cold_before_search"] = assert_cold(
            "aniworld.to", "/anime/stream/generated-client-fixture", "allow-tv-main"
        )
        write_marker("allow-tv-main")
        direct_ep1 = poll_search(
            lambda: fetch_direct(
                {"t": "tvsearch", "tvdbid": "81189", "season": "1", "ep": "1"}
            ),
            2,
            tv_check(81189, 1, 2),
            timeout=75,
        )
        direct_ep2 = poll_search(
            lambda: fetch_direct(
                {"t": "tvsearch", "tvdbid": "81189", "season": "1", "ep": "2"}
            ),
            2,
            tv_check(81189, 2, 1),
            timeout=45,
        )
        result["cold_direct_search"] = {
            "same_request_success": direct_ep1["same_request_success"],
            "seconds": direct_ep1["seconds"],
            "attempts": direct_ep1["attempts"],
            "canonical_episode": 1,
            "native_episode": 2,
            "languages": sorted([list(pair) for pair in TV_PAIRS]),
        }
        result["numbering_direct_search"] = {
            "canonical_episode": 2,
            "native_episode": 1,
            "attempts": direct_ep2["attempts"],
            "warmed": True,
        }
        result["served_events_after_marker"] = assert_served(
            "aniworld.to", "/anime/stream/generated-client-fixture", "allow-tv-main", 4
        )

        # A separate target is cold and queried by the driver through Prowlarr's
        # forwarder. Client release search below remains on the warmed target.
        cold_prowlarr_before = assert_cold(
            "aniworld.to",
            "/anime/stream/prowlarr-cold-show",
            "allow-tv-prowlarr",
        )
        write_marker("allow-tv-prowlarr")
        prowlarr_cold = poll_search(
            lambda: fetch_prowlarr(
                {
                    "t": "tvsearch",
                    "tvdbid": "456",
                    "season": "1",
                    "ep": "1",
                    "limit": "20",
                },
                prowlarr_indexer["id"],
                prowlarr_key,
            ),
            2,
            tv_check(456, 1, 1),
            timeout=75,
        )
        result["cold_prowlarr_search"] = {
            "cold_before_request": cold_prowlarr_before,
            "same_request_success": prowlarr_cold["same_request_success"],
            "seconds": prowlarr_cold["seconds"],
            "attempts": prowlarr_cold["attempts"],
            "tvdb": 456,
            "releases": 2,
        }

        # Sonarr grabs canonical S01E01; the fixture resolves it to native E02.
        expected = next(
            item
            for item in direct_ep1["items"]
            if magnet.decode(item["magnet"])[1]["language"] == "en-sub"
        )
        expected_hash = magnet.decode(expected["magnet"])[0].lower()
        release = select_tv_release(sonarr, episode["id"])
        assert release["approved"] and release["quality"]["quality"]["id"] == 0
        pilot_filmo.request_json(
            sonarr,
            "POST",
            "/release",
            {"guid": release["guid"], "indexerId": release["indexerId"]},
        )
        row, intermediate_api, intermediate_sonarr = wait_download(
            api, sonarr, "tv", expected_hash, timeout=180
        )
        output = Path(row["content_path"])
        assert output.is_file() and output.is_relative_to(Path("/downloads"))
        output_digest = assert_receipt(output)
        assert row["hash"].lower() == expected_hash
        record = job_record(hash_value=expected_hash)
        assert record and record["status"] == "completed" and record["attempts"] == 1
        result["tv"] = {
            "hash": expected_hash,
            "job_id": record["id"],
            "native_episode": 2,
            "canonical_episode": 1,
            "source": str(output),
            "sha256": output_digest,
            "intermediate_api": summarize_samples(intermediate_api),
            "intermediate_api_samples": len(intermediate_api),
            "intermediate_sonarr": summarize_samples(intermediate_sonarr),
            "intermediate_sonarr_samples": len(intermediate_sonarr),
            "attempts": record["attempts"],
            "status": record["status"],
        }

        command = pilot_filmo.request_json(
            sonarr,
            "POST",
            "/command",
            {
                "name": "DownloadedEpisodesScan",
                "path": str(output),
                "downloadClientId": expected_hash.upper(),
                "importMode": "Move",
            },
        )

        def command_done():
            record = pilot_filmo.get_json(sonarr, f"/command/{command['id']}")
            if record["status"] in {"completed", "failed", "aborted"}:
                return record
            return None

        command_record = poll(command_done, 90, 1, "Sonarr import command timed out")
        if command_record["status"] != "completed":
            raise RuntimeError(
                f"Sonarr import command ended with status {command_record['status']}"
            )

        def imported():
            files = pilot_filmo.get_json(sonarr, "/episodefile", seriesId=series["id"])
            episodes = pilot_filmo.get_json(sonarr, "/episode", seriesId=series["id"])
            target = next(
                (
                    row
                    for row in episodes
                    if row["id"] == episode["id"] and row["hasFile"]
                ),
                None,
            )
            if not target:
                return None
            file = next(
                (row for row in files if row["id"] == target["episodeFileId"]), None
            )
            return (target, file) if file else None

        _target_episode, imported_file = poll(
            imported, 120, 1, "Sonarr import did not finish"
        )
        destination = Path(imported_file["path"])
        assert destination.is_file() and destination.is_relative_to(Path("/library"))
        assert media_digest(destination) == output_digest
        assert not output.exists(), "Sonarr Move import should remove the source"
        moved = qbit_jobs(api)[0]
        assert moved["progress"] == 1 and moved["state"] == "pausedUP"
        assert moved["anibridge_output_missing"] and not moved["content_path"]
        files = api.get("/api/v2/torrents/files", params={"hash": expected_hash})
        files.raise_for_status()
        assert files.json() == []
        probe = pilot_filmo.probe_media(destination)
        assert float(probe["format"]["duration"]) > 600
        assert {stream["codec_type"] for stream in probe["streams"]} >= {
            "video",
            "audio",
        }
        events = [
            json.loads(line)
            for line in Path("/data/acceptance-http-events.jsonl")
            .read_text()
            .splitlines()
        ]
        assert {event["input"] for event in events} >= {"provider", "player", "media"}
        assert all(event["process"] == "job_child.py" for event in events)
        assert {event["path"] for event in events if event["input"] == "provider"} == {
            "/anime/generated-client-fixture/staffel-1/episode-2"
        }
        result["tv"]["import"] = {
            "library_file": str(destination),
            "library_sha256": output_digest,
            "source_removed": True,
            "import_mode": "Move",
            "ffprobe_duration_s": float(probe["format"]["duration"]),
        }
        cleanup = cleanup_torrent(api, expected_hash, destination)
        result["tv"]["cleanup"] = cleanup
        after_cleanup = job_record(job_id=record["id"])
        assert after_cleanup and after_cleanup["attempts"] == 1
        result["tv"]["after_cleanup"] = after_cleanup
        result["cleanup"] = cleanup
        result["config_hashes"] = config_hashes()
