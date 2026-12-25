import pytest

from catalog_core.providers.adapters import listing_path
from catalog_core.providers.aniworld_paths import canonical_path, fetch_path
from catalog_core.providers.transport import _provider_query


@pytest.mark.parametrize(
    ("current", "anchor"),
    [
        ("/anime/example", "/anime/stream/example"),
        ("/anime/example/staffel-1", "/anime/stream/example/staffel-1"),
        (
            "/anime/example/staffel-1/episode-2",
            "/anime/stream/example/staffel-1/episode-2",
        ),
        ("/anime/example/staffel-0", "/anime/stream/example/filme"),
        ("/anime/example/staffel-0/episode-3", "/anime/stream/example/filme/film-3"),
        ("/neue-episoden", "/neue-episoden"),
        ("/serie/example", "/serie/example"),
    ],
)
def test_current_and_stored_paths_round_trip(current, anchor):
    assert canonical_path(current) == canonical_path(anchor) == anchor
    assert fetch_path(anchor) == fetch_path(current) == current


def test_new_and_resumed_listings_use_only_the_alphabetical_query():
    assert (
        fetch_path("/animes-alphabet")
        == listing_path("aniworld.to")
        == "/animes?by=alpha"
    )
    assert _provider_query("/animes", {"by": "alpha"})
    assert not _provider_query("/animes", {"by": "alpha", "other": "1"})
    assert not _provider_query("/animes", {"by": "unknown"})
