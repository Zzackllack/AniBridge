import pytest

from app.providers.aniworld.provider import extract_aniworld_slug
from app.utils.title_resolver import _extract_slug, _parse_index_and_alts


@pytest.mark.parametrize(
    ("href", "expected"),
    [
        ("/anime/stream/naruto", "naruto"),
        ("/anime/naruto", "naruto"),
        ("/anime/stream/naruto/staffel-1/episode-1", "naruto"),
        ("https://aniworld.to/anime/naruto/staffel-1/episode-1", "naruto"),
        ("https://aniworld.to/anime/stream/naruto", "naruto"),
        ("/anime/naruto?by=alpha#top", "naruto"),
        ("/anime/d_cide-traumerei-the-animation", "d_cide-traumerei-the-animation"),
    ],
)
def test_extract_slug_supports_legacy_and_current_aniworld_paths(
    href: str, expected: str
) -> None:
    assert extract_aniworld_slug(href) == expected
    assert _extract_slug(href, "aniworld.to") == expected


@pytest.mark.parametrize(
    "href",
    [
        "",
        "/animes",
        "/animekalender",
        "/anime",
        "/anime/",
        "/anime/stream",
        "/anime/stream/",
        "/foo/anime/naruto",
        "anime/naruto",
        "/serie/naruto",
        "https://evil.example/anime/naruto",
        "//evil.example/anime/naruto",
        "https://aniworld.to@evil.example/anime/naruto",
        "https:///anime/naruto",
        "javascript:https://aniworld.to/anime/naruto",
        "/anime/naruto%2fevil",
        "/anime/%2e%2e/naruto",
        "/anime/naruto/../evil",
    ],
)
def test_extract_slug_rejects_non_catalogue_or_ambiguous_paths(href: str) -> None:
    assert extract_aniworld_slug(href) is None
    assert _extract_slug(href, "aniworld.to") is None


def test_parse_index_reads_current_listing_markup_and_keeps_legacy_links() -> None:
    html = """
    <ul>
      <li class="series-item" data-search="naruto naruto classic">
        <a href="/anime/naruto">Naruto</a>
      </li>
      <li class="series-item">
        <a href="/anime/naruto-shippuden">Naruto Shippuden</a>
      </li>
      <li>
        <a href="/anime/stream/legacy-show" data-alternative-title="Legacy, Alt">
          Legacy Show
        </a>
      </li>
      <a href="/animes?by=alpha">Alphabet</a>
      <a href="https://evil.example/anime/naruto">Copy</a>
    </ul>
    """
    index, alts = _parse_index_and_alts(html, "aniworld.to")
    assert index == {
        "naruto": "Naruto",
        "naruto-shippuden": "Naruto Shippuden",
        "legacy-show": "Legacy Show",
    }
    assert alts["naruto"] == ["Naruto", "naruto classic"]
    assert alts["legacy-show"] == ["Legacy Show", "Legacy", "Alt"]
