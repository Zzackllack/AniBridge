"""Exercise the API over container loopback. Only fixtures and private local credentials."""

import json
import time
import xml.etree.ElementTree as ET
from http.client import HTTPConnection, HTTPException
from pathlib import Path
from urllib.parse import urlencode

from catalog_core import magnet

TV = dict(t="tvsearch", tvdbid="123", season="1", ep="1")
MOVIE = dict(t="movie", tmdbid="990001")
IMDB = dict(t="movie", imdbid="tt9900001")
EXPECTED = {
    ("aniworld.to", "de-dub"),
    ("aniworld.to", "en-sub"),
    ("s.to", "de-dub"),
    ("s.to", "en-dub"),
}


def get(path: str) -> tuple[int, bytes]:
    client = HTTPConnection("127.0.0.1", 8000, timeout=18)
    try:
        client.request("GET", path)
        response = client.getresponse()
        return response.status, response.read()
    finally:
        client.close()


def search(params: dict, *, expected: int = 1, retry: bool = True) -> dict:
    credentials = Path("/data/credentials.json")
    if credentials.exists():
        params = dict(
            params, apikey=json.loads(credentials.read_bytes())["INDEXER_API_KEY"]
        )
    start = time.time()
    attempts = []
    while True:
        status, body = get("/torznab/api?" + urlencode(params))
        assert status in {200, 429, 503}, status
        items = ET.fromstring(body).findall("./channel/item") if status == 200 else []
        attempts.append([status, len(items)])
        if len(items) >= expected:
            break
        if not retry or time.time() - start >= 60:
            raise TimeoutError(f"no verified release after {attempts}")
        time.sleep(0.5)
    results = {}
    seen = set()
    for item in items:
        infohash, payload, label = magnet.decode(item.findtext("link", ""))
        assert infohash not in results
        attrs = {a.get("name"): a.get("value") for a in item.findall("{*}attr")}
        if params["t"] == "tvsearch":
            assert payload["canonical"] == dict(
                namespace="tvdb", external_id="123", season=1, episode=1
            )
            assert payload["kind"] == "episode" and ".S01E01." in label
            assert (
                attrs["tvdbid"] == "123" and attrs["episode"] == attrs["season"] == "1"
            )
            pair = payload["provider"], payload["language"]
            assert pair in EXPECTED and pair not in seen
            seen.add(pair)
        else:
            assert len(items) == 1 and payload["kind"] == "movie"
            assert payload["provider"] == "filmo.to" and payload["language"] == "mul"
            assert (
                payload["canonical"]["external_id"] == attrs["imdbid"] == IMDB["imdbid"]
            )
            metadata = payload["release_metadata"]
            assert metadata["audio_languages"] == ["deu", "eng"]
            assert (
                metadata["host"] == "VOE" and metadata["quality"]["resolution"] == 720
            )
        results[infohash] = item.findtext("guid")
    end = time.time()
    return dict(attempts=attempts, results=results, seconds=end - start, at=end)


def main() -> None:
    deadline = time.monotonic() + 60
    while time.monotonic() < deadline:
        try:
            if get("/health")[0] == 200:
                break
        except OSError, HTTPException:
            pass
        time.sleep(0.1)
    else:
        raise TimeoutError("API did not start")
    ready = time.time()
    tv = search(TV)
    movie = search(MOVIE)
    full = search(TV, expected=len(EXPECTED))
    assert tv["results"].items() <= full["results"].items()
    warm = time.time()
    warm_tv = search(TV, retry=False)
    warm_movie = search(MOVIE, retry=False)
    assert warm_tv["results"] == full["results"]
    assert (
        warm_movie["results"]
        == movie["results"]
        == search(IMDB, retry=False)["results"]
    )
    # Keep normal request traffic long enough to sample it independently of idle.
    for _ in range(5):
        assert search(TV, retry=False)["results"] == full["results"]
    print(
        json.dumps(
            dict(
                ready=ready,
                tv=tv,
                movie=movie,
                warm=warm,
                warm_tv=warm_tv,
                warm_movie=warm_movie,
                idle=time.time(),
            )
        )
    )


if __name__ == "__main__":
    main()
