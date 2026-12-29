from app.providers.aniworld.provider import get_provider


def test_slug_from_href_handles_old_and_new_paths() -> None:
    provider = get_provider()
    assert provider.slug_from_href("/anime/stream/naruto") == "naruto"
    assert provider.slug_from_href("/anime/naruto") == "naruto"
    assert provider.slug_from_href("https://aniworld.to/anime/naruto") == "naruto"
    assert provider.slug_from_href("/anime/stream") is None
    assert provider.slug_from_href("https://evil.example/anime/naruto") is None


def test_parse_index_and_alts_handles_redesigned_listing() -> None:
    html = """
    <li class="series-item" data-search="naruto naruto classic">
      <a href="/anime/naruto">Naruto</a>
    </li>
    <li>
      <a href="/anime/stream/legacy-show" data-alternative-title="Legacy, Alt">
        Legacy Show
      </a>
    </li>
    <a href="/anime/stream">Broken</a>
    <a href="/animes">All</a>
    """
    index, alts = get_provider().parse_index_and_alts(html)
    assert index == {"naruto": "Naruto", "legacy-show": "Legacy Show"}
    assert alts == {
        "naruto": ["Naruto", "naruto classic"],
        "legacy-show": ["Legacy Show", "Legacy", "Alt"],
    }
