from __future__ import annotations

import json
from pathlib import Path

from catalog_core import magnet
from clients import (
    add_movie,
    build_indexer,
    configure_download_client,
    configure_prowlarr,
    indexer_test,
    register_indexer,
    select_movie_release,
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
    assert_cold,
    assert_served,
    fetch_direct,
    fetch_prowlarr,
    movie_check,
    poll_search,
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
from upstream import filmo_fixture, pilot_filmo


def movie_main(result: dict) -> None:
    secrets = credentials()
    wait_aio()
    radarr, radarr_key = wait_client("radarr", 7878, Path("/radarr-config"), "/api/v3")
    prowlarr, prowlarr_key = wait_client(
        "prowlarr", 9696, Path("/prowlarr-config"), "/api/v1"
    )
    with radarr, prowlarr, qbit_session() as api:
        assert qbit_jobs(api) == [], "fresh project required"
        control = poll_search(
            lambda: fetch_direct({"t": "movie", "tmdbid": "999002", "limit": "20"}),
            1,
            movie_check({"41"}, "999002", "tt9990002"),
            timeout=45,
        )
        result["control_prepare"] = {
            "title": "Control Movie",
            "tmdb": 999002,
            "seconds": control["seconds"],
            "releases": 1,
        }
        cold_before = assert_cold(
            "filmo.to", "/movies/generated-client-fixture", "allow-movie-main"
        )
        result["cold_before_request"] = cold_before

        prowlarr_indexer = configure_prowlarr(prowlarr, secrets)
        direct_body = build_indexer(
            radarr,
            kind="radarr",
            name="AniBridge AIO direct registration",
            base_url=AIO,
            api_path="/torznab/api",
            api_key=secrets["indexer_key"],
            categories=[2000],
        )
        direct_test = indexer_test(radarr, direct_body)
        direct_record = register_indexer(radarr, direct_body)
        via_prowlarr = update_indexer(
            radarr,
            direct_record,
            base_url=f"http://prowlarr:9696/{prowlarr_indexer['id']}",
            api_path="/api",
            api_key=prowlarr_key,
        )
        qbit_client = configure_download_client(radarr, "movie", secrets)
        movie = add_movie(radarr)
        result["registration"] = {
            "prowlarr_direct": prowlarr_indexer,
            "radarr_direct": {"test": direct_test, "id": direct_record["id"]},
            "radarr_via_prowlarr": via_prowlarr,
            "qbit_download_client": qbit_client,
            "movie_id": movie["id"],
        }
        result["cold_before_search"] = assert_cold(
            "filmo.to", "/movies/generated-client-fixture", "allow-movie-main"
        )
        write_marker("allow-movie-main")
        direct_movie = poll_search(
            lambda: fetch_direct(
                {
                    "t": "movie",
                    "tmdbid": "10331",
                    "imdbid": filmo_fixture.IMDB_ID,
                    "limit": "20",
                }
            ),
            2,
            movie_check({"42", "84"}, "10331", "tt0063350"),
            timeout=75,
        )
        result["cold_direct_search"] = {
            "same_request_success": direct_movie["same_request_success"],
            "seconds": direct_movie["seconds"],
            "attempts": direct_movie["attempts"],
            "releases": 2,
            "variants": ["42", "84"],
        }
        cold_movie_before = assert_cold(
            "filmo.to", "/movies/prowlarr-cold-movie", "allow-movie-prowlarr"
        )
        write_marker("allow-movie-prowlarr")
        prowlarr_cold = poll_search(
            lambda: fetch_prowlarr(
                {"t": "movie", "tmdbid": "999003", "limit": "20"},
                prowlarr_indexer["id"],
                prowlarr_key,
            ),
            1,
            movie_check({"43"}, "999003", "tt9990003"),
            timeout=75,
        )
        result["cold_prowlarr_search"] = {
            "cold_before_request": cold_movie_before,
            "same_request_success": prowlarr_cold["same_request_success"],
            "seconds": prowlarr_cold["seconds"],
            "attempts": prowlarr_cold["attempts"],
            "tmdb": 999003,
            "releases": 1,
        }
        result["served_events_after_marker"] = assert_served(
            "filmo.to", "/movies/generated-client-fixture", "allow-movie-main", 2
        )

        direct_items = direct_movie["items"]
        selected = next(
            item
            for item in direct_items
            if "BluRay" in item["title"] or "Bluray" in item["title"]
        )
        expected_hash = magnet.decode(selected["magnet"])[0].lower()
        assert (
            magnet.decode(selected["magnet"])[1]["release_metadata"]["native_id"]
            == "84"
        )
        release = select_movie_release(radarr, movie["id"])
        pilot_filmo.request_json(
            radarr,
            "POST",
            "/release",
            {"guid": release["guid"], "indexerId": release["indexerId"]},
        )
        row, intermediate_api, intermediate_radarr = wait_download(
            api, radarr, "movie", expected_hash, timeout=480
        )
        source = Path(row["content_path"])
        assert source.is_file() and source.is_relative_to(Path("/downloads"))
        output_digest = assert_receipt(source)
        assert row["hash"].lower() == expected_hash
        record = job_record(hash_value=expected_hash)
        assert record and record["status"] == "completed" and record["attempts"] == 1
        generated = pilot_filmo.probe_media(Path("/generated/generated.mp4"))
        generated_tracks = pilot_filmo.assert_embedded_tracks(generated, remuxed=False)
        assert generated_tracks["duration_s"] == 6001
        result["movie"] = {
            "hash": expected_hash,
            "job_id": record["id"],
            "source": str(source),
            "sha256": output_digest,
            "intermediate_api": summarize_samples(intermediate_api),
            "intermediate_api_samples": len(intermediate_api),
            "intermediate_radarr": summarize_samples(intermediate_radarr),
            "intermediate_radarr_samples": len(intermediate_radarr),
            "attempts": record["attempts"],
            "status": record["status"],
            "selected_variant": "84",
        }

        command = pilot_filmo.request_json(
            radarr,
            "POST",
            "/command",
            {
                "name": "DownloadedMoviesScan",
                "path": str(source.parent),
                "downloadClientId": expected_hash.upper(),
                "importMode": "Move",
            },
        )

        def command_done():
            record = pilot_filmo.get_json(radarr, f"/command/{command['id']}")
            if record["status"] in {"completed", "failed", "aborted"}:
                return record
            return None

        command_record = poll(command_done, 120, 1, "Radarr import command timed out")
        if command_record["status"] != "completed":
            raise RuntimeError(
                f"Radarr import command ended with status {command_record['status']}"
            )

        def imported():
            current = pilot_filmo.get_json(radarr, f"/movie/{movie['id']}")
            if not current.get("hasFile"):
                return None
            files = pilot_filmo.get_json(radarr, "/moviefile", movieId=movie["id"])
            file = next(
                (row for row in files if row.get("movieId") == movie["id"]), None
            )
            return (current, file) if file else None

        _current, imported_file = poll(imported, 120, 1, "Radarr import did not finish")
        destination = Path(imported_file["path"])
        assert destination.is_file() and destination.is_relative_to(Path("/library"))
        assert media_digest(destination) == output_digest
        assert not source.exists(), "Radarr Move import should remove the source"
        moved = qbit_jobs(api)[0]
        assert moved["progress"] == 1 and moved["state"] == "pausedUP"
        assert moved["anibridge_output_missing"] and not moved["content_path"]
        files = api.get("/api/v2/torrents/files", params={"hash": expected_hash})
        files.raise_for_status()
        assert files.json() == []
        imported_tracks = pilot_filmo.assert_embedded_tracks(
            pilot_filmo.probe_media(destination),
            remuxed=True,
            expected_audio=("eng", "deu"),
        )
        events = [
            json.loads(line)
            for line in Path("/data/filmo-acceptance-http-events.jsonl")
            .read_text()
            .splitlines()
        ]
        stages = {event["input"] for event in events}
        assert {
            "detail",
            "mint",
            "wrapper_alternate",
            "byse_embed_alternate",
            "byse_api",
            "caption",
            "media",
        } <= stages
        assert not {"wrapper_primary", "byse_embed_primary"}.intersection(stages)
        assert all(event["process"] == "job_child.py" for event in events)
        result["movie"]["import"] = {
            "library_file": str(destination),
            "library_sha256": output_digest,
            "source_removed": True,
            "import_mode": "Move",
            "embedded_tracks": imported_tracks,
            "fixture_stages": sorted(stages),
        }
        cleanup = cleanup_torrent(api, expected_hash, destination)
        result["movie"]["cleanup"] = cleanup
        after_cleanup = job_record(job_id=record["id"])
        assert after_cleanup and after_cleanup["attempts"] == 1
        result["movie"]["after_cleanup"] = after_cleanup
        result["cleanup"] = cleanup
        result["config_hashes"] = config_hashes()
