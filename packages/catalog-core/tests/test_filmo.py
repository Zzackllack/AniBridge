from pathlib import Path

import pytest

from catalog_core.json_codec import ContractError
from catalog_core.providers.filmo import offer_metadata, parse
from catalog_core.release_metadata import validate

FIXTURES = Path(__file__).parent / "fixtures"


def fixture(name: str) -> bytes:
    return (FIXTURES / name).read_bytes()


def test_listing_returns_movie_paths_and_next_page_only() -> None:
    page = parse(fixture("filmo-listing.html"), "listing")

    assert [(link.path, link.name) for link in page.links] == [
        ("/movies/example-film", "Example Film")
    ]
    assert page.next_pages == ("/movies?page=2",)


def test_listing_accepts_complete_html_fragment_from_worker_fixtures() -> None:
    page = parse(
        b'<div class="movie-poster-grid-card">'
        b'<a href="/movies/film-one">Observed Film</a></div>',
        "listing",
        "/movies",
    )

    assert page.links[0].path == "/movies/film-one"


@pytest.mark.parametrize(
    "body",
    [
        b'<div class="movie-poster-grid-card"><a href="/movies/film-one">Film</a>',
        (
            b'<html><body><div class="movie-poster-grid-card">'
            b'<a href="/movies/film-one">Film</a></body></html>'
        ),
        (
            b'<div><article class="movie-poster-grid-card">'
            b'<a href="/movies/film-one">Film</a></div>'
        ),
    ],
)
def test_listing_rejects_an_unclosed_movie_card_wrapper(body: bytes) -> None:
    with pytest.raises(ContractError, match="incomplete Filmo HTML"):
        parse(body, "listing", "/movies")


def test_detail_rejects_an_unclosed_provider_row_at_document_end() -> None:
    body = b"""<html><body><h1>Example</h1>
    <div class="provider-row">
      <span class="provider-row__lang">German</span>
      <button data-provider-chip data-movie-link-id="41" aria-label="VOE"></button>
    </body></html>"""

    with pytest.raises(ContractError, match="incomplete Filmo HTML"):
        parse(body, "detail", "/movies/example")


def test_detail_rejects_an_unclosed_provider_container_at_document_end() -> None:
    body = b"""<html><body><h1>Example</h1><div class="provider-rows">
    <div class="provider-row">
      <span class="provider-row__lang">German</span>
      <button data-provider-chip data-movie-link-id="41" aria-label="VOE"></button>
    </div>
    </body></html>"""

    with pytest.raises(ContractError, match="incomplete Filmo HTML"):
        parse(body, "detail", "/movies/example")


def test_listing_uses_the_configured_origin_and_rejects_foreign_cards():
    body = fixture("filmo-listing.html").replace(
        b"https://filmo.to", b"https://mirror.example"
    )
    page = parse(body, "listing", origin="https://mirror.example")
    assert page.links[0].path == "/movies/example-film"
    assert page.next_pages == ("/movies?page=2",)
    with pytest.raises(ContractError, match="foreign Filmo link"):
        parse(body, "listing")


def test_detail_preserves_offer_context_without_player_tokens() -> None:
    page = parse(fixture("filmo-detail.html"), "detail", "/movies/example-film")

    assert page.title == "Example Film"
    assert page.year == 2022
    assert len(page.offers) == 3
    mixed = page.offers[0]
    assert mixed["native_id"] == "1001"
    assert mixed["language_label"] == "Japanese Sub / German Dub"
    assert mixed["audio_languages"] == ["deu"]
    assert mixed["subtitle_languages"] == ["jpn"]
    assert mixed["audio_role"] == "dubbed"
    assert mixed["quality"] == {
        "labels": ["WEB", "720p"],
        "source": "web",
        "resolution": 720,
    }
    assert page.offers[1]["audio_languages"] == ["spa"]
    assert page.offers[1]["subtitle_languages"] is None
    assert page.offers[2]["audio_languages"] == ["und"]
    assert all("token" not in offer for offer in page.offers)
    assert all("SYNTHETIC_SECRET_TOKEN" not in repr(offer) for offer in page.offers)


def test_stray_end_tag_does_not_close_a_provider_chip():
    body = fixture("filmo-detail.html").replace(
        b"720p</span>\n      </button>",
        b"720p</span></span>\n      </button>",
    )
    page = parse(body, "detail", "/movies/example-film")
    assert len(page.offers) == 3
    assert len({offer["variant_anchor"] for offer in page.offers}) == 3
    assert all(validate(offer) == offer for offer in page.offers)


def test_nested_quality_markup_retains_the_complete_label():
    body = fixture("filmo-detail.html").replace(b"720p</span>", b"<b>720</b>p</span>")
    page = parse(body, "detail", "/movies/example-film")
    assert page.offers[0]["quality"]["labels"] == ["WEB", "720p"]
    assert page.offers[0]["quality"]["resolution"] == 720


def test_duplicate_language_labels_are_rejected():
    body = fixture("filmo-detail.html").replace(
        b'<span class="provider-row__lang">Japanese Sub / German Dub</span>',
        b'<span class="provider-row__lang">Japanese Sub / German Dub</span>'
        b'<span class="provider-row__lang">English</span>',
        1,
    )
    with pytest.raises(ContractError, match="ambiguous Filmo offer language"):
        parse(body, "detail", "/movies/example-film")


def test_nested_provider_rows_cannot_relabel_the_outer_offer():
    body = b"""<h1>Example</h1>
    <div class="provider-row">
      <span class="provider-row__lang">German</span>
      <div class="provider-row">
        <span class="provider-row__lang">Japanese</span>
        <button data-provider-chip data-movie-link-id="42" aria-label="VOE"></button>
      </div>
      <button data-provider-chip data-movie-link-id="41" aria-label="VOE"></button>
    </div>"""
    with pytest.raises(ContractError, match="nested Filmo provider row"):
        parse(body, "detail", "/movies/example")


@pytest.mark.parametrize(
    ("label", "audio", "subtitles", "role"),
    [
        ("Italian", ["ita"], None, "unknown"),
        ("Spanish", ["spa"], None, "unknown"),
        ("Englische", ["eng"], None, "unknown"),
        ("Französisch", ["fra"], None, "unknown"),
        ("JPN Sub / GER Dub", ["deu"], ["jpn"], "dubbed"),
        ("Original Japanese", ["jpn"], None, "original"),
        ("UND", ["und"], None, "unknown"),
    ],
)
def test_declared_languages_are_not_inferred_from_movie_origin(
    label: str, audio: list[str], subtitles: list[str] | None, role: str
) -> None:
    from catalog_core.providers.filmo import _language_facts

    assert _language_facts(label) == (audio, subtitles, role)


def test_offer_host_normalization_handles_observed_case_variants() -> None:
    assert offer_metadata("1001", "voe", "Deutsch", [])["host"] == "VOE"
    assert offer_metadata("1001", "BySe", "Deutsch", [])["host"] == "Byse"
    assert offer_metadata("1001", "Filemoon", "Deutsch", [])["host"] == "Filemoon"


@pytest.mark.parametrize(
    ("insert", "reason"),
    [
        (
            b"".join(
                b'<meta name="alternative-title" content="Alias %d">' % index
                for index in range(33)
            ),
            "too many Filmo aliases",
        ),
        (b"<h1>Third heading</h1>", "too many Filmo headings"),
        (
            (
                b'<meta name="imdb" content="tt1234567">'
                b'<meta name="imdb" content="tt7654321">'
            ),
            "conflicting Filmo IMDb IDs",
        ),
    ],
)
def test_detail_bounds_repeated_metadata_during_parse(insert, reason) -> None:
    body = fixture("filmo-detail.html").replace(b"</body>", insert + b"</body>")
    with pytest.raises(ContractError, match=reason):
        parse(body, "detail", "/movies/example-film")


def test_detail_rejects_conflicting_duplicate_identity() -> None:
    body = (
        fixture("filmo-detail.html")
        .replace(
            '<span class="provider-row__lang">Español</span>'.encode(),
            b'<span class="provider-row__lang">Japanese Sub / German Dub</span>',
        )
        .replace(b'aria-label="Byse"', b'aria-label="VOE"', 1)
    )

    with pytest.raises(ContractError, match="ambiguous duplicate"):
        parse(body, "detail", "/movies/example-film")


@pytest.mark.parametrize(
    ("old", "new", "reason"),
    [
        (
            b'<span class="provider-row__lang">Japanese Sub / German Dub</span>',
            b"",
            "missing Filmo offer language",
        ),
        (
            b'<span class="provider-row__lang">Japanese Sub / German Dub</span>',
            b'<span class="provider-row__lang">   </span>',
            "missing Filmo offer language",
        ),
        (b' aria-label="VOE"', b"", "missing Filmo offer host"),
        (b' aria-label="VOE"', b' aria-label="  "', "missing Filmo offer host"),
        (
            b' aria-label="VOE"',
            b' aria-label="' + b"X" * 65 + b'"',
            "Filmo label too large",
        ),
    ],
)
def test_detail_rejects_missing_empty_or_oversized_offer_context(
    old: bytes, new: bytes, reason: str
) -> None:
    body = fixture("filmo-detail.html").replace(old, new, 1)

    with pytest.raises(ContractError, match=reason):
        parse(body, "detail", "/movies/example-film")


@pytest.mark.parametrize(
    ("label", "audio", "subtitles", "role"),
    [
        (
            "English / Original mit deutschen Untertiteln",
            ["eng"],
            ["deu"],
            "original",
        ),
        ("German Sub", ["und"], ["deu"], "unknown"),
        ("Japanese + German subtitles", ["jpn"], ["deu"], "unknown"),
        (
            "Japanese with German and English subtitles",
            ["jpn"],
            ["deu", "eng"],
            "unknown",
        ),
        (
            "Japanisch mit deutschen und englischen Untertiteln",
            ["jpn"],
            ["deu", "eng"],
            "unknown",
        ),
        ("Ｅｎｇｌｉｓｈ Dub", ["eng"], None, "dubbed"),
        ("Sub: German, Audio: Japanese", ["jpn"], ["deu"], "unknown"),
        ("English Dub German Sub", ["eng"], ["deu"], "dubbed"),
        ("Korean Audio / German Subtitles", ["kor"], ["deu"], "unknown"),
        ("Unknown Audio / German Sub", ["und"], ["deu"], "unknown"),
        (
            "German Dub + German Sub",
            ["deu"],
            ["deu"],
            "dubbed",
        ),
        ("Deutsch / English", ["deu", "eng"], None, "unknown"),
        ("English und German", ["deu", "eng"], None, "unknown"),
        ("French, Korean, Russian", ["fra", "kor", "rus"], None, "unknown"),
        ("Turkish / Arabic / Portuguese", ["ara", "por", "tur"], None, "unknown"),
        (
            "Chinese / Hindi / Polish / Dutch",
            ["hin", "nld", "pol", "zho"],
            None,
            "unknown",
        ),
        ("Thai", ["und"], None, "unknown"),
    ],
)
def test_mixed_language_labels_separate_subtitles_from_audio(
    label: str, audio: list[str], subtitles: list[str] | None, role: str
) -> None:
    from catalog_core.providers.filmo import _language_facts

    assert _language_facts(label) == (audio, subtitles, role)


def test_offer_anchor_is_stable_across_cosmetic_language_changes() -> None:
    first = offer_metadata("1001", "VOE", "Deutsch / English", ["720p"])
    second = offer_metadata("1001", "voe", "  DEUTSCH   /  ENGLISH ", ["1080p"])
    different_row = offer_metadata("1001", "VOE", "UND", ["720p"])

    assert first["variant_anchor"] == second["variant_anchor"]
    assert first["variant_anchor"] != different_row["variant_anchor"]


def test_offer_metadata_requires_explicit_context_but_keeps_declared_unknown() -> None:
    with pytest.raises(ContractError, match="missing Filmo offer host"):
        offer_metadata("1001", "", "English", [])
    with pytest.raises(ContractError, match="missing Filmo offer language"):
        offer_metadata("1001", "VOE", "", [])

    unknown = offer_metadata("1001", "VOE", "unknown", [])
    assert unknown["language_label"] == "unknown"
    assert unknown["audio_languages"] == ["und"]


def test_conflicting_quality_claims_stay_unknown() -> None:
    offer = offer_metadata("1001", "VOE", "English", ["WEB", "BluRay", "720p", "1080p"])

    assert offer["quality"] == {
        "labels": ["WEB", "BluRay", "720p", "1080p"],
        "source": "unknown",
        "resolution": None,
    }


@pytest.mark.parametrize(
    ("labels", "source", "resolution"),
    [
        (["BluRay 720p"], "bluray", 720),
        (["WEB"], "web", None),
        (["WEB", "DL"], "web", None),
        (["WEB-DL 1080p"], "webdl", 1080),
        (["ＷＥＢ－ＤＬ １０８０ｐ"], "webdl", 1080),
        (["WEB", "000p"], "web", None),
        (["Camera 720p"], "unknown", 720),
        (["720p and 1080p"], "unknown", None),
        (["WEB BluRay 720p"], "unknown", 720),
    ],
)
def test_quality_tokens_require_explicit_source_and_abstain_on_conflicts(
    labels: list[str], source: str, resolution: int | None
) -> None:
    offer = offer_metadata("1001", "VOE", "English", labels)

    assert offer["quality"] == {
        "labels": labels,
        "source": source,
        "resolution": resolution,
    }


def test_unknown_audio_rows_count_distinct_labels_without_dropping_offers() -> None:
    body = b"""<!doctype html><html><body>
      <h1>Example Film</h1><div class="provider-rows">
        <div class="provider-row"><span class="provider-row__lang">German Sub</span>
          <button data-provider-chip data-movie-link-id="1001" aria-label="VOE"></button>
          <button data-provider-chip data-movie-link-id="1002" aria-label="Byse"></button>
        </div>
      </div></body></html>"""
    page = parse(body, "detail", "/movies/example-film")

    assert page.unknown_languages == 1
    assert len(page.offers) == 2
    assert all(offer["audio_languages"] == ["und"] for offer in page.offers)


def test_empty_provider_rows_are_a_parse_gap() -> None:
    empty_providers = b"""<!doctype html><html><body>
      <div id="movie-detail-page"></div><h1>Example Film</h1>
      <div class="provider-rows"></div>
    </body></html>"""
    with pytest.raises(ContractError, match="no complete provider offers"):
        parse(empty_providers, "detail", "/movies/example-film")
    missing_providers = empty_providers.replace(
        b'<div class="provider-rows"></div>', b""
    )

    with pytest.raises(ContractError, match="missing provider rows"):
        parse(missing_providers, "detail", "/movies/example-film")


def test_nested_anchors_do_not_silently_replace_a_poster_card():
    body = (
        b'<div class="movie-poster-grid-card"><a href="/movies/film-one">Film'
        b'<a href="/movies/film-two">Other</a></a></div>'
    )
    with pytest.raises(ContractError, match="nested Filmo anchor"):
        parse(body, "listing", "/movies")


def test_stray_label_text_cannot_disable_release_year_extraction():
    # The stray text follows a date label, so it used to leak into the next
    # <dt> and turn "Release year" into an unrecognized label. A missing year is
    # a silent metadata gap, so the parser must keep the two labels separate.
    body = fixture("filmo-detail.html").replace(
        b'</dt>\n      <dd class="entry-description">',
        b'</dt>JUNK<dt class="entry-title">Release year</dt>'
        b'<dd class="entry-description">',
    )
    page = parse(body, "detail", "/movies/example-film")
    assert page.year == 2022


def test_nested_provider_chip_cannot_drop_the_outer_offer():
    body = fixture("filmo-detail.html").replace(
        b'<span class="provider-chip__metadata-tag">WEB</span>',
        b'<span data-provider-chip data-movie-link-id="1002" aria-label="Byse"></span>',
        1,
    )
    with pytest.raises(ContractError, match="nested Filmo provider chip"):
        parse(body, "detail", "/movies/example-film")
