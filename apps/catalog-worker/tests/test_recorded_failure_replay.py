import asyncio
import json
from pathlib import Path
from types import SimpleNamespace

import pytest

from catalog_worker.state import State


def test_recording_without_mapping_input_reports_ledger_mismatch(tmp_path, monkeypatch):
    scripts = Path(__file__).resolve().parents[3] / "scripts/catalog/query_pilot"
    monkeypatch.syspath_prepend(str(scripts))
    from recorded_failure_replay import replay

    baseline = tmp_path / "baseline"
    candidate = tmp_path / "candidate"
    for root in (baseline, candidate):
        root.mkdir()
        (root / "COPY_ONLY").touch()
        State(root / "aniworld.to.sqlite", "aniworld.to").close()
    metadata = tmp_path / "metadata"
    metadata.mkdir()
    (metadata / "case.json").write_text(
        json.dumps(
            {
                "source": {
                    "provider": "aniworld.to",
                    "title_id": "missing",
                    "external_id": 123,
                },
                "payloads": {"eng": {}, "deu": {}},
            }
        )
    )

    args = SimpleNamespace(baseline=baseline, candidate=candidate, metadata=metadata)
    with pytest.raises(ValueError, match="recording does not match ledger"):
        asyncio.run(replay(args))
