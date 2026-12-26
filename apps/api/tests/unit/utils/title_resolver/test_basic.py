def test_build_index_from_html():
    from app.utils.title_resolver import build_index_from_html

    html = """
    <html><body>
    <a href="/anime/stream/slug-one">Title One</a>
    <a href="/anime/stream/slug-two">Title Two</a>
    </body></html>
    """
    index = build_index_from_html(html)
    assert index == {"slug-one": "Title One", "slug-two": "Title Two"}


def test_build_index_from_redesigned_alphabet_page():
    """AniWorld's redesigned index links series as /anime/<slug>."""
    from app.utils.title_resolver import build_index_from_html

    html = """
    <html><body>
    <a href="/animes?by=genre">Genres</a>
    <a href="/genre/drama" class="series-genre-tag">Drama</a>
    <ul>
      <li><a href="/anime/naruto">Naruto</a></li>
      <li><a href="/anime/naruto-shippuden">Naruto Shippuden</a></li>
      <li><a href="/anime/ghost-in-the-shell-sac_2045">Ghost in the Shell: SAC_2045</a></li>
    </ul>
    </body></html>
    """
    index = build_index_from_html(html)
    assert index == {
        "naruto": "Naruto",
        "naruto-shippuden": "Naruto Shippuden",
        "ghost-in-the-shell-sac_2045": "Ghost in the Shell: SAC_2045",
    }


def test_aniworld_slug_pattern_accepts_both_route_styles():
    from app.utils.title_resolver import _extract_slug

    assert _extract_slug("/anime/naruto") == "naruto"
    assert _extract_slug("https://aniworld.to/anime/naruto/staffel-1") == "naruto"
    assert _extract_slug("/anime/stream/naruto") == "naruto"
    assert _extract_slug("/anime/stream/naruto/staffel-1/episode-2") == "naruto"
    assert _extract_slug("/anime/stream/stream") == "stream"
    assert _extract_slug("/anime/stream") is None
    assert _extract_slug("/anime/stream/") is None
    assert _extract_slug("/animes?by=alpha") is None
