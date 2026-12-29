"""Create explicit private server/client configuration on an operator's machine."""

import argparse
import json
import os
import secrets
import shlex
from pathlib import Path
from urllib.parse import urlsplit

from catalog_core.files import fsync_directory


def main() -> None:
    parser = argparse.ArgumentParser()
    parser.add_argument("directory", type=Path)
    parser.add_argument("--metadata-origin", required=True)
    parser.add_argument("--source-id", default="private-linux-pilot")
    parser.add_argument("--aniworld-origin", default="https://aniworld.to")
    parser.add_argument("--serienstream-origin", default="https://serienstream.to")
    parser.add_argument(
        "--movie-metadata",
        choices=("off", "radarr"),
        default="off",
        help="use the public Radarr metadata source for movie IDs without access to a Radarr instance",
    )
    parser.add_argument("--megakino-origin")
    parser.add_argument("--megakino-sitemap-origin", action="append", default=[])
    parser.add_argument(
        "--filmo-origin",
        help=("enable Filmo movie catalog collection"),
    )
    args = parser.parse_args()
    origins = {"aniworld.to": args.aniworld_origin, "s.to": args.serienstream_origin}
    if args.megakino_origin:
        origins["megakino"] = args.megakino_origin
    if args.filmo_origin:
        origins["filmo.to"] = args.filmo_origin
    for origin in [
        args.metadata_origin,
        *origins.values(),
        *args.megakino_sitemap_origin,
    ]:
        url = urlsplit(origin)
        if (
            url.scheme != "https"
            or not url.hostname
            or url.path not in ("", "/")
            or url.username
            or url.password
            or url.query
            or url.fragment
        ):
            parser.error("select verified HTTPS origins without paths or credentials")
    root = args.directory.resolve()
    root.mkdir(mode=0o700, parents=True, exist_ok=True)
    if any(root.iterdir()):
        parser.error(
            "configuration directory must be empty; existing credentials are never replaced"
        )
    worker = {
        "providers": origins,
        "canonical_sources": {
            "tv": "skyhook",
            "movie": args.movie_metadata,
            "episode_languages": ["deu"],
        },
        "state_dir": "/state",
        "output_dir": "/read",
        "source_id": args.source_id,
        "publication_sources": ["skyhook-v1"],
        "limits": {"publish_interval_s": 300},
        "bind_host": "0.0.0.0",
        "bind_port": 8080,
    }
    if args.movie_metadata == "radarr":
        worker["publication_sources"].append("radarr-skyhook-v1")
    if args.megakino_sitemap_origin:
        worker["sitemap_origins"] = {"megakino": args.megakino_sitemap_origin}
    client_env = "\n".join(
        (
            "CATALOG_MODE=query",
            f"CATALOG_API_URL={shlex.quote(args.metadata_origin)}",
            f"CATALOG_SOURCE_ID={shlex.quote(args.source_id)}",
            "CATALOG_API_TOKEN_FILE=/config/metadata-token",
        )
    )
    for name, body in (
        ("worker.json", json.dumps(worker, indent=2)),
        ("client.env", client_env),
        ("metadata-token", secrets.token_urlsafe(32)),
    ):
        path = root / name
        # Credentials must never exist briefly under the caller's umask.
        descriptor = os.open(path, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600)
        with os.fdopen(descriptor, "w", encoding="utf-8") as stream:
            stream.write(body + "\n")
            stream.flush()
            os.fsync(stream.fileno())
    fsync_directory(root)
    print(
        "Prepared worker.json, client.env and metadata-token. Compose initializes private container ownership separately."
    )
    if args.filmo_origin and args.movie_metadata == "off":
        print(
            "Filmo movie canonicalization is off by default. Set canonical_sources.movie to radarr for keyless movie enrichment, or tmdb with a private token. Also allow the selected source in publication_sources."
        )


if __name__ == "__main__":
    main()
