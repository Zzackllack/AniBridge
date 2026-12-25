"""Stable local output ownership shared by execution and retention."""

import re
from pathlib import Path

MAX_COMPONENT_BYTES = 255


def _truncate_utf8(value: str, limit: int) -> str:
    encoded = value.encode("utf-8")[:limit]
    return encoded.decode("utf-8", errors="ignore")


def output_paths(payload: dict, job_id: str) -> tuple[Path, Path]:
    historical = re.sub(r"[^\w. -]", "_", payload["original_label"][:160]).strip(" .")
    directory_suffix = f".{job_id}"
    parent = Path(payload["save_path"]).resolve()
    extension = "strm" if payload.get("mode") == "strm" else "mkv"
    file_suffix = f".{extension}"
    # Keep historical names when they fit. Truncate only labels that would
    # exceed NAME_MAX once the job ID and output extension are included.
    component_budget = min(
        MAX_COMPONENT_BYTES - len(directory_suffix.encode("utf-8")),
        MAX_COMPONENT_BYTES - len(file_suffix.encode("utf-8")),
    )
    label = _truncate_utf8(historical, component_budget).strip(" .") or "AniBridge"
    root = parent / f"{label}{directory_suffix}"
    return root, root / f"{label}{file_suffix}"
