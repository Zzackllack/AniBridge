"""Reduce recorded fixture observations into cold, retry and warm samples."""

import json
import os
import time
from datetime import datetime

ALL_CASES = ("tv_example", "tv_known", "tv_mapped", "movie")
CASE_SLUGS = {
    "example-show": "tv_example",
    "known-show": "tv_known",
    "mapped-show": "tv_mapped",
    "fixture-movie": "movie",
}
LISTING_PATHS = {"/animes", "/serien", "/movies"}
TVDB_CASES = {
    "123": "tv_example",
    "124": "tv_known",
    "125": "tv_mapped",
}


def parse_fixture_events(logs: str) -> list[dict]:
    events = []
    for line in logs.splitlines():
        if "HOUSEHOLD_FIXTURE_EVENT " not in line:
            continue
        try:
            events.append(json.loads(line.split("HOUSEHOLD_FIXTURE_EVENT ", 1)[1]))
        except ValueError:
            continue
    return events


def _tvdb_descriptor_case(path: str) -> str | None:
    parts = [part for part in path.split("/") if part]
    if "tvdb" not in parts or "shows" not in parts:
        return None
    index = parts.index("shows")
    # Skyhook v2: /v2/tvdb/shows/{lang}/{id}/official
    # Skyhook v1: /v1/tvdb/shows/{lang}/{id}
    if index + 2 >= len(parts):
        return None
    return TVDB_CASES.get(parts[index + 2])


def _event_case(event: dict) -> str | None:
    path = str(event.get("path", ""))
    for slug, case in CASE_SLUGS.items():
        if slug in path:
            return case
    if event.get("kind") == "canonical":
        tvdb_case = _tvdb_descriptor_case(path)
        if tvdb_case:
            return tvdb_case
        text = json.dumps(event.get("query", {})) + " " + path
        for needle, case in (
            ("tt9900002", "tv_example"),
            ("990002", "tv_example"),
            ("tt9900003", "tv_known"),
            ("990003", "tv_known"),
            ("tt9900004", "tv_mapped"),
            ("990004", "tv_mapped"),
            ("tt9900001", "movie"),
            ("990001", "movie"),
        ):
            if needle in text:
                return case
        if "Example Show" in text:
            return "tv_example"
        if "Known Show" in text:
            return "tv_known"
        if "Mapped Show" in text:
            return "tv_mapped"
        if "Fixture Movie" in text:
            return "movie"
    return None


def _event_category(event: dict) -> str:
    path = str(event.get("path", ""))
    if event.get("kind") == "canonical":
        if path.startswith("/v2/tvdb/search") or path.startswith("/v1/search"):
            return "canonical_search"
        if "shows/" in path:
            return "canonical_descriptor"
        if path.startswith("/v1/movie"):
            return "canonical_movie"
        return "canonical_other"
    if path in LISTING_PATHS:
        return "listing"
    if path == "/neue-episoden":
        return "signal_poll"
    if path.startswith("/movies/"):
        return "movie_detail"
    parts = [part for part in path.split("/") if part]
    if len(parts) == 2:
        return "title"
    if len(parts) == 3:
        return "season"
    if len(parts) >= 4:
        return "episode"
    return "provider_other"


def _timestamp(value: str) -> float | None:
    try:
        return datetime.fromisoformat(value).timestamp()
    except (TypeError, ValueError):
        return None


def _succeeded(event: dict) -> bool:
    return event.get("outcome", "ok") == "ok"


def summarize_events(events: list[dict], start: float) -> dict:
    events = [
        event
        for event in events
        if not str(event.get("kind", "")).endswith("_start")
    ]
    by_kind: dict[str, int] = {}
    by_provider: dict[str, int] = {}
    by_category: dict[str, int] = {}
    by_case: dict[str, int] = {}
    for event in events:
        kind = str(event.get("kind", "unknown"))
        provider = str(event.get("provider", "unknown"))
        category = _event_category(event)
        by_kind[kind] = by_kind.get(kind, 0) + 1
        by_provider[provider] = by_provider.get(provider, 0) + 1
        by_category[category] = by_category.get(category, 0) + 1
        case = _event_case(event)
        if case:
            by_case[case] = by_case.get(case, 0) + 1
    return {
        "by_kind": by_kind,
        "by_provider": by_provider,
        "by_category": by_category,
        "by_case": by_case,
        "provider_requests": sum(1 for e in events if e.get("kind") == "provider"),
        "canonical_requests": sum(1 for e in events if e.get("kind") == "canonical"),
    }


def phase_summary(events: list[dict], start: float, snapshot: dict) -> dict:
    provider_events = [
        event
        for event in events
        if event.get("kind") == "provider" and _succeeded(event)
    ]
    listing_events = [
        event for event in provider_events if event.get("path") in LISTING_PATHS
    ]
    listing_times = [event["at"] - start for event in listing_events]
    title_times = [
        event["at"] - start
        for event in provider_events
        if _event_category(event) == "title"
    ]
    season_times = [
        event["at"] - start
        for event in provider_events
        if _event_category(event) == "season"
    ]
    episode_times = [
        event["at"] - start
        for event in provider_events
        if _event_category(event) == "episode"
    ]
    movie_times = [
        event["at"] - start
        for event in provider_events
        if _event_category(event) == "movie_detail"
    ]
    canonical_times = [
        event["at"] - start
        for event in events
        if event.get("kind") == "canonical" and _succeeded(event)
    ]
    publication_events = []
    seen_publications = set()
    for row in snapshot.get("worker_events", []):
        if row.get("stage") == "publication" and row.get("outcome") == "ok":
            stamp = _timestamp(row.get("timestamp"))
            if stamp is not None:
                key = (row.get("provider"), round(stamp, 3))
                if key in seen_publications:
                    continue
                seen_publications.add(key)
                publication_events.append(
                    {
                        "provider": row.get("provider"),
                        "at": stamp,
                        "relative_s": stamp - start,
                    }
                )
    publication_events.sort(key=lambda row: row["at"])
    mappings = []
    for provider, state in snapshot.get("providers", {}).items():
        for mapping in state.get("mappings", []):
            checked = mapping.get("checked_at")
            mappings.append(
                {
                    "provider": provider,
                    "namespace": mapping.get("namespace"),
                    "external_id": mapping.get("external_id"),
                    "checked_at": checked,
                    "relative_s": checked - start
                    if isinstance(checked, (int, float))
                    else None,
                }
            )
    return {
        "first_inventory_s": min(listing_times) if listing_times else None,
        "first_title_detail_s": min(title_times) if title_times else None,
        "first_season_s": min(season_times) if season_times else None,
        "first_episode_s": min(episode_times) if episode_times else None,
        "first_movie_detail_s": min(movie_times) if movie_times else None,
        "first_canonical_request_s": min(canonical_times) if canonical_times else None,
        "first_publication_s": publication_events[0]["relative_s"]
        if publication_events
        else None,
        "publication_events": publication_events,
        "mappings": sorted(
            mappings,
            key=lambda row: (row["relative_s"] is None, row["relative_s"] or 0),
        ),
        "listing_completion_s": _listing_completion(listing_events, start),
    }


def _listing_completion(events: list[dict], start: float) -> dict[str, float]:
    completion: dict[str, float] = {}
    for event in sorted(events, key=lambda row: row.get("at", 0)):
        key = f"{event.get('provider')}:{event.get('path')}"
        completion.setdefault(key, event["at"] - start)
    return completion


def memory_extended(
    streams: list,
    roles: list[str],
    start: float,
    ready: float,
    warm_start: float,
    idle_start: float,
    end: float,
    timeline: dict,
) -> tuple[dict, dict, dict]:
    buckets: dict[int, dict[int, tuple[int, bool]]] = {}
    for index, stream in enumerate(streams):
        fd = stream.fileno()
        snapshot = os.pread(fd, os.fstat(fd).st_size, 0)
        for line in snapshot.split(b"\n")[:-1]:
            at, used, publishing = json.loads(line)
            bucket = buckets.setdefault(int(at * 10), {})
            previous = bucket.get(index, (0, False))
            bucket[index] = (max(used, previous[0]), publishing or previous[1])
    peaks: dict[str, int] = {}
    role_peaks: dict[str, dict[str, int]] = {}
    ranges = {
        "startup": (start, ready),
        "initial_indexing": (ready, timeline.get("initial_settled_at") or ready),
        "known_detail": (
            timeline.get("tv_known_request_started") or ready,
            timeline.get("tv_known_settled_at") or ready,
        ),
        "mapped_offers": (
            timeline.get("tv_mapped_request_started") or ready,
            timeline.get("tv_mapped_settled_at") or ready,
        ),
        "warm": (warm_start, idle_start),
        "idle": (idle_start + 1, end),
    }
    detailed: dict[str, int] = {}
    for stamp, readings in sorted(buckets.items()):
        if len(readings) != len(streams):
            continue
        at = stamp / 10
        if any(active for _, active in readings.values()):
            phase = "publication"
        elif at >= idle_start + 1:
            phase = "idle"
        elif at >= warm_start:
            phase = "normal"
        elif at < warm_start:
            phase = "startup_indexing"
        else:
            phase = None
        total = sum(size for size, _ in readings.values())
        if phase:
            peaks[phase] = max(peaks.get(phase, 0), total)
            for index, role in enumerate(roles):
                size = readings[index][0]
                role_peaks.setdefault(role, {})
                role_peaks[role][phase] = max(role_peaks[role].get(phase, 0), size)
        for label, (low, high) in ranges.items():
            if low <= at < high:
                detailed[label] = max(detailed.get(label, 0), total)
    if not {"idle", "startup_indexing"} <= peaks.keys():
        raise RuntimeError("missing whole-project cgroup samples")
    return peaks, detailed, role_peaks


def _timestamp_value(value: object) -> float | None:
    return value if isinstance(value, (int, float)) else None


def case_summary(
    case_data: dict, start: float, events: list, event_summary: dict
) -> tuple[dict, dict]:
    cases = {}
    for case in ALL_CASES:
        attempts = case_data[case]["attempts"]
        cold = [attempt for attempt in attempts if attempt.get("phase") != "warm"]
        warm_attempt = next(
            (attempt for attempt in attempts if attempt.get("phase") == "warm"),
            None,
        )
        initial = cold[0] if cold else None
        complete_attempt = next(
            (attempt for attempt in cold if attempt.get("complete")), None
        )
        first_correct_attempt = next(
            (attempt for attempt in cold if attempt.get("correct")), None
        )
        settled_signature = (
            complete_attempt.get("signature") if complete_attempt else None
        )
        initial_started = _timestamp_value(initial.get("started") if initial else None)
        first_correct_ended = _timestamp_value(
            first_correct_attempt.get("ended") if first_correct_attempt else None
        )
        complete_ended = _timestamp_value(
            complete_attempt.get("ended") if complete_attempt else None
        )
        warm_matches = bool(
            warm_attempt
            and complete_attempt
            and warm_attempt.get("complete")
            and warm_attempt.get("signature") == settled_signature
        )
        cases[case] = {
            "params": None,
            "original_attempt": initial,
            "attempts": attempts,
            "same_request_correct": bool(initial and initial.get("correct")),
            "same_request_complete": bool(initial and initial.get("complete")),
            "settled": complete_attempt is not None,
            "first_correct_from_request_s": (
                first_correct_ended - initial_started
                if first_correct_ended is not None and initial_started is not None
                else None
            ),
            "first_correct_from_start_s": (
                first_correct_ended - start if first_correct_ended is not None else None
            ),
            "settled_from_request_s": (
                complete_ended - initial_started
                if complete_ended is not None and initial_started is not None
                else None
            ),
            "settled_from_start_s": (
                complete_ended - start if complete_ended is not None else None
            ),
            "settled_signature": settled_signature,
            "warm": warm_attempt,
            "warm_matches_settled": warm_matches,
            "warm_seconds": warm_attempt.get("seconds") if warm_attempt else None,
            "attempts_total": len(cold),
            "attempts_miss": sum(1 for a in cold if not a.get("correct")),
            "attempts_incomplete": sum(1 for a in cold if not a.get("complete")),
        }

    all_cold_attempts = [
        attempt
        for case in ALL_CASES
        for attempt in case_data[case]["attempts"]
        if attempt.get("phase") != "warm"
    ]
    originals = [
        case_data[case]["attempts"][0]
        for case in ALL_CASES
        if case_data[case]["attempts"]
    ]
    settled_cases = [case for case in ALL_CASES if cases[case]["settled"]]
    original_correct = sum(1 for attempt in originals if attempt.get("correct"))
    original_complete = sum(1 for attempt in originals if attempt.get("complete"))
    total_upstream = len(events)
    provider_count = event_summary["provider_requests"]
    canonical_count = event_summary["canonical_requests"]
    settled_count = len(settled_cases)
    costs = {
        "provider_requests": provider_count,
        "canonical_requests": canonical_count,
        "total_upstream_requests": total_upstream,
        "scenario_cases_attempted": len(ALL_CASES),
        "cases_settled": settled_count,
        "original_requests": len(originals),
        "original_correct": original_correct,
        "original_complete": original_complete,
        "original_misses": len(originals) - original_correct,
        "attempts_total": len(all_cold_attempts),
        "attempts_miss": sum(
            1 for attempt in all_cold_attempts if not attempt.get("correct")
        ),
        "attempts_incomplete": sum(
            1 for attempt in all_cold_attempts if not attempt.get("complete")
        ),
        "upstream_requests_per_scenario_attempt": (
            total_upstream / len(ALL_CASES) if ALL_CASES else None
        ),
        "upstream_requests_per_settled_match": (
            total_upstream / settled_count if settled_count else None
        ),
        "provider_requests_per_settled_match": (
            provider_count / settled_count if settled_count else None
        ),
        "canonical_requests_per_settled_match": (
            canonical_count / settled_count if settled_count else None
        ),
    }
    return cases, costs


def queue_summary(demand: dict, start: float) -> dict:
    demand_jobs = demand.get("jobs", [])
    now = demand.get("now", time.time())
    queue_ages = []
    for job in demand_jobs:
        created = job.get("created_at")
        finished = job.get("finished_at")
        age = (
            (finished - created)
            if isinstance(created, (int, float)) and isinstance(finished, (int, float))
            else (now - created if isinstance(created, (int, float)) else None)
        )
        queue_ages.append(
            {
                "provider": job.get("provider"),
                "mode": job.get("mode"),
                "status": job.get("status"),
                "created_at": created,
                "finished_at": finished,
                "age_s": age,
                "relative_created_s": created - start
                if isinstance(created, (int, float))
                else None,
                "relative_finished_s": finished - start
                if isinstance(finished, (int, float))
                else None,
            }
        )
    return {
        "now": now,
        "jobs": queue_ages,
        "max_age_s": max(
            (row["age_s"] for row in queue_ages if row["age_s"] is not None),
            default=None,
        ),
    }
