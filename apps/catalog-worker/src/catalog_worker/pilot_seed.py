"""Disposable generated HTML fixture: collector/parser/ledger to read API."""

import argparse
import asyncio
import json
import os
import secrets
import shlex
import time
from pathlib import Path

from catalog_core.files import ProcessLock, atomic_write, fsync_directory
from catalog_core.identity import entity_id, mapping_id, title_id
from catalog_core.json_codec import dumps
from catalog_core.providers.aniworld_paths import canonical_path
from catalog_core.providers.transport import Fetch

from .collector import Collector
from .config import load
from .read_catalog import publish
from .state import State

TITLE = "/anime/stream/generated-client-fixture"
NAME = "Breaking Bad"
TVDB = "81189"


def _private_write(path: Path, data: bytes) -> None:
    """Create a new secret file with its final mode, never a chmod window."""
    descriptor = os.open(path, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600)
    try:
        with os.fdopen(descriptor, "wb") as stream:
            stream.write(data)
            stream.flush()
            os.fsync(stream.fileno())
        fsync_directory(path.parent)
    except BaseException:
        # A partial credential must not survive as an unusable O_EXCL target.
        path.unlink(missing_ok=True)
        raise


def prepare(config_root: Path, provider: str = "aniworld.to") -> Path:
    """No user state, public source, provider request or media is touched."""
    for directory in (config_root, Path("/state"), Path("/read")):
        directory.mkdir(parents=True, exist_ok=True)
        if os.geteuid() == 0:
            os.chown(directory, 1000, 1000)
    worker = config_root / "worker.json"
    if not worker.exists():
        atomic_write(
            worker,
            dumps(
                {
                    "providers": {provider: "https://fixture.invalid"},
                    "canonical_sources": {"tv": "off", "movie": "off"},
                    "state_dir": "/state",
                    "output_dir": "/read",
                    "source_id": "private-fixture",
                    "publication_sources": ["synthetic-v1"],
                    "bind_host": "0.0.0.0",
                    "bind_port": 8080,
                }
            ),
        )
        atomic_write(
            config_root / "client.env",
            (
                "CATALOG_MODE=query\n"
                "CATALOG_API_URL=http://catalog:8080\n"
                "CATALOG_SOURCE_ID=private-fixture\n"
                f"CATALOG_API_TOKEN_FILE={shlex.quote(str(config_root / 'metadata-token'))}\n"
                "CATALOG_ALLOW_PRIVATE_HTTP=true\n"
            ).encode(),
        )
    # A previous interrupted initialization must not leave serving without a
    # credential. O_EXCL also refuses to replace an operator-provided token.
    token = config_root / "metadata-token"
    if not token.exists():
        _private_write(token, secrets.token_urlsafe(32).encode())
    for path in config_root.iterdir():
        if os.geteuid() == 0:
            os.chown(path, 1000, 1000)
    return worker


async def seed(config_path: Path, *, swap_first_two: bool = False) -> dict:
    config = load(config_path)
    provider = next(iter(config.providers))
    title = TITLE if provider == "aniworld.to" else "/serie/generated-client-fixture"
    from .read_catalog import provider_root

    state = State(config.state_dir / f"{provider}.sqlite", provider)
    try:
        if (provider_root(config.output_dir, provider) / "current.json").exists():
            return {"already_seeded": True}
        now = int(time.time())
        episodes = [title + f"/staffel-1/episode-{n}" for n in range(1, 21)]
        pages = {
            (
                "/animes" if provider == "aniworld.to" else "/serien"
            ): f'<html><body><a href="{title}">{NAME}</a></body></html>',
            title: "<html><body><h1>"
            + NAME
            + "</h1>"
            + "".join(f'<a href="{path}">Episode</a>' for path in episodes)
            + "</body></html>",
        }
        pages.update(
            {
                path: '<html><body><h1>Generated</h1><div class="hosterSiteVideo"><li data-lang-key="1" data-link-target="/redirect/fixture"></li><li data-lang-key="2" data-link-target="/redirect/fixture"></li></div></body></html>'
                for path in episodes
            }
        )
        requests = 0

        async def fetch(origin, path, **options):
            nonlocal requests
            requests += 1
            if requests > 24:
                raise ValueError("fixture request bound")
            body = pages[canonical_path(path) if provider == "aniworld.to" else path]
            if provider == "s.to" and "/episode-" in path:
                body = '<html><body><h1>Generated</h1><button data-play-url="/player" data-provider-name="Vidoza" data-language-label="Deutsch"></button><button data-play-url="/player" data-provider-name="Vidoza" data-language-label="Englisch"></button></body></html>'
            return Fetch("ok", body.encode())

        collector = Collector(config, state, fetcher=fetch)
        async with asyncio.timeout(60):
            for _ in range(24):
                plan = collector.prepare(signal_allowed=False)
                if plan is None:
                    break
                ready = await collector.collect(plan)
                if ready.outcome != "ok":
                    raise ValueError(
                        "generated parser fixture failed: " + ready.outcome
                    )
                collector.apply(ready)
        tid = title_id(provider, title)
        mid = mapping_id(provider, tid, "tvdb", TVDB)
        with state.db:
            state.db.execute(
                "INSERT INTO canonical_title VALUES(?,?,?,?,?,?,?)",
                (mid, tid, "tvdb", TVDB, "synthetic-v1", "reviewed", now),
            )
            for n, path in enumerate(episodes, 1):
                canonical = 3 - n if swap_first_two and n <= 2 else n
                state.db.execute(
                    "INSERT INTO canonical_episode VALUES(?,?,?,?,?,?,?)",
                    (
                        mid,
                        entity_id(provider, path),
                        1,
                        canonical,
                        None,
                        "reviewed",
                        now,
                    ),
                )
        metadata = publish(config, state, int(time.time()))
        return {
            "generated_title": NAME,
            "episodes": 20,
            "releases": metadata["counts"]["release"],
            "fixture_fetches": requests,
        }
    finally:
        state.close()


def main() -> None:
    parser = argparse.ArgumentParser(
        description="Prepare isolated generated query pilot"
    )
    parser.add_argument("config_root", type=Path)
    parser.add_argument(
        "--provider", choices=("aniworld.to", "s.to"), default="aniworld.to"
    )
    parser.add_argument("--swap-first-two", action="store_true")
    args = parser.parse_args()
    config_path = prepare(args.config_root, args.provider)
    if os.geteuid() == 0:
        os.setgid(1000)
        os.setuid(1000)
    lock = ProcessLock(Path("/state") / "worker.lock")
    try:
        print(
            json.dumps(
                asyncio.run(seed(config_path, swap_first_two=args.swap_first_two))
            )
        )
    finally:
        lock.close()


if __name__ == "__main__":
    main()
