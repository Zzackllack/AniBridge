"""Explicit season-row metadata; missing labels never establish absence.

Recognized AniWorld microdata/redesigned rows and Serienstream v2 rows are
bounded positive observations. No host hints, player URLs, inferred languages
or numbering maps.
"""

import re
from html.parser import HTMLParser
from pathlib import PurePosixPath

from catalog_core.identity import path as normalize_path
from catalog_core.json_codec import require

from .aniworld_languages import LEGACY_FLAGS
from .aniworld_paths import canonical_path
from .sto_languages import FLAGS

NEW_FLAGS = {
    ("dub", "german"): "de-dub",
    ("dub", "english"): "en-dub",
    ("sub", "german"): "de-sub",
    ("sub", "english"): "en-sub",
}


class Rows(HTMLParser):
    def __init__(self, provider: str, episode_pattern) -> None:
        super().__init__(convert_charrefs=True)
        self.provider, self.pattern = provider, episode_pattern
        self.rows = {}
        self.row = None
        self.capture = None
        self.chip_stack = []

    def target(self, raw: str) -> str | None:
        origin = f"https://{self.provider}"
        if raw.startswith(origin + "/"):
            raw = raw[len(origin) :]
        if self.provider == "aniworld.to":
            raw = canonical_path(raw)
        return normalize_path(raw) if self.pattern.fullmatch(raw) else None

    def handle_starttag(self, tag: str, attributes) -> None:
        attrs = dict(attributes)
        classes = (attrs.get("class") or "").split()
        if tag == "tr":
            require(self.row is None, "nested episode row")
            legacy = (
                self.provider == "aniworld.to"
                and attrs.get("itemtype") == "http://schema.org/Episode"
            )
            if legacy or "episode-row" in classes:
                self.row = {
                    "paths": set(),
                    "names": [],
                    "languages": set(),
                    "unknown": set(),
                    "legacy": legacy,
                }
                self.chip_stack = []
                click = re.fullmatch(
                    r"window\.location\s*=\s*['\"]([^'\"]+)['\"]",
                    attrs.get("onclick") or "",
                )
                if click:
                    path = self.target(click[1])
                    if path:
                        self.row["paths"].add(path)
        if self.row is None:
            return
        if tag == "a":
            path = self.target(attrs.get("href") or "")
            if path:
                self.row["paths"].add(path)
        if self.provider == "aniworld.to" and tag == "span":
            kind = (
                "dub"
                if "lang-chip--dub" in classes
                else "sub"
                if "lang-chip--sub" in classes
                else None
            )
            self.chip_stack.append(kind)
        if tag in ("strong", "span") and (
            self.row["legacy"]
            or {"episode-title-ger", "episode-title-eng"}.intersection(classes)
        ):
            self.capture = (tag, [])
        if self.provider == "aniworld.to" and tag == "img" and "flag" in classes:
            code = PurePosixPath(attrs.get("src") or "").name.lower()
            language = LEGACY_FLAGS.get(code)
        elif self.provider == "aniworld.to" and tag == "use" and self.chip_stack:
            href = attrs.get("href") or attrs.get("xlink:href") or ""
            flag = re.fullmatch(r"#icon-flag-([a-z-]+)", href)
            if not flag:
                return
            chip = next((value for value in reversed(self.chip_stack) if value), None)
            language = NEW_FLAGS.get((chip, flag[1]))
            code = f"{chip or 'unknown'}:{flag[1]}"
        elif self.provider == "s.to" and tag == "svg" and "watch-language" in classes:
            flags = set(classes) & FLAGS.keys()
            code = ",".join(sorted(flags)) or "unknown"
            language = FLAGS.get(code)
        else:
            return
        if language:
            self.row["languages"].add(language)
        else:
            self.row["unknown"].add(code)

    def handle_data(self, data: str) -> None:
        if self.capture:
            self.capture[1].append(data)

    def handle_endtag(self, tag: str) -> None:
        if (
            self.provider == "aniworld.to"
            and tag == "span"
            and self.row is not None
            and self.chip_stack
        ):
            self.chip_stack.pop()
        if self.capture and tag == self.capture[0]:
            name = " ".join("".join(self.capture[1]).split())
            require(len(name.encode()) <= 512, "row title overflow")
            if name:
                self.row["names"].append(name)
            self.capture = None
        if tag != "tr" or self.row is None:
            return
        row, self.row = self.row, None
        self.capture = None
        self.chip_stack = []
        require(len(row["paths"]) <= 1, "conflicting row paths")
        if not row["paths"]:
            return
        from .aniworld import EpisodeRow

        path = next(iter(row["paths"]))
        names = tuple(dict.fromkeys(row["names"]))
        require(len(names) <= 2, "ambiguous row names")
        record = EpisodeRow(
            path,
            names[-1] if names else None,
            names[:-1],
            tuple(sorted(row["languages"])),
            len(row["unknown"]),
        )
        require(
            path not in self.rows or self.rows[path] == record,
            "conflicting episode rows",
        )
        self.rows[path] = record
        require(len(self.rows) <= 10000, "episode row overflow")


def parse_rows(body: bytes, provider: str, episode_pattern, page_path: str) -> tuple:
    """Rows only exist relative to a real parent page.

    Absence of a page path is a caller bug, not evidence that the page lists no
    episodes: returning an empty tuple here would fabricate a complete listing.
    """
    require(
        type(page_path) is str
        and 0 < len(page_path.encode()) <= 1024
        and page_path.startswith("/")
        and not page_path.endswith("/")
        and not any(character in page_path for character in "\\?#"),
        "episode rows require a page path",
    )
    page_path = canonical_path(page_path)
    parser = Rows(provider, episode_pattern)
    parser.feed(body.decode("utf-8"))
    parser.close()
    require(parser.row is None, "incomplete episode row")
    return tuple(
        row for row in parser.rows.values() if row.path.startswith(page_path + "/")
    )
