from __future__ import annotations

import json
import re
import time
import xml.etree.ElementTree as ET

import httpx
from catalog_core import identity, magnet
from session import AIO, CONTROL, DATA, STATE, credentials, sqlite_ro
from upstream import pilot_filmo


def target_state(provider: str, path: str) -> dict:
    database = STATE / f"{provider}.sqlite"
    title_id = identity.title_id(provider, path)
    with sqlite_ro(database) as db:

        def count(sql: str, args: tuple) -> int:
            return db.execute(sql, args).fetchone()[0]

        return {
            "title": count("SELECT count(*) FROM title WHERE title_id=?", (title_id,)),
            "entities": count(
                "SELECT count(*) FROM entity WHERE title_id=?", (title_id,)
            ),
            "canonical_titles": count(
                "SELECT count(*) FROM canonical_title WHERE title_id=?", (title_id,)
            ),
            "releases": count(
                "SELECT count(*) FROM release r JOIN entity e ON e.entity_id=r.entity_id "
                "WHERE e.title_id=?",
                (title_id,),
            ),
        }


def fixture_events() -> list[dict]:
    path = DATA / "household-aio-fixture-events.jsonl"
    if not path.is_file():
        return []
    return [json.loads(line) for line in path.read_text().splitlines() if line.strip()]


def _normalize_provider_path(provider: str, path: str) -> str:
    if provider == "aniworld.to" and path.startswith("/anime/"):
        if not path.startswith("/anime/stream/"):
            return "/anime/stream/" + path.removeprefix("/anime/")
    return path


def _provider_path_matches(provider: str, event_path: str, target_path: str) -> bool:
    event_path = _normalize_provider_path(provider, event_path).rstrip("/")
    target_path = _normalize_provider_path(provider, target_path).rstrip("/")
    return event_path == target_path or event_path.startswith(target_path + "/")


def _canonical_matches(event: dict, ids: set[str]) -> bool:
    query = event.get("query") or {}
    text = " ".join(
        [str(event.get("path", "")), *(str(value) for value in query.values())]
    )
    tokens = {token.casefold() for token in re.findall(r"[A-Za-z0-9]+", text)}
    return bool({identifier.casefold() for identifier in ids} & tokens)


def target_events(provider: str, path: str, gate: str) -> list[dict]:
    # Check the actual paths independently of the fixture's gate tagging.
    ids = {
        "allow-tv-main": {"81189", "tt0903747"},
        "allow-tv-prowlarr": {"456", "tt9900456"},
        "allow-movie-main": {"10331", "tt0063350"},
        "allow-movie-prowlarr": {"999003", "tt9990003"},
    }[gate]
    events = []
    for event in fixture_events():
        if not event["served"]:
            continue
        if event.get("kind") == "canonical":
            matched = _canonical_matches(event, ids)
        else:
            matched = event.get("provider") == provider and _provider_path_matches(
                provider, str(event.get("path", "")), path
            )
        if matched:
            assert event.get("gate") == gate, "target served without its gate"
        if event.get("gate") == gate:
            events.append(event)
    return events


def assert_cold(provider: str, path: str, gate: str) -> dict:
    state = target_state(provider, path)
    served = target_events(provider, path, gate)
    assert state["canonical_titles"] == 0, (
        "target canonical mapping was not cold",
        state,
    )
    assert state["releases"] == 0, ("target release was not cold", state)
    assert state["entities"] == 0, ("target detail was not cold", state)
    assert not served, ("target fixture was served before request", served[:3])
    return {"state": state, "served_target_events": 0}


def assert_served(provider: str, path: str, gate: str, minimum: int = 1) -> int:
    state = target_state(provider, path)
    served = target_events(provider, path, gate)
    assert len(served) >= minimum, ("target fixture was not served", len(served))
    assert state["canonical_titles"] >= 1, ("target canonical mapping missing", state)
    assert state["releases"] >= 1, ("target releases missing", state)
    return len(served)


def write_marker(gate: str) -> None:
    (CONTROL / gate).write_text(f"{time.time():.3f}\n")


def fetch_direct(params: dict[str, str]) -> list[dict]:
    secrets = credentials()
    params = dict(params, apikey=secrets["indexer_key"])
    return pilot_filmo.torznab_items(AIO + "/torznab/api", params)


def fetch_prowlarr(
    params: dict[str, str], indexer_id: int, prowlarr_key: str
) -> list[dict]:
    params = dict(params, apikey=prowlarr_key)
    return pilot_filmo.torznab_items(
        f"http://prowlarr:9696/{indexer_id}/api",
        params,
        link_origin="http://prowlarr:9696",
    )


def poll_search(
    fetcher,
    expected: int,
    check_fn,
    *,
    timeout: float = 75,
) -> dict:
    started = time.monotonic()
    attempts = []
    while True:
        request_started = time.monotonic()
        try:
            items = fetcher()
            if len(items) >= expected:
                check_fn(items)
                ok = True
            else:
                ok = False
            attempts.append(
                {
                    "status": 200,
                    "items": len(items),
                    "ok": ok,
                    "seconds": round(time.monotonic() - request_started, 3),
                }
            )
            if ok:
                end = time.monotonic()
                return {
                    "attempts": attempts,
                    "items": items,
                    "seconds": round(end - started, 3),
                    "same_request_success": len(attempts) == 1,
                }
        except httpx.HTTPStatusError as exc:
            attempts.append(
                {
                    "status": exc.response.status_code,
                    "items": 0,
                    "ok": False,
                    "seconds": round(time.monotonic() - request_started, 3),
                }
            )
        except (httpx.HTTPError, ValueError, ET.ParseError) as exc:
            attempts.append(
                {
                    "status": None,
                    "error": type(exc).__name__,
                    "items": 0,
                    "ok": False,
                    "seconds": round(time.monotonic() - request_started, 3),
                }
            )
        if time.monotonic() - started >= timeout:
            raise TimeoutError(f"verified result not available; attempts={attempts}")
        time.sleep(0.5)


TV_PAIRS = {("aniworld.to", "de-dub"), ("aniworld.to", "en-sub")}


def tv_check(tvdb: int, canonical_episode: int, native_episode: int):
    def check(items: list[dict]) -> None:
        assert len(items) == 2, len(items)
        seen = set()
        for item in items:
            _, payload, label = magnet.decode(item["magnet"])
            assert payload["provider"] == "aniworld.to"
            assert payload["kind"] == "episode"
            assert payload["canonical"] == {
                "namespace": "tvdb",
                "external_id": str(tvdb),
                "season": 1,
                "episode": canonical_episode,
            }, payload["canonical"]
            assert payload["native_season"] == 1
            assert payload["native_episode"] == native_episode, payload
            assert f".S01E{canonical_episode:02d}." in label, label
            seen.add((payload["provider"], payload["language"]))
        assert seen == TV_PAIRS, seen

    return check


def movie_check(native_ids: set[str], tmdb: str, imdb: str):
    def check(items: list[dict]) -> None:
        assert len(items) == len(native_ids), len(items)
        seen = set()
        for item in items:
            _, payload, _ = magnet.decode(item["magnet"])
            assert payload["provider"] == "filmo.to"
            assert payload["kind"] == "movie"
            metadata = payload["release_metadata"]
            assert metadata["native_id"] in native_ids
            assert metadata["audio_languages"] == ["deu", "eng"]
            seen.add(metadata["native_id"])
            attrs = item["attrs"]
            if attrs.get("anibridge_source_id") is not None:
                assert attrs["anibridge_source_id"] == metadata["native_id"]
            canonical = payload["canonical"]
            assert canonical and (canonical["namespace"], canonical["external_id"]) in {
                ("tmdb-movie", tmdb),
                ("imdb", imdb),
            }
        assert seen == native_ids, seen

    return check
