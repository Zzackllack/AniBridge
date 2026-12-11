import json
import sqlite3
from contextlib import closing
from uuid import uuid4

from catalog_core import fixtures, schema

from app.catalog.operator import CorrectionStore
from app.catalog.overrides import Overrides
from app.catalog.refresh_observations import cache_kind
from app.catalog.state_schema import STATEMENTS


def test_apply_correction_with_an_observation_attached(tmp_path):
    now = 1800000000
    root = tmp_path / "catalog"
    _, metadata, _, _ = fixtures.build(root, now=now)
    read = root / "fixture.sqlite"
    with closing(schema.connect(read)) as catalog:
        title = dict(catalog.execute("SELECT * FROM title").fetchone())
    provider = "aniworld.to"
    database = tmp_path / "private.sqlite"
    with closing(sqlite3.connect(database)) as private, private:
        for statement in STATEMENTS:
            private.execute(statement)
        title["observed_at"] += 1
        private.execute(
            "INSERT INTO catalog_cache VALUES(?,?,?,?,?)",
            (
                cache_kind("title", provider),
                title["title_id"],
                json.dumps(title),
                now + 60,
                now + 1,
            ),
        )

    overrides = Overrides(CorrectionStore(database, read, metadata))
    body = {
        "provider": provider,
        "entity_kind": "title",
        "title_id": title["title_id"],
        "entity_id": None,
        "target": {
            "namespace": "tvdb",
            "external_id": "999",
            "season": None,
            "episode": None,
        },
        "reason": "Reviewed fixture correspondence",
        "enabled": True,
    }
    key = str(uuid4())
    result = overrides.mutate(body, key, now + 2)
    assert result["status"] == "active"
    assert overrides.mutate(body, key, now + 3) == result
    with closing(sqlite3.connect(database)) as private:
        assert private.execute("SELECT id FROM catalog_override").fetchall() == [
            (result["id"],)
        ]
