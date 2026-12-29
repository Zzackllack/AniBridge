from __future__ import annotations

import re
from functools import lru_cache
from urllib.parse import urlsplit

from bs4 import Tag
from catalog_core.providers.aniworld import listing_aliases

from app.providers.base import CatalogProvider

ANIWORLD_SLUG_PATTERN = re.compile(
    r"/anime/(?:stream/)?(?!stream(?:[/?#]|$))([A-Za-z0-9_-]+)(?=[/?#]|$)"
)


def extract_aniworld_slug(href: object, *, base_url: str | None = None) -> str | None:
    """Accept both AniWorld routes, including links on a configured mirror."""
    try:
        parsed = urlsplit(str(href or ""))
        if parsed.scheme and (
            parsed.scheme not in {"http", "https"} or not parsed.netloc
        ):
            return None
        if parsed.netloc:
            configured = urlsplit(base_url or "").hostname
            if (
                parsed.username is not None
                or not parsed.hostname
                or parsed.hostname not in {"aniworld.to", "www.aniworld.to", configured}
            ):
                return None
    except ValueError:
        return None

    if any(segment in {".", ".."} for segment in parsed.path.split("/")):
        return None
    match = ANIWORLD_SLUG_PATTERN.match(parsed.path)
    return match[1] if match else None


class AniworldCatalogProvider(CatalogProvider):
    """AniWorld provider with path-safe legacy/current slug extraction."""

    def _index_aliases(self, anchor: Tag, title: str) -> str:
        legacy = super()._index_aliases(anchor, title)
        if legacy or not anchor.parent or anchor.parent.name != "li":
            return legacy
        return listing_aliases(title, str(anchor.parent.get("data-search") or ""))

    def slug_from_href(self, href: object) -> str | None:
        return extract_aniworld_slug(href, base_url=self.base_url)


def _build_provider() -> CatalogProvider:
    """Build the AniWorld CatalogProvider with configured index sources.

    Returns:
        A configured CatalogProvider instance for AniWorld.
    """
    from app.config import (
        ANIWORLD_ALPHABET_HTML,
        ANIWORLD_ALPHABET_URL,
        ANIWORLD_BASE_URL,
        ANIWORLD_TITLES_REFRESH_HOURS,
        RELEASE_GROUP_ANIWORLD,
    )

    return AniworldCatalogProvider(
        key="aniworld.to",
        slug_pattern=ANIWORLD_SLUG_PATTERN,
        base_url=ANIWORLD_BASE_URL,
        alphabet_url=ANIWORLD_ALPHABET_URL,
        alphabet_html=ANIWORLD_ALPHABET_HTML,
        titles_refresh_hours=ANIWORLD_TITLES_REFRESH_HOURS,
        default_languages=["German Dub", "German Sub", "English Sub"],
        release_group=RELEASE_GROUP_ANIWORLD,
    )


@lru_cache(maxsize=1)
def get_provider() -> CatalogProvider:
    """Return the cached AniWorld provider instance.

    Returns:
        The singleton CatalogProvider instance for AniWorld.
    """
    return _build_provider()
