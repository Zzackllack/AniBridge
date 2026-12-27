"""The serving command needs published catalogs and leases, never writer state."""

import asyncio
from dataclasses import replace

import httpx
import pytest
import uvicorn
from test_query import NOW, TOKEN, seed

from catalog_worker import cli


@pytest.mark.parametrize("enabled", [True, False])
def test_serve_and_populated_query_work_without_a_private_state_directory(
    tmp_path, monkeypatch, enabled
):
    state, config = seed(tmp_path)
    state.close()
    inaccessible = tmp_path / "not-a-directory"
    inaccessible.write_bytes(b"no private worker volume")
    config = replace(config, state_dir=inaccessible)
    if not enabled:
        config = replace(config, providers={"s.to": "https://s.to"})
    token = tmp_path / "token"
    token.write_text(TOKEN)
    seen = {}
    monkeypatch.setattr(cli, "load", lambda _: config)
    # Inject a clock for the fixture's published rows without changing wall time
    # for other requests or threads.
    from catalog_worker.query_server import create_app

    monkeypatch.setattr(
        "catalog_worker.query_server.create_app",
        lambda root, token, **options: create_app(root, token, now=NOW, **options),
    )
    monkeypatch.setattr(
        uvicorn, "run", lambda app, **kwargs: seen.update(app=app, **kwargs)
    )
    monkeypatch.setattr(
        "sys.argv",
        [
            "catalog-worker",
            "--config",
            "unused.json",
            "--serve",
            "--token-file",
            str(token),
        ],
    )
    cli.main()

    async def run():
        async with httpx.AsyncClient(
            transport=httpx.ASGITransport(app=seen["app"]),
            base_url="http://127.0.0.1",
            headers={"Authorization": "Bearer " + TOKEN},
        ) as client:
            response = await client.post(
                "/catalog/v1/query",
                json={
                    "provider": "aniworld.to",
                    "operation": "recent",
                    "params": {"t": "search"},
                    "limit": 100,
                },
            )
            if enabled:
                assert response.status_code == 200 and response.json()["total"] == 2
            else:
                assert response.status_code == 503
                assert response.json() == {"error": "catalog_unavailable"}

    asyncio.run(run())
    assert seen["access_log"] is False
    assert inaccessible.read_bytes() == b"no private worker volume"
