from __future__ import annotations

import copy
import re
from pathlib import Path

import httpx
from session import AIO, poll
from upstream import pilot_filmo


def indexer_schema(http: httpx.Client) -> dict:
    schema = pilot_filmo.get_json(http, "/indexer/schema")
    return copy.deepcopy(
        next(row for row in schema if row["implementation"] == "Torznab")
    )


def build_indexer(
    http: httpx.Client,
    *,
    kind: str,
    name: str,
    base_url: str,
    api_path: str,
    api_key: str,
    categories: list[int] | None,
) -> dict:
    body = indexer_schema(http)
    values: dict[str, object] = {
        "baseUrl": base_url,
        "apiPath": api_path,
        "apiKey": api_key,
    }
    if categories is not None:
        values["categories"] = categories
    pilot_filmo.set_fields(body, values)
    body.update(name=name, priority=25, tags=[])
    if kind == "prowlarr":
        body.update(enable=True, appProfileId=1)
    else:
        body.update(
            enableRss=True,
            enableAutomaticSearch=True,
            enableInteractiveSearch=True,
        )
    return body


def indexer_test(
    http: httpx.Client,
    body: dict,
    *,
    allow_empty_error: bool = False,
) -> dict:
    response = http.post("/indexer/test", json=body)
    result = {"status": response.status_code}
    if response.status_code not in {200, 202}:
        messages = []
        try:
            payload = response.json()
            if isinstance(payload, list):
                messages = [
                    row.get("errorMessage")
                    for row in payload
                    if isinstance(row, dict) and row.get("errorMessage")
                ]
            elif isinstance(payload, dict) and payload.get("message"):
                messages = [payload["message"]]
        except ValueError:
            messages = []
        result["errors"] = [
            re.sub(r"(?i)(apikey=)[^&\s\"']+", r"\1[redacted]", str(message))
            for message in messages[:3]
        ]
        if not allow_empty_error:
            raise RuntimeError(f"indexer test failed: {status_and_errors(result)}")
    return result


def status_and_errors(result: dict) -> dict:
    return {key: result[key] for key in ("status", "errors") if key in result}


def register_indexer(http: httpx.Client, body: dict) -> dict:
    created = pilot_filmo.request_json(http, "POST", "/indexer", body)
    if not isinstance(created, dict) or not created.get("id"):
        raise RuntimeError("indexer registration did not return an id")
    return created


def update_indexer(
    http: httpx.Client,
    record: dict,
    *,
    base_url: str,
    api_path: str,
    api_key: str,
) -> dict:
    body = copy.deepcopy(record)
    pilot_filmo.set_fields(
        body, {"baseUrl": base_url, "apiPath": api_path, "apiKey": api_key}
    )
    test = indexer_test(http, body)
    updated = pilot_filmo.request_json(http, "PUT", f"/indexer/{record['id']}", body)
    assert isinstance(updated, dict) and updated.get("id") == record["id"]
    return {"test": test, "id": updated["id"]}


def configure_prowlarr(prowlarr: httpx.Client, secrets: dict) -> dict:
    body = build_indexer(
        prowlarr,
        kind="prowlarr",
        name="AniBridge AIO cold acceptance",
        base_url=AIO + "/torznab",
        api_path="/api",
        api_key=secrets["indexer_key"],
        categories=None,
    )
    test = indexer_test(prowlarr, body)
    created = register_indexer(prowlarr, body)
    return {"test": test, "id": created["id"]}


def configure_download_client(http: httpx.Client, kind: str, secrets: dict) -> dict:
    if pilot_filmo.get_json(http, "/downloadclient"):
        raise AssertionError("fresh client volume already has a download client")
    schema = copy.deepcopy(
        next(
            row
            for row in pilot_filmo.get_json(http, "/downloadclient/schema")
            if row["implementation"] == "QBittorrent"
        )
    )
    values = {
        "host": "anibridge",
        "port": 8000,
        "useSsl": False,
        "urlBase": "",
        "username": secrets["qbit_username"],
        "password": secrets["qbit_password"],
        "initialState": 0,
    }
    if kind == "tv":
        values["tvCategory"] = "acceptance"
    else:
        values["movieCategory"] = "acceptance"
    pilot_filmo.set_fields(schema, values)
    schema.update(
        name="AniBridge cold AIO qBittorrent",
        enable=True,
        priority=1,
        tags=[],
        removeCompletedDownloads=False,
        removeFailedDownloads=False,
    )
    test = http.post("/downloadclient/test", json=schema)
    if test.status_code not in {200, 202}:
        raise RuntimeError(f"qBittorrent client test failed: {test.status_code}")
    created = pilot_filmo.request_json(http, "POST", "/downloadclient", schema)
    settings = pilot_filmo.get_json(http, "/config/downloadclient")
    settings["enableCompletedDownloadHandling"] = False
    pilot_filmo.request_json(http, "PUT", "/config/downloadclient", settings)
    assert (
        pilot_filmo.get_json(http, "/config/downloadclient")[
            "enableCompletedDownloadHandling"
        ]
        is False
    )
    return {
        "id": created["id"],
        "name": created["name"],
        "test_status": test.status_code,
    }


def configure_root(http: httpx.Client) -> None:
    roots = pilot_filmo.get_json(http, "/rootfolder")
    if not any(root["path"] == "/library" for root in roots):
        pilot_filmo.request_json(http, "POST", "/rootfolder", {"path": "/library"})


def configure_unknown_profile(sonarr: httpx.Client) -> dict:
    profiles = pilot_filmo.get_json(sonarr, "/qualityprofile")
    profile = next((p for p in profiles if p["name"] == "Request API Unknown"), None)
    if profile is None:
        profile = pilot_filmo.get_json(sonarr, "/qualityprofile/schema")
        profile.update(name="Request API Unknown", upgradeAllowed=False, cutoff=0)
        for item in profile["items"]:
            item["allowed"] = item.get("quality", {}).get("id") == 0
        profile = pilot_filmo.request_json(sonarr, "POST", "/qualityprofile", profile)
    return profile


def add_tv_series(sonarr: httpx.Client) -> tuple[dict, dict]:
    configure_root(sonarr)
    profile = configure_unknown_profile(sonarr)
    found = pilot_filmo.get_json(sonarr, "/series/lookup", term="tvdb:81189")
    selected = [row for row in found if row["tvdbId"] == 81189]
    assert len(selected) == 1, len(selected)
    series_payload = selected[0]
    series_payload.update(
        qualityProfileId=profile["id"],
        rootFolderPath="/library",
        monitored=False,
        seasonFolder=True,
        addOptions={"searchForMissingEpisodes": False, "monitor": "none"},
    )
    series = pilot_filmo.request_json(sonarr, "POST", "/series", series_payload)
    assert series["tvdbId"] == 81189
    if not series.get("path", "").startswith("/library/"):
        series["path"] = "/library/" + Path(series["path"]).name
        series = pilot_filmo.request_json(
            sonarr, "PUT", f"/series/{series['id']}", series
        )

    def episode_ready():
        episodes = pilot_filmo.get_json(sonarr, "/episode", seriesId=series["id"])
        return next(
            (
                episode
                for episode in episodes
                if episode["seasonNumber"] == 1 and episode["episodeNumber"] == 1
            ),
            None,
        )

    episode = poll(episode_ready, 60, 1, "Sonarr episode lookup timed out")
    return series, episode


def add_movie(radarr: httpx.Client) -> dict:
    configure_root(radarr)
    profiles = pilot_filmo.get_json(radarr, "/qualityprofile")
    assert profiles, "Radarr has no quality profile"
    found = pilot_filmo.get_json(radarr, "/movie/lookup", term="tmdb:10331")
    movie = next(row for row in found if row["tmdbId"] == 10331 and row["year"] == 1968)
    if movie["runtime"] <= 0:
        raise AssertionError("Radarr lookup did not provide runtime")
    if any(row["tmdbId"] == 10331 for row in pilot_filmo.get_json(radarr, "/movie")):
        raise AssertionError("fresh Radarr volume already contains the target movie")
    movie.update(
        qualityProfileId=profiles[0]["id"],
        rootFolderPath="/library",
        monitored=True,
        addOptions={"searchForMovie": False},
    )
    return pilot_filmo.request_json(radarr, "POST", "/movie", movie)


def select_tv_release(sonarr: httpx.Client, episode_id: int) -> dict:
    def available():
        releases = pilot_filmo.get_json(sonarr, "/release", episodeId=episode_id)
        return next((row for row in releases if ".English.Sub" in row["title"]), None)

    release = poll(available, 60, 2, "Sonarr did not list the English.Sub release")
    assert release["approved"], release
    assert release["quality"]["quality"]["id"] == 0, release["quality"]
    return release


def select_movie_release(radarr: httpx.Client, movie_id: int) -> dict:
    def available():
        releases = pilot_filmo.get_json(radarr, "/release", movieId=movie_id)
        return next(
            (
                row
                for row in releases
                if "BluRay" in row["title"] or "Bluray" in row["title"]
            ),
            None,
        )

    release = poll(available, 60, 2, "Radarr did not list the BluRay release")
    assert release["downloadAllowed"] and not release["rejected"], release
    return release
