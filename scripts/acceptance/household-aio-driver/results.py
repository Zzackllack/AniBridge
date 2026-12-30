from __future__ import annotations

import json
import time

from session import CONTROL, RESULT, config_hashes


def record_final_state(result: dict) -> None:
    result["config_hashes"] = config_hashes()
    RESULT.write_text(json.dumps(result, indent=2) + "\n")


def start_result(scenario: str) -> dict:
    (CONTROL / "scenario").write_text(scenario + "\n")
    result = {
        "acceptance": "pending",
        "scenario": scenario,
        "image": "isolated AIO",
        "network": "internal AIO fixtures and generated media, external metadata for Sonarr and Radarr",
        "started_at": time.time(),
    }
    record_final_state(result)
    return result


def finish(result: dict) -> None:
    result["acceptance"] = "passed"
    result["finished_at"] = time.time()
    record_final_state(result)
    print(json.dumps(result, sort_keys=True))
