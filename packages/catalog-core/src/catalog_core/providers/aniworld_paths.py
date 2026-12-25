"""Translate AniWorld URLs at the network boundary, keeping stored IDs stable."""

import re

LISTING = "/animes?by=alpha"
_TITLE = re.compile(r"/anime/(?!stream(?:/|$))([^/?#]+)(/[^?#]*)?")
_FILM = re.compile(r"/staffel-0(?:/episode-([1-9][0-9]*))?")
_LEGACY_FILM = re.compile(r"/filme(?:/film-([1-9][0-9]*))?")


def canonical_path(path: str) -> str:
    """Preserve pre-redesign title, season and movie anchors for existing grabs."""
    match = _TITLE.fullmatch(path)
    if not match:
        return path
    slug, suffix = match.groups(default="")
    if film := _FILM.fullmatch(suffix):
        suffix = "/filme" + (f"/film-{film[1]}" if film[1] else "")
    return f"/anime/stream/{slug}{suffix}"


def fetch_path(path: str) -> str:
    # A worker may resume with the old listing root already in its checkpoint.
    if path == "/animes-alphabet":
        return LISTING
    if not path.startswith("/anime/stream/"):
        return path
    slug, _, tail = path.removeprefix("/anime/stream/").partition("/")
    suffix = "/" + tail if tail else ""
    if film := _LEGACY_FILM.fullmatch(suffix):
        suffix = "/staffel-0" + (f"/episode-{film[1]}" if film[1] else "")
    return f"/anime/{slug}{suffix}"
