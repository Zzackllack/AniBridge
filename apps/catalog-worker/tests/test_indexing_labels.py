"""Evaluate independently frozen synthetic held-out mapping labels.

The fixture is a byte-for-byte copy of the labels frozen before matcher source
inspection. Expected outcomes must not be edited to make matchers pass; wrong
acceptances are reported as failures for production correction.
"""

import asyncio
import hashlib
import json
import tempfile
from collections import Counter
from pathlib import Path

import pytest
from catalog_core.identity import mapping_id

from catalog_worker import canonical_cache
from catalog_worker.aniworld import Link, Page
from catalog_worker.mapping import CanonicalEpisode, CanonicalTitle, match_title
from catalog_worker.movie_canonical import lookup as movie_lookup
from catalog_worker.state import State

NOW = 1800000000
LABELS_SHA256 = "492677ae108db60c9ea4cb650eed1981662194609be87c82123c4a9563675b3e"
FIXTURE = (
    Path(__file__).parent / "fixtures" / "indexing_labels" / "heldout-labels-v1.json"
)
CASES = json.loads(FIXTURE.read_text())["cases"]
# Provider air dates and absolute numbers are not present in the ledger.
# A translated parent name alone cannot establish an episode translation.
EXPECTED_MISSES = {"T09_tv_multilingual_alias_resolved"}


def test_heldout_fixture_keeps_frozen_digest():
    assert hashlib.sha256(FIXTURE.read_bytes()).hexdigest() == LABELS_SHA256
    assert len(CASES) == 21


def _request_names(case):
    request = case["request"]
    return tuple(dict.fromkeys([request["title"], *request.get("aliases", [])]))


def _entry_kind(entry):
    return {"tv": "series", "movie": "movie", "collection": "collection"}[entry["kind"]]


def _provider_candidates(case):
    entries = case["provider_evidence"]["entries"]
    namespace = "tvdb" if case["media"] == "tv" else "tmdb-movie"
    candidates = tuple(
        CanonicalTitle(
            namespace,
            str(index + 1),
            tuple(dict.fromkeys([entry["title"], *entry.get("aliases", [])])),
            entry.get("year"),
            _entry_kind(entry),
        )
        for index, entry in enumerate(entries)
    )
    return entries, candidates


def _resolve_provider_entry(case):
    """Use production title matching to bind the request to one provider entry."""
    entries, candidates = _provider_candidates(case)
    kind = "series" if case["media"] == "tv" else "movie"
    matched = match_title(
        _request_names(case), case["request"]["year"], kind, candidates
    )
    if matched is None:
        return None
    candidate, _evidence = matched
    return entries[int(candidate.external_id) - 1]


def _seed_provider_episode(state, tid, base, season, number, name):
    path = f"{base}/staffel-{season}/episode-{number}"
    with state.db:
        state.db.execute(
            "INSERT OR IGNORE INTO work(path,title_id,kind,due) VALUES(?,?,'episode',?)",
            (path, tid, NOW),
        )
    work = dict(state.db.execute("SELECT * FROM work WHERE path=?", (path,)).fetchone())
    state.detail(
        work,
        Page((), ("de-sub",), 0, None, episode_title=name, episode_aliases=()),
        NOW,
    )


def _seed_canonical_aliases(state, tid, tvdb, entry):
    by_native = {}
    for season_key, episodes in entry.get("seasons", {}).items():
        for details in episodes.values():
            alias = details.get("canonical_alias")
            if alias:
                by_native.setdefault(int(season_key), set()).add(int(alias["season"]))
    with state.db:
        for native, seasons in sorted(by_native.items()):
            if len(seasons) != 1:
                continue
            state.db.execute(
                "INSERT OR REPLACE INTO season_correspondence VALUES(?,?,?,?,?,?)",
                (tid, "tvdb", tvdb, native, next(iter(seasons)), "reviewed"),
            )


def _seed_unavailable_season(state, tid, base, season):
    path = f"{base}/staffel-{season}"
    with state.db:
        state.db.execute(
            "INSERT OR IGNORE INTO work(path,title_id,kind,due) VALUES(?,?,'season',?)",
            (path, tid, NOW),
        )
    work = dict(state.db.execute("SELECT * FROM work WHERE path=?", (path,)).fetchone())
    state.detail(work, Page((), (), 0, None, availability="unavailable"), NOW)
    assert (
        state.db.execute(
            "SELECT detail_status FROM title WHERE title_id=?", (tid,)
        ).fetchone()[0]
        == "partial"
    )


def _episode_target(case, entry, tmp_path):
    """Run provider episode evidence through production canonical correspondence."""
    state = State(tmp_path / "state.sqlite", "aniworld.to")
    try:
        base = "/anime/stream/" + case["id"].lower().replace("_", "-")
        tid = state.discover(Link(base, entry["title"]), NOW)
        request = case["request"]
        tvdb = str(request["tvdb_id"])
        with state.db:
            state.db.execute(
                "UPDATE title SET year=? WHERE title_id=?", (entry.get("year"), tid)
            )
            state.db.execute("INSERT INTO mapping_input(title_id) VALUES(?)", (tid,))
            state.db.execute(
                "INSERT INTO canonical_title VALUES(?,?,?,?,?,?,?)",
                (
                    mapping_id("aniworld.to", tid, "tvdb", tvdb),
                    tid,
                    "tvdb",
                    tvdb,
                    "skyhook-v1",
                    "reviewed",
                    NOW,
                ),
            )
        _seed_canonical_aliases(state, tid, tvdb, entry)
        if entry.get("evidence_status") == "season_unavailable":
            _seed_unavailable_season(state, tid, base, request["season"])
        for season_key, episodes in sorted(entry.get("seasons", {}).items()):
            for number_key, details in sorted(episodes.items()):
                _seed_provider_episode(
                    state,
                    tid,
                    base,
                    int(season_key),
                    int(number_key),
                    details["title"],
                )
        canonical = CanonicalEpisode(
            request["season"], request["episode"], request["episode_title"]
        )
        with state.db:
            canonical_cache.store(state, tid, "labels", "labels-v1", NOW, [canonical])
            canonical_cache.apply(state, tid, NOW)
        mapped = state.db.execute(
            "SELECT e.native_season,e.native_episode "
            "FROM canonical_episode ce JOIN entity e USING(entity_id) "
            "JOIN canonical_title ct USING(mapping_id) WHERE ct.title_id=? "
            "ORDER BY e.native_season,e.native_episode",
            (tid,),
        ).fetchall()
    finally:
        state.close()
    if not mapped:
        return None
    if len(mapped) != 1:
        return {
            "title": entry["title"],
            "year": entry.get("year"),
            "ambiguous_provider_coordinates": [
                [int(season), int(episode)] for season, episode in mapped
            ],
        }
    return {
        "title": entry["title"],
        "year": entry.get("year"),
        "season": int(mapped[0][0]),
        "episode": int(mapped[0][1]),
    }


def _movie_target(case):
    """Run the request through production TMDb title/year lookup validation."""
    entries = case["provider_evidence"]["entries"]
    items = [
        {
            "id": index + 1,
            "title": entry["title"],
            "original_title": entry["title"],
            "release_date": (
                f"{entry['year']}-01-01" if entry.get("year") is not None else ""
            ),
        }
        for index, entry in enumerate(entries)
    ]
    by_id = {item["id"]: item for item in items}
    pagination = case["provider_evidence"].get("pagination") or {}
    total_pages = pagination.get("total_pages", 1)

    async def request(path, params=None, **kwargs):
        if path == "/3/search/movie":
            return {"total_pages": total_pages, "results": items}
        if path.startswith("/3/movie/"):
            return by_id[int(path.rsplit("/", 1)[1])]
        raise AssertionError(f"unexpected movie request {path}")

    try:
        matched, _details = asyncio.run(
            movie_lookup(
                request,
                {"explicit_imdb": None, "year": case["request"]["year"]},
                _request_names(case),
                "fixture-token",
            )
        )
    except ValueError as exc:
        if "incomplete" in str(exc):
            return None
        raise
    if matched is None:
        return None
    entry = entries[int(matched[0].external_id) - 1]
    return {"title": entry["title"], "year": entry.get("year")}


def _actual_target(case, tmp_path):
    entry = _resolve_provider_entry(case)
    if entry is None:
        return None
    if case["media"] == "tv":
        return _episode_target(case, entry, tmp_path)
    return _movie_target(case)


def _classify(case, actual):
    expected = case["expected"]
    if actual is None:
        if expected["outcome"] == "abstain":
            return "correct_abstention"
        return "abstention"
    if expected["outcome"] == "match" and actual == expected["target"]:
        return "correct_match"
    return "wrong_acceptance"


@pytest.mark.parametrize("case", CASES, ids=lambda case: case["id"])
def test_heldout_label(case, tmp_path):
    actual = _actual_target(case, tmp_path)
    classification = _classify(case, actual)
    if case["id"] in EXPECTED_MISSES:
        assert classification == "abstention"
    elif case["expected"]["outcome"] == "match":
        assert actual == case["expected"]["target"], (
            f"{classification}: expected {case['expected']['target']}, got {actual}"
        )
    else:
        assert actual is None, f"wrong_acceptance: expected abstention, got {actual}"


def test_heldout_result_counts():
    results = []
    for case in CASES:
        with tempfile.TemporaryDirectory() as directory:
            actual = _actual_target(case, Path(directory))
        results.append(
            {
                "id": case["id"],
                "expected": case["expected"]["outcome"],
                "actual": actual if actual is not None else "abstain",
                "classification": _classify(case, actual),
            }
        )
    raw = Counter(result["classification"] for result in results)
    summary = {
        "total": len(results),
        "correct": raw["correct_match"] + raw["correct_abstention"],
        "correct_match": raw["correct_match"],
        "correct_abstention": raw["correct_abstention"],
        "wrong_acceptance": raw["wrong_acceptance"],
        "abstention": raw["abstention"],
        "wrong_acceptance_ids": [
            result["id"]
            for result in results
            if result["classification"] == "wrong_acceptance"
        ],
        "abstention_ids": [
            result["id"]
            for result in results
            if result["classification"] == "abstention"
        ],
    }
    assert summary["correct_match"] == 9, summary
    assert summary["correct_abstention"] == 11, summary
    assert summary["wrong_acceptance"] == 0
    assert set(summary["abstention_ids"]) == EXPECTED_MISSES
