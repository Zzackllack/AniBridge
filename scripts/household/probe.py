"""Exercise the API over container loopback. Only fixtures and private local credentials."""

import argparse
import hashlib
import json
import sys
import threading
import time
import xml.etree.ElementTree as ET
from http.client import HTTPConnection, HTTPException
from pathlib import Path
from urllib.parse import urlencode

from catalog_core import magnet

TV = dict(t="tvsearch", tvdbid="123", season="1", ep="1")
MOVIE = dict(t="movie", tmdbid="990001")
IMDB = dict(t="movie", imdbid="tt9900001")
PRINT_LOCK = threading.Lock()
EXPECTED = {
    ("aniworld.to", "de-dub"),
    ("aniworld.to", "en-sub"),
    ("s.to", "de-dub"),
    ("s.to", "en-dub"),
}

TV_LANGUAGES = EXPECTED
CASES = {
    "tv_example": {
        "params": dict(TV),
        "expected_total": 4,
        "kind": "episode",
        "canonical": {
            "namespace": "tvdb",
            "external_id": "123",
            "season": 1,
            "episode": 1,
        },
        "title_fragment": ".S01E01.",
        "providers": sorted({provider for provider, _ in TV_LANGUAGES}),
    },
    "tv_known": {
        "params": dict(t="tvsearch", tvdbid="124", season="1", ep="1"),
        "expected_total": 4,
        "kind": "episode",
        "canonical": {
            "namespace": "tvdb",
            "external_id": "124",
            "season": 1,
            "episode": 1,
        },
        "title_fragment": ".S01E01.",
        "providers": sorted({provider for provider, _ in TV_LANGUAGES}),
    },
    "tv_mapped": {
        "params": dict(t="tvsearch", tvdbid="125", season="1", ep="1"),
        "expected_total": 4,
        "kind": "episode",
        "canonical": {
            "namespace": "tvdb",
            "external_id": "125",
            "season": 1,
            "episode": 1,
        },
        "title_fragment": ".S01E01.",
        "providers": sorted({provider for provider, _ in TV_LANGUAGES}),
    },
    "movie": {
        "params": dict(MOVIE),
        "expected_total": 1,
        "kind": "movie",
        "canonical": {
            "namespace": "imdb",
            "external_id": "tt9900001",
            "season": None,
            "episode": None,
        },
        "providers": ["filmo.to"],
    },
}


def get(path: str, timeout: float = 18) -> tuple[int, bytes]:
    client = HTTPConnection("127.0.0.1", 8000, timeout=timeout)
    try:
        client.request("GET", path)
        response = client.getresponse()
        return response.status, response.read()
    finally:
        client.close()


def credentials() -> dict:
    path = Path("/data/credentials.json")
    if path.exists():
        return json.loads(path.read_bytes())
    return {}


def search(params: dict, *, expected: int = 1, retry: bool = True) -> dict:
    params = dict(params)
    api_key = credentials().get("INDEXER_API_KEY")
    if api_key:
        params["apikey"] = api_key
    start = time.time()
    attempts = []
    while True:
        status, body = get("/torznab/api?" + urlencode(params))
        assert status in {200, 429, 503}, status
        if status == 200:
            try:
                items = ET.fromstring(body).findall("./channel/item")
            except ET.ParseError as exc:
                attempts.append([status, 0])
                if not retry or time.time() - start >= 60:
                    raise TimeoutError(
                        f"malformed Torznab response after {attempts}: {exc}"
                    ) from exc
                time.sleep(0.5)
                continue
        else:
            items = []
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


def legacy_main() -> None:
    deadline = time.monotonic() + 60
    while time.monotonic() < deadline:
        try:
            if get("/health")[0] == 200:
                break
        except (OSError, HTTPException):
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


def validate_items(case_name: str, items: list[ET.Element], params: dict) -> dict:
    case = CASES[case_name]
    results = {}
    seen = set()
    for item in items:
        infohash, payload, label = magnet.decode(item.findtext("link", ""))
        if infohash in results:
            raise AssertionError(f"duplicate infohash in {case_name}")
        attrs = {
            attr.get("name"): attr.get("value") for attr in item.findall("{*}attr")
        }
        if case["kind"] == "episode":
            for key in ("namespace", "external_id", "season", "episode"):
                if payload["canonical"][key] != case["canonical"][key]:
                    raise AssertionError(
                        f"{case_name}: canonical {key} mismatch: {payload['canonical']}"
                    )
            if payload["kind"] != "episode":
                raise AssertionError(f"{case_name}: expected episode payload")
            if case["title_fragment"] not in label:
                raise AssertionError(f"{case_name}: unexpected label {label}")
            if (
                attrs.get("tvdbid") != case["canonical"]["external_id"]
                or attrs.get("season") != "1"
                or attrs.get("episode") != "1"
            ):
                raise AssertionError(f"{case_name}: torznab attrs mismatch {attrs}")
            pair = (payload["provider"], payload["language"])
            if pair not in TV_LANGUAGES:
                raise AssertionError(f"{case_name}: unexpected pair {pair}")
            if pair in seen:
                raise AssertionError(f"{case_name}: duplicate pair {pair}")
            seen.add(pair)
        else:
            if len(items) != 1 or payload["kind"] != "movie":
                raise AssertionError(f"{case_name}: unexpected movie results")
            if payload["provider"] != "filmo.to" or payload["language"] != "mul":
                raise AssertionError(f"{case_name}: unexpected provider/language")
            if payload["canonical"]["external_id"] != attrs.get("imdbid") or (
                payload["canonical"]["external_id"] != "tt9900001"
            ):
                raise AssertionError(f"{case_name}: canonical IMDb mismatch")
            metadata = payload["release_metadata"]
            if metadata["audio_languages"] != ["deu", "eng"]:
                raise AssertionError(f"{case_name}: unexpected audio languages")
            if metadata["host"] != "VOE" or metadata["quality"]["resolution"] != 720:
                raise AssertionError(f"{case_name}: unexpected offer metadata")
        guid = item.findtext("guid")
        if not guid or not guid.strip():
            raise AssertionError(f"{case_name}: item is missing a nonempty GUID")
        results[infohash] = guid
    signature = hashlib.sha256(
        json.dumps(sorted(results.items()), separators=(",", ":")).encode()
    ).hexdigest()
    return {"signature": signature}


def _failed_request(
    case_name: str, started: float, ended: float, error: Exception
) -> dict:
    return {
        "case": case_name,
        "started": started,
        "ended": ended,
        "seconds": ended - started,
        "status": None,
        "items": 0,
        "expected_total": CASES[case_name]["expected_total"],
        "correct": False,
        "complete": False,
        "signature": None,
        "providers": [],
        "languages": [],
        "error": f"{type(error).__name__}: {error}",
    }


def single_request(case_name: str, *, announce: bool = False) -> dict:
    case = CASES[case_name]
    params = dict(case["params"])
    api_key = credentials().get("INDEXER_API_KEY")
    if api_key:
        params["apikey"] = api_key
    started = time.time()
    client = HTTPConnection("127.0.0.1", 8000, timeout=25)
    marker_printed = False
    try:
        client.request("GET", "/torznab/api?" + urlencode(params))
        if announce:
            # Emit only after the request has been written to the connection.
            _print_line(f"PROBE_REQUEST {case_name} {started:.6f}")
            marker_printed = True
        response = client.getresponse()
        status = response.status
        body = response.read()
    except (HTTPException, OSError) as exc:
        if announce and not marker_printed:
            _print_line(f"PROBE_FAILURE {case_name} {started:.6f}")
        return _failed_request(case_name, started, time.time(), exc)
    finally:
        client.close()
    ended = time.time()
    items = []
    if status == 200:
        try:
            items = ET.fromstring(body).findall("./channel/item")
        except ET.ParseError as exc:
            return _failed_request(case_name, started, ended, exc)
    providers = []
    languages = []
    signature = None
    valid = False
    error = None
    if status == 200:
        try:
            checked = validate_items(case_name, items, params)
            signature = checked["signature"]
            valid = len(items) > 0
            for item in items:
                _, payload, _ = magnet.decode(item.findtext("link", ""))
                providers.append(payload["provider"])
                languages.append(payload["language"])
        except Exception as exc:  # surface validation errors in the result JSON
            error = f"{type(exc).__name__}: {exc}"
    providers = sorted(set(providers))
    languages = sorted(set(languages))
    return {
        "case": case_name,
        "started": started,
        "ended": ended,
        "seconds": ended - started,
        "status": status,
        "items": len(items),
        "expected_total": case["expected_total"],
        "correct": bool(valid),
        "complete": bool(valid and len(items) >= case["expected_total"]),
        "signature": signature,
        "providers": providers,
        "languages": languages,
        "error": error,
    }


def _print_line(text: str) -> None:
    with PRINT_LOCK:
        print(text, flush=True)


def _concurrent(cases: list[str]) -> dict:
    barrier = threading.Barrier(len(cases))
    results = {}

    def run(case_name: str) -> None:
        started = time.time()
        try:
            barrier.wait(timeout=10)
            results[case_name] = single_request(case_name, announce=True)
        except Exception as exc:
            results[case_name] = _failed_request(case_name, started, time.time(), exc)

    threads = [
        threading.Thread(target=run, args=(name,), daemon=True) for name in cases
    ]
    for thread in threads:
        thread.start()
    for thread in threads:
        thread.join()
    return {"mode": "concurrent", "results": results}


def wait_health() -> dict:
    started = time.time()
    deadline = time.monotonic() + 60
    while time.monotonic() < deadline:
        try:
            if get("/health", timeout=1)[0] == 200:
                return {"ready": time.time(), "started": started}
        except (OSError, HTTPException):
            pass
        time.sleep(0.1)
    raise TimeoutError("API did not start")


def demand_report() -> dict:
    import sqlite3
    from contextlib import closing

    path = Path("/demand/demand.sqlite")
    if not path.exists():
        return {"jobs": [], "now": time.time()}
    try:
        with closing(
            sqlite3.connect(path.resolve().as_uri() + "?mode=ro", uri=True, timeout=1)
        ) as db:
            db.row_factory = sqlite3.Row
            rows = [
                dict(row)
                for row in db.execute("SELECT * FROM demand_job ORDER BY rowid")
            ]
    except sqlite3.Error as exc:
        return {"jobs": [], "error": type(exc).__name__, "now": time.time()}
    for row in rows:
        row.pop("request_key", None)
        # Keep the normalized text length only; fixture searches carry IDs.
        text = row.pop("text", "")
        row["text_len"] = len(text)
    return {"jobs": rows, "now": time.time()}


def argparse_main(argv: list[str]) -> None:
    parser = argparse.ArgumentParser()
    parser.add_argument(
        "--mode",
        choices=("legacy", "health", "concurrent", "request", "demand", "identity"),
        default="legacy",
    )
    parser.add_argument("--case")
    parser.add_argument("--cases", default="")
    args = parser.parse_args(argv)
    if args.mode == "identity":
        print(
            json.dumps(
                {
                    "tv": search(TV, expected=len(EXPECTED))["results"],
                    "movie": search(MOVIE)["results"],
                }
            )
        )
    elif args.mode == "health":
        print(json.dumps(wait_health()))
    elif args.mode == "demand":
        print(json.dumps(demand_report()))
    elif args.mode == "request":
        if args.case not in CASES:
            parser.error("--case must name a fixture case")
        print(json.dumps(single_request(args.case, announce=True)))
    elif args.mode == "concurrent":
        cases = [name for name in args.cases.split(",") if name]
        if not cases or any(name not in CASES for name in cases):
            parser.error("--cases must name fixture cases")
        print(json.dumps(_concurrent(cases)))
    else:
        legacy_main()


if __name__ == "__main__":
    if len(sys.argv) == 1:
        legacy_main()
    else:
        argparse_main(sys.argv[1:])
