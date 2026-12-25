"""Targeted collection resumes its real checkpoints, not a fabricated label."""

import asyncio
import json
import sys
from pathlib import Path

import pytest
from catalog_core.providers.transport import Fetch

from catalog_worker import cli
from catalog_worker.collector import Collector
from catalog_worker.state import State


@pytest.mark.skipif(
    sys.platform != "linux", reason="collector child bounds require Linux"
)
def test_two_targeted_passes_preserve_fetched_title(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    title = "/anime/a-url-slug"
    heading = "The Proper Display Title"
    episodes = [title + f"/staffel-1/episode-{n}" for n in range(1, 32)]
    fetched: list[str] = []

    async def fetch(origin: str, path: str, **options) -> Fetch:
        fetched.append(path)
        if path == title:
            html = (
                "<html><body><h1>"
                + heading
                + "</h1>"
                + "".join(f'<a href="{episode}">Episode</a>' for episode in episodes)
                + "</body></html>"
            )
        else:
            assert path in episodes
            html = '<html><body><h1>Episode</h1><div class="hosterSiteVideo"><li data-lang-key="1" data-link-target="/redirect/not-fetched"></li></div></body></html>'
        return Fetch("ok", html.encode())

    monkeypatch.setattr(
        cli, "Collector", lambda config, state: Collector(config, state, fetcher=fetch)
    )
    config = tmp_path / "worker.json"
    config.write_text(
        json.dumps(
            {
                "providers": {"aniworld.to": "https://fixture.invalid"},
                "canonical_sources": {"tv": "off", "movie": "off"},
                "state_dir": str(tmp_path / "state"),
                "output_dir": str(tmp_path / "read"),
                "source_id": "resume-test",
            }
        )
    )
    filename = tmp_path / "state" / "aniworld.to.sqlite"
    asyncio.run(cli.collect_title(config, "/anime/stream/a-url-slug"))
    state = State(filename, "aniworld.to")
    try:
        assert (
            state.db.execute("SELECT display_title FROM title").fetchone()[0] == heading
        )
        before = [
            tuple(row)
            for row in state.db.execute(
                "SELECT release_id,first_seen_at FROM release ORDER BY release_id"
            )
        ]
        assert len(before) == 29
        assert (
            state.db.execute(
                "SELECT count(*) FROM work WHERE checked_at IS NULL"
            ).fetchone()[0]
            == 2
        )
    finally:
        state.close()

    asyncio.run(cli.collect_title(config, title))
    state = State(filename, "aniworld.to")
    try:
        assert (
            state.db.execute("SELECT display_title FROM title").fetchone()[0] == heading
        )
        after = dict(state.db.execute("SELECT release_id,first_seen_at FROM release"))
        assert len(after) == 31 and all(after[key] == seen for key, seen in before)
        assert (
            state.db.execute(
                "SELECT count(*) FROM work WHERE checked_at IS NULL"
            ).fetchone()[0]
            == 0
        )
        assert fetched.count(title) == 1
        assert len(fetched) == 32
    finally:
        state.close()


def test_redesigned_listing_preserves_legacy_mappings_and_first_seen(
    tmp_path: Path,
) -> None:
    from catalog_core import identity
    from catalog_core.providers.aniworld import parse
    from catalog_core.providers.aniworld_paths import fetch_path

    provider = "aniworld.to"
    title = "/anime/stream/example"
    film = title + "/filme/film-2"
    tid = identity.title_id(provider, title)
    eid = identity.entity_id(provider, film)
    rid = identity.release_id(provider, eid, "de-dub")
    mid = identity.mapping_id(provider, tid, "tvdb", "123")
    state = State(tmp_path / "worker.sqlite", provider)
    try:
        # Seed the ledger as a pre-redesign worker would have observed it.
        old = parse(
            b'<html><body><a href="/anime/stream/example">Example</a></body></html>',
            "listing",
        )
        state.listing(old, 100)
        details = parse(
            b'<html><body><a href="/anime/stream/example/filme/film-2">Movie</a></body></html>',
            "detail",
            title,
        )
        state.detail(state.claim_title(tid, 100), details, 100)
        work = state.claim_title(tid, 100)
        assert work["path"] == film
        page = parse(
            b'<html><body><h1>Movie</h1><div class="hosterSiteVideo"><li data-lang-key="1" data-link-target="/redirect/1"></li></div></body></html>',
            "detail",
            film,
        )
        state.detail(work, page, 100)
        with state.db:
            state.db.execute(
                "INSERT INTO canonical_title VALUES(?,?,?,?,?,?,?)",
                (mid, tid, "tvdb", "123", "test", "reviewed", 100),
            )
            state.db.execute(
                "INSERT INTO canonical_episode VALUES(?,?,?,?,?,?,?)",
                (mid, eid, 0, 2, None, "reviewed", 100),
            )

        current = parse(
            b'<html><body><a href="/anime/example">Example</a></body></html>', "listing"
        )
        state.listing(current, 200)
        assert current.links[0].path == title
        assert fetch_path(film) == "/anime/example/staffel-0/episode-2"
        page = parse(
            b'<html><body><h1>Movie</h1><button data-provider-name="VOE" data-play-url="/r?t=temporary" data-language-id="1" data-language-label="Deutsch \xc2\xb7 Synchron"></button></body></html>',
            "detail",
            film,
        )
        state.detail(work, page, 200)
        assert state.db.execute("SELECT COUNT(*) FROM title").fetchone()[0] == 1
        assert [
            tuple(row)
            for row in state.db.execute("SELECT release_id, first_seen_at FROM release")
        ] == [(rid, 100)]
        assert (
            state.db.execute(
                "SELECT entity_id FROM canonical_episode WHERE mapping_id=?", (mid,)
            ).fetchone()[0]
            == eid
        )
    finally:
        state.close()
