"""Generated structures for AniWorld's current recent table and legacy markup."""

import pytest

from catalog_core.providers.recent import parse, signal_path


def table_body(rows):
    return (
        '<html><body><table class="table new-episodes-table"><thead>'
        "<tr><th>Datum</th><th>Anime</th></tr></thead><tbody>"
        + rows
        + '<tr class="new-episodes-empty" hidden><td>Keine Episoden</td></tr>'
        "</tbody></table></body></html>"
    ).encode()


def table_row(
    path="/anime/example/staffel-1/episode-2",
    label="Deutsch · Synchron",
    kind="dub",
    name="Example",
):
    return (
        f'<tr data-kind="{kind}"><td><span>25.12.2026 13:08</span></td>'
        f'<td><a href="{path}" class="fw-medium">{name}</a></td>'
        '<td><span class="track-lang-compact" role="group" '
        f'aria-label="{label}">'
        '<span class="track-lang-compact__block">'
        f'<span class="track-lang-compact__name">{label.split(" · ")[0]}</span>'
        "</span></span></td></tr>"
    )


def legacy_body(row):
    return (
        f'<html><body><div class="newEpisodeList">{row}</div></body></html>'
    ).encode()


def test_current_aniworld_table_canonicalizes_paths_and_extracts_languages():
    rows = (
        table_row(label="Deutsch · Synchron", kind="dub")
        + table_row(label="Deutsch · Untertitel", kind="sub")
        + table_row(label="Englisch · Untertitel", kind="sub")
        + table_row(label="Deutsch · Synchron", kind="dub")
    )
    window = parse(table_body(rows), "aniworld.to", "https://aniworld.to")
    stored = "/anime/stream/example/staffel-1/episode-2"
    assert [(entry.path, entry.title, entry.language) for entry in window.entries] == [
        (stored, "Example", "de-dub"),
        (stored, "Example", "de-sub"),
        (stored, "Example", "en-sub"),
    ]
    assert window.unknown_languages == 0 and not window.pagination


@pytest.mark.parametrize(
    ("current", "stored"),
    [
        ("/anime/example/staffel-0/episode-3", "/anime/stream/example/filme/film-3"),
        ("/anime/example/filme/film-2", "/anime/stream/example/filme/film-2"),
        ("/anime/stream/example/filme/film-1", "/anime/stream/example/filme/film-1"),
    ],
)
def test_current_aniworld_films_and_legacy_paths_keep_stored_identity(current, stored):
    window = parse(
        table_body(table_row(path=current)),
        "aniworld.to",
        "https://aniworld.to",
    )
    assert window.entries[0].path == stored


@pytest.mark.parametrize(
    ("flag", "language"), [("german", "de-dub"), ("english", "en-dub")]
)
def test_legacy_aniworld_list_recognizes_dub_flags(flag, language):
    row = (
        '<div class="row"><a href="/anime/example/staffel-1/episode-2">'
        "<strong>Example</strong></a>"
        f'<img data-src="/public/img/{flag}.svg"></div>'
    )
    window = parse(legacy_body(row), "aniworld.to", "https://aniworld.to")
    assert window.entries[0].path == "/anime/stream/example/staffel-1/episode-2"
    assert window.entries[0].language == language


def test_current_aniworld_unknown_table_language_is_a_gap():
    rows = (
        '<tr data-kind="sub"><td><a href="/anime/example/staffel-1/episode-2">'
        "Example</a></td><td>"
        '<span class="track-lang-compact" aria-label="Deutsch · Synchron"></span>'
        '<span class="track-lang-compact" aria-label="Französisch · Synchron"></span>'
        "</td></tr>"
    )
    window = parse(table_body(rows), "aniworld.to", "https://aniworld.to")
    assert window.unknown_languages == 1
    assert {entry.language for entry in window.entries} == {"de-dub"}

    missing = table_row(label="", kind="sub")
    window = parse(table_body(missing), "aniworld.to", "https://aniworld.to")
    assert window.unknown_languages == 1
    assert window.entries[0].language is None and window.entries[0].path.endswith(
        "/episode-2"
    )


@pytest.mark.parametrize(
    "href",
    [
        "https://evil.invalid/anime/example/staffel-1/episode-2",
        "/anime/example/staffel-1/episode-2?page=2",
        "/anime/example/staffel-1/episode-2#fragment",
    ],
)
def test_current_aniworld_table_rejects_foreign_or_parameterized_episode_links(href):
    with pytest.raises(ValueError, match="foreign recent episode"):
        parse(
            table_body(table_row(path=href)),
            "aniworld.to",
            "https://aniworld.to",
        )


def test_signal_paths_stay_provider_scoped():
    assert signal_path("aniworld.to") == "/neue-episoden"
    assert signal_path("s.to") == "/neue-episoden"
    assert signal_path("megakino") is None
    with pytest.raises(ValueError, match="unsupported recent signal"):
        parse(b"<html><body></body></html>", "megakino", "https://megakino.example")
