"""Small, offline examples of the AniWorld listing and player markup."""

import pytest

from catalog_core.providers.aniworld import Link, parse


def test_listing_and_series_share_pre_redesign_anchors():
    listing = parse(
        b'<html><body><a href="/animes?by=genre">Genres</a>'
        b'<li class="series-item" data-search="example another name, example">'
        b'<a href="/anime/example">Example</a></li></body></html>',
        "listing",
    )
    assert listing.links == (
        Link("/anime/stream/example", "Example", ("another name",)),
    )
    page = parse(
        b"""<html><body><h1 class="series-hero__title">Example</h1>
        <p class="series-hero__meta">
            <a href="/jahr/2002">2002</a> - <a href="/jahr/2007">2007</a>
            <a href="https://www.imdb.com/title/tt0409591/">IMDb</a>
        </p>
        <a href="/anime/example/staffel-0">Movies</a>
        <a href="/anime/example/staffel-1">First</a>
        <aside><a href="/jahr/1999">1999</a>
            <a href="https://www.imdb.com/title/tt1234567/">Other</a>
        </aside></body></html>""",
        "detail",
        listing.links[0].path,
    )
    assert page.title == "Example" and page.year == 2002
    assert page.explicit_imdb == "tt0409591"
    assert {link.path for link in page.links} == {
        "/anime/stream/example/filme",
        "/anime/stream/example/staffel-1",
    }


@pytest.mark.parametrize(
    ("season", "suffix"), [(0, "filme/film-2"), (1, "staffel-1/episode-2")]
)
def test_season_and_movie_rows_keep_languages_and_titles(season, suffix):
    body = f"""<html><body><table><tr class="episode-row"
        onclick="window.location='/anime/example/staffel-{season}/episode-2'">
        <td><strong class="episode-title-ger">Anfang</strong>
            <span class="episode-title-eng">Beginning</span></td>
        <td><span class="lang-chips">
            <span class="lang-chip--dub"><svg><use href="#icon-flag-german"></use></svg><span>DUB</span></span>
            <span class="lang-chip--sub"><svg><use href="#icon-flag-english"></use></svg></span>
            <span class="lang-chip--sub"><svg><use href="#icon-flag-unknown"></use></svg></span>
        </span></td>
        </tr></table></body></html>"""
    anchor = "/anime/stream/example/" + suffix
    page = parse(body.encode(), "detail", anchor.rsplit("/", 1)[0])
    (row,) = page.episodes
    assert row.path == anchor
    assert row.title == "Beginning" and row.aliases == ("Anfang",)
    assert row.languages == ("de-dub", "en-sub") and row.unknown_languages == 1


@pytest.mark.parametrize(
    ("attributes", "languages", "unknown"),
    [
        ('data-language-id="4"', ("en-dub",), 0),
        ('data-language-id="99" data-track-key="de"', (), 1),
        ('data-track-key="ja+de"', ("de-sub",), 0),
        ('data-language-label="Englisch · Untertitel"', ("en-sub",), 0),
        ("", (), 1),
    ],
)
def test_episode_heading_and_offer_evidence(attributes, languages, unknown):
    body = f"""<html><body><h1 class="episode-title">
        <span class="episode-title__context">Example · Staffel 1 · Episode 2</span>
        <span class="episode-title__main">Anfang</span></h1>
        <span class="episode-title__alt">Beginning</span>
        <button data-provider-name="VOE" data-play-url="/r?t=private" {attributes}></button>
        </body></html>"""
    page = parse(body.encode(), "detail", "/anime/stream/example/staffel-1/episode-2")
    assert page.title == "Example" and page.episode_title == "Beginning"
    assert page.episode_aliases == ("Anfang",)
    assert page.languages == languages and page.unknown_languages == unknown
    assert "private" not in repr(page)


def test_listing_handles_mixed_case_accents_and_ignores_broken_html_entities():
    page = parse(
        """<html><body><li class="series-item"
        data-search="mÄr märchen awakens romance, mar heaven, mär, bad #039 s, bad and quot name">
        <a href="/anime/mar">MÄR</a></li></body></html>""".encode(),
        "listing",
    )
    assert page.links[0].aliases == ("märchen awakens romance", "mar heaven")
