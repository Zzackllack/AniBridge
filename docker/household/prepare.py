"""Prepare an episode, season or movie through the existing bounded Torznab search path."""

import argparse
import time
import xml.etree.ElementTree as ET
from http.client import HTTPException
from pathlib import Path
from urllib.parse import urlencode

from catalog_core import magnet, query

from .indexing import explain
from .status import request


def parameters(argv: list[str] | None = None) -> dict[str, str]:
    parser = argparse.ArgumentParser(description=__doc__)
    sub = parser.add_subparsers(dest="kind", required=True)
    episode = sub.add_parser("episode")
    episode.add_argument("tvdbid")
    episode.add_argument("season")
    episode.add_argument("ep")
    season = sub.add_parser("season")
    season.add_argument("tvdbid")
    season.add_argument("season")
    movie = sub.add_parser("movie")
    movie.add_argument("tmdbid")
    # Free text intersects with canonical IDs and can hide localized titles.
    args = vars(parser.parse_args(argv))
    kind = args.pop("kind")
    args["t"] = "movie" if kind == "movie" else "tvsearch"
    params = {name: value for name, value in args.items() if value is not None}
    try:
        parsed = query.parse(params)
        if kind == "episode" and not parsed.episode:
            parser.error("specify a positive episode number")
    except ValueError:
        parser.error("check the ID, coordinates")
    return params


def matches(raw: bytes, params: dict[str, str]) -> list[str]:
    parsed = query.parse(params)
    namespace, external_id = next(iter(parsed.ids.items()))
    expected = dict(
        namespace=namespace,
        external_id=external_id,
        season=parsed.season,
        episode=parsed.episode,
    )
    releases = []
    for item in ET.fromstring(raw).findall("./channel/item"):
        # Never accept a title-only match, another coordinate or a fabricated RSS item.
        _, payload, label = magnet.decode(item.findtext("link", ""))
        canonical = payload["canonical"]
        # The local query engine intersects every requested ID with a unique
        # title mapping. A TMDb-filtered movie can still carry its preferred
        # IMDb identity in the grab. Never apply this to episode coordinates.
        imdb_movie = (
            parsed.mode == "movie"
            and payload["kind"] == "movie"
            and canonical is not None
            and canonical["namespace"] == "imdb"
        )
        season_hit = (
            parsed.mode == "tvsearch"
            and parsed.episode is None
            and payload["kind"] == "episode"
            and canonical is not None
            and canonical["episode"] is not None
            and canonical["episode"] > 0
            and canonical == dict(expected, episode=canonical["episode"])
        )
        exact = canonical == expected and (
            parsed.mode == "movie" or parsed.episode is not None
        )
        if exact or imdb_movie or season_hit:
            releases.append(f"{label} ({payload['provider']}, {payload['language']})")
    return releases


def main() -> None:
    from .settings import api_environment

    params = parameters()
    mode = "aio" if Path("/opt/worker/bin/python").exists() else "split"
    params["apikey"] = api_environment(mode)["INDEXER_API_KEY"]
    print(
        "Checking verified releases. Waiting up to 10 seconds for priority indexing.",
        flush=True,
    )
    start = time.monotonic()
    try:
        status, raw = request(
            "127.0.0.1", 8000, "/torznab/api?" + urlencode(params), timeout=18
        )
        if status == 200:
            results = matches(raw, params)
            if results:
                print(f"Ready in {time.monotonic() - start:.2f}s. No media downloaded.")
                if params["t"] == "tvsearch" and "ep" not in params:
                    print(
                        "Partial season coverage. Only verified releases on this page are shown. Prepare missing episodes individually."
                    )
                print(*results, sep="\n")
                return
        elif status not in (429, 503):
            raise SystemExit(
                f"Search failed (HTTP {status}). Check settings and indexer authentication."
            )
    except OSError, HTTPException, ValueError, ET.ParseError:
        raise SystemExit(
            "Search unavailable. Check household.status and API logs."
        ) from None
    print(
        f"No verified release yet (HTTP {status}). Check household.status, then retry manually."
    )
    explain(params)
    raise SystemExit(2)


if __name__ == "__main__":
    main()
