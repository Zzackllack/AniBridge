from __future__ import annotations

from pathlib import Path

from clients import build_indexer, indexer_test, register_indexer
from searches import (
    assert_cold,
    assert_served,
    fetch_direct,
    fetch_prowlarr,
    poll_search,
    tv_check,
    write_marker,
)
from session import AIO, config_hashes, credentials, wait_aio, wait_client


def first_use_main(result: dict) -> None:
    secrets = credentials()
    wait_aio()
    sonarr, _sonarr_key = wait_client("sonarr", 8989, Path("/sonarr-config"), "/api/v3")
    prowlarr, prowlarr_key = wait_client(
        "prowlarr", 9696, Path("/prowlarr-config"), "/api/v1"
    )
    with sonarr, prowlarr:
        cold_before = assert_cold(
            "aniworld.to", "/anime/stream/generated-client-fixture", "allow-tv-main"
        )
        result["cold_before_request"] = cold_before
        # Record the real client registration behavior before any release exists.
        empty_prowlarr_body = build_indexer(
            prowlarr,
            kind="prowlarr",
            name="AniBridge empty first-use probe",
            base_url=AIO + "/torznab",
            api_path="/api",
            api_key=secrets["indexer_key"],
            categories=None,
        )
        empty_sonarr_body = build_indexer(
            sonarr,
            kind="sonarr",
            name="AniBridge empty first-use probe",
            base_url=AIO,
            api_path="/torznab/api",
            api_key=secrets["indexer_key"],
            categories=[5070, 5000],
        )
        empty_probes = {
            "prowlarr": indexer_test(
                prowlarr, empty_prowlarr_body, allow_empty_error=True
            ),
            "sonarr": indexer_test(sonarr, empty_sonarr_body, allow_empty_error=True),
        }
        for client_name, probe in empty_probes.items():
            if probe["status"] != 400 or not probe.get("errors"):
                raise AssertionError(
                    f"{client_name} did not reject an empty feed with HTTP 400: {probe}"
                )
        result["empty_registration_probe"] = empty_probes
        assert_cold(
            "aniworld.to", "/anime/stream/generated-client-fixture", "allow-tv-main"
        )
        write_marker("allow-tv-main")
        first_search = poll_search(
            lambda: fetch_direct(
                {"t": "tvsearch", "tvdbid": "81189", "season": "1", "ep": "1"}
            ),
            2,
            tv_check(81189, 1, 2),
            timeout=75,
        )
        result["first_use_cold_search"] = {
            "same_request_success": first_search["same_request_success"],
            "seconds": first_search["seconds"],
            "attempts": first_search["attempts"],
            "tvdb": 81189,
            "canonical_episode": 1,
            "native_episode": 2,
            "releases": 2,
        }
        result["served_events_after_marker"] = assert_served(
            "aniworld.to", "/anime/stream/generated-client-fixture", "allow-tv-main", 2
        )
        # Now that a genuine first release exists, both clients register.
        prowlarr_body = build_indexer(
            prowlarr,
            kind="prowlarr",
            name="AniBridge AIO cold acceptance",
            base_url=AIO + "/torznab",
            api_path="/api",
            api_key=secrets["indexer_key"],
            categories=None,
        )
        prowlarr_test = indexer_test(prowlarr, prowlarr_body)
        prowlarr_record = register_indexer(prowlarr, prowlarr_body)
        sonarr_body = build_indexer(
            sonarr,
            kind="sonarr",
            name="AniBridge AIO cold acceptance",
            base_url=AIO,
            api_path="/torznab/api",
            api_key=secrets["indexer_key"],
            categories=[5070, 5000],
        )
        sonarr_test = indexer_test(sonarr, sonarr_body)
        sonarr_record = register_indexer(sonarr, sonarr_body)
        forwarded = poll_search(
            lambda: fetch_prowlarr(
                {
                    "t": "tvsearch",
                    "tvdbid": "81189",
                    "season": "1",
                    "ep": "1",
                    "limit": "20",
                },
                prowlarr_record["id"],
                prowlarr_key,
            ),
            2,
            tv_check(81189, 1, 2),
            timeout=45,
        )
        result["registration_after_first_release"] = {
            "prowlarr": {"test": prowlarr_test, "id": prowlarr_record["id"]},
            "sonarr": {"test": sonarr_test, "id": sonarr_record["id"]},
            "prowlarr_forwarded_releases": len(forwarded["items"]),
        }
        result["config_hashes"] = config_hashes()


# ---- restart verification ----
