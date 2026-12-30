"""Driver for isolated cold AIO acceptance with real Sonarr/Radarr/Prowlarr.

Run inside the disposable tester service. It exclusively reads generated client
configuration and the AIO private credentials; AniBridge never mounts either
client's config or library. Existing query_pilot acceptance helpers are reused
read-only from /query-pilot-acceptance.
"""

from __future__ import annotations

import argparse
import json
import traceback
from pathlib import Path

import httpx
from first_use import first_use_main
from movie import movie_main
from restart import verify_restart
from results import finish, start_result
from searches import fixture_events, target_state
from session import STATE
from tv import tv_main


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument(
        "--scenario", required=True, choices=("tv", "movie", "first-use")
    )
    parser.add_argument("--verify-restart", action="store_true")
    args = parser.parse_args()
    try:
        if args.verify_restart:
            verify_restart(args.scenario)
            return
        result = start_result(args.scenario)
        {
            "tv": tv_main,
            "movie": movie_main,
            "first-use": first_use_main,
        }[args.scenario](result)
        finish(result)
    except Exception as error:  # noqa: BLE001 -- keep credentials/URLs out of output
        frames = [
            frame
            for frame in traceback.extract_tb(error.__traceback__)
            if Path(frame.filename).parent == Path(__file__).parent
        ]
        failed = {
            "outcome": "failed",
            "scenario": args.scenario,
            "error_class": type(error).__name__,
            "line": frames[-1].lineno if frames else None,
            "runner_frames": [
                f"{Path(frame.filename).name}:{frame.lineno}" for frame in frames
            ],
        }
        if isinstance(error, httpx.HTTPStatusError):
            failed["http_status"] = error.response.status_code
        try:
            failed["fixture_events_tail"] = fixture_events()[-12:]
            failed["target_state"] = {
                "aniworld.to": target_state(
                    "aniworld.to", "/anime/stream/generated-client-fixture"
                )
                if (STATE / "aniworld.to.sqlite").is_file()
                else None,
                "filmo.to": target_state("filmo.to", "/movies/generated-client-fixture")
                if (STATE / "filmo.to.sqlite").is_file()
                else None,
            }
        except Exception as debug_error:  # noqa: BLE001 -- diagnostics are best effort
            failed["diagnostics_error"] = type(debug_error).__name__
        print(json.dumps(failed, sort_keys=True))
        raise SystemExit(1) from None


if __name__ == "__main__":
    main()
