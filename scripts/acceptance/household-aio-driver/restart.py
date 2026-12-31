from __future__ import annotations

import json
import time
from pathlib import Path

from imports import media_digest
from results import record_final_state
from searches import fetch_direct, fetch_prowlarr, movie_check, poll_search, tv_check
from session import (
    RESULT,
    config_hashes,
    job_counts,
    job_record,
    poll,
    qbit_jobs,
    qbit_session,
    wait_aio,
    wait_client,
)
from upstream import filmo_fixture, pilot_filmo


def verify_restart(scenario: str) -> None:
    result = json.loads(RESULT.read_text())
    assert result["acceptance"] == "passed"
    result["restart"] = {"checked_at": time.time()}
    wait_aio(60)
    if scenario == "first-use":
        warm = poll_search(
            lambda: fetch_direct(
                {"t": "tvsearch", "tvdbid": "81189", "season": "1", "ep": "1"}
            ),
            2,
            tv_check(81189, 1, 2),
            timeout=15,
        )
        assert warm["same_request_success"]
        prowlarr, prowlarr_key = wait_client(
            "prowlarr", 9696, Path("/prowlarr-config"), "/api/v1"
        )
        try:
            indexer_id = result["registration_after_first_release"]["prowlarr"]["id"]
            forwarded = poll_search(
                lambda: fetch_prowlarr(
                    {
                        "t": "tvsearch",
                        "tvdbid": "81189",
                        "season": "1",
                        "ep": "1",
                        "limit": "20",
                    },
                    indexer_id,
                    prowlarr_key,
                ),
                2,
                tv_check(81189, 1, 2),
                timeout=15,
            )
        finally:
            prowlarr.close()
        assert config_hashes() == result["config_hashes"]
        result["restart"].update(
            {
                "passed": True,
                "warm_direct_releases": 2,
                "warm_direct_seconds": warm["seconds"],
                "warm_prowlarr_releases": len(forwarded["items"]),
                "config_preserved": True,
            }
        )
        record_final_state(result)
        print(json.dumps(result, sort_keys=True))
        return

    if scenario == "tv":
        entry = result["tv"]
        library_file = Path(entry["import"]["library_file"])
        assert library_file.is_file()
        assert media_digest(library_file) == entry["import"]["library_sha256"]
        sonarr, _ = wait_client("sonarr", 8989, Path("/sonarr-config"), "/api/v3")
        with sonarr, qbit_session() as api:
            deadline = time.monotonic() + 6
            while time.monotonic() < deadline:
                assert qbit_jobs(api) == [], "cleanup was not durable across restart"
                time.sleep(1)
            record = job_record(job_id=entry["job_id"])
            assert record is not None and record["attempts"] == 1
            assert record["status"] in {"completed", "cancelled"}
            assert job_counts()["job"] == 1, (
                "unexpected duplicate durable job after restart"
            )
            assert job_counts()["durable_request"] == 1
            assert job_counts()["clienttask"] == 0
            assert job_counts()["grab_alias"] == 0
            series = poll(
                lambda: pilot_filmo.get_json(
                    sonarr, f"/series/{result['registration']['series_id']}"
                ),
                15,
                1,
                "Sonarr series unavailable after restart",
            )
            episodes = pilot_filmo.get_json(sonarr, "/episode", seriesId=series["id"])
            episode = next(
                row
                for row in episodes
                if row["id"] == result["registration"]["episode_id"]
            )
            assert episode["hasFile"]
            tooltip = Path(
                next(
                    row["path"]
                    for row in pilot_filmo.get_json(
                        sonarr, "/episodefile", seriesId=series["id"]
                    )
                    if row["id"] == episode["episodeFileId"]
                )
            )
            assert tooltip == library_file and tooltip.is_file()
            warm = poll_search(
                lambda: fetch_direct(
                    {"t": "tvsearch", "tvdbid": "81189", "season": "1", "ep": "1"}
                ),
                2,
                tv_check(81189, 1, 2),
                timeout=15,
            )
            assert warm["same_request_success"]
            assert warm["seconds"] < 15
            assert config_hashes() == result["config_hashes"]
            result["restart"].update(
                {
                    "passed": True,
                    "qbit_cleanup_durable": True,
                    "job_id": record["id"],
                    "attempts": record["attempts"],
                    "status": record["status"],
                    "library_file": str(library_file),
                    "library_sha256": entry["import"]["library_sha256"],
                    "warm_direct_seconds": warm["seconds"],
                    "warm_direct_releases": 2,
                    "config_preserved": True,
                    "window_s": 6,
                }
            )
    else:
        entry = result["movie"]
        library_file = Path(entry["import"]["library_file"])
        assert library_file.is_file()
        assert media_digest(library_file) == entry["import"]["library_sha256"]
        radarr, _ = wait_client("radarr", 7878, Path("/radarr-config"), "/api/v3")
        with radarr, qbit_session() as api:
            deadline = time.monotonic() + 6
            while time.monotonic() < deadline:
                assert qbit_jobs(api) == [], "cleanup was not durable across restart"
                time.sleep(1)
            record = job_record(job_id=entry["job_id"])
            assert record is not None and record["attempts"] == 1
            assert record["status"] in {"completed", "cancelled"}
            assert job_counts()["job"] == 1, (
                "unexpected duplicate durable job after restart"
            )
            assert job_counts()["durable_request"] == 1
            assert job_counts()["clienttask"] == 0
            assert job_counts()["grab_alias"] == 0
            movie = poll(
                lambda: pilot_filmo.get_json(
                    radarr, f"/movie/{result['registration']['movie_id']}"
                ),
                15,
                1,
                "Radarr movie unavailable after restart",
            )
            assert movie["hasFile"]
            files = pilot_filmo.get_json(radarr, "/moviefile", movieId=movie["id"])
            file = next(row for row in files if row.get("movieId") == movie["id"])
            assert Path(file["path"]) == library_file and library_file.is_file()
            warm = poll_search(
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
                timeout=15,
            )
            assert warm["same_request_success"]
            assert warm["seconds"] < 15
            assert config_hashes() == result["config_hashes"]
            result["restart"].update(
                {
                    "passed": True,
                    "qbit_cleanup_durable": True,
                    "job_id": record["id"],
                    "attempts": record["attempts"],
                    "status": record["status"],
                    "library_file": str(library_file),
                    "library_sha256": entry["import"]["library_sha256"],
                    "warm_direct_seconds": warm["seconds"],
                    "warm_direct_releases": 2,
                    "config_preserved": True,
                    "window_s": 6,
                }
            )
    record_final_state(result)
    print(json.dumps(result, sort_keys=True))
