"""One editable preset. Derived worker configuration is never a second input."""

import json
from pathlib import Path

from catalog_core.query import LANGUAGES

ORIGINS = {
    "aniworld.to": "https://aniworld.to",
    "s.to": "https://serienstream.to",
    "filmo.to": "https://filmo.to",
    "megakino": "https://megakino1.to",
}
INDEXING_PROFILES = ("lightweight", "balanced", "complete")
# Household-v1 predates profiles and always pursued complete background collection.
LEGACY_INDEXING_PROFILE = "complete"
DEFAULT_INDEXING_PROFILE = "balanced"
DEFAULTS = {
    "providers": ["aniworld.to", "s.to", "filmo.to"],
    "languages": list(LANGUAGES),
    "streaming": "no",
    "secure_cookies": False,
    "indexing_profile": DEFAULT_INDEXING_PROFILE,
}
LEGACY_KEYS = frozenset(DEFAULTS) - {"indexing_profile"}
SOURCE = "household-v1"
CREDENTIALS = (
    "INDEXER_API_KEY",
    "QBIT_PASSWORD",
    "QBIT_SESSION_SECRET",
    "STRM_PROXY_SECRET",
)


def indexing_profile(settings: dict) -> str:
    value = settings.get("indexing_profile", LEGACY_INDEXING_PROFILE)
    if not isinstance(value, str) or value not in INDEXING_PROFILES:
        raise ValueError(
            f"indexing_profile must be one of {', '.join(INDEXING_PROFILES)}"
        )
    return value


def load_settings(path: Path) -> dict:
    settings = json.loads(path.read_bytes())
    if not isinstance(settings, dict) or frozenset(settings) not in (
        LEGACY_KEYS,
        frozenset(DEFAULTS),
    ):
        raise ValueError("check settings.json keys against the household example")
    for option, allowed in (("providers", ORIGINS), ("languages", LANGUAGES)):
        values = settings[option]
        if (
            not isinstance(values, list)
            or not values
            or not all(isinstance(item, str) and item in allowed for item in values)
            or len(values) != len(set(values))
        ):
            raise ValueError(f"choose distinct {option} from {', '.join(allowed)}")
    if settings["streaming"] not in ("no", "only", "both"):
        raise ValueError("streaming must be no, only or both")
    if not isinstance(settings["secure_cookies"], bool):
        raise ValueError("secure_cookies must be a boolean")
    # Keep old files without the key untouched; they retain complete intent.
    settings["indexing_profile"] = indexing_profile(settings)
    return settings


def worker_config(settings: dict, mode: str) -> dict:
    config = worker_config_v1(settings, mode)
    config["indexing_profile"] = indexing_profile(settings)
    return config


def generated_worker_config(previous: object, settings: dict) -> bool:
    """Recognize frozen v1 and current generated shapes after settings drift."""
    if not isinstance(previous, dict) or not isinstance(
        previous.get("providers"), dict
    ):
        return False
    providers = list(previous["providers"])
    if not providers or not set(providers) <= ORIGINS.keys():
        return False
    old = dict(settings, providers=providers)
    if previous in (
        worker_config_v1(old, "aio"),
        worker_config_v1(old, "split"),
    ):
        return True
    profile = previous.get("indexing_profile")
    if not isinstance(profile, str) or profile not in INDEXING_PROFILES:
        return False
    current = dict(old, indexing_profile=profile)
    return previous in (
        worker_config(current, "aio"),
        worker_config(current, "split"),
    )


def worker_config_v1(settings: dict, mode: str) -> dict:
    """Frozen household-v1 shape for recognizing unedited files on upgrade."""
    # Keep an extra 2 GB outside the worker's existing 1 GB allowance for
    # installed images, queue, API state and log rotation on the same host.
    return {
        "providers": {name: ORIGINS[name] for name in settings["providers"]},
        "canonical_sources": {
            "tv": "skyhook",
            "movie": "radarr",
            "episode_languages": ["deu"],
        },
        "state_dir": "/state",
        "output_dir": "/read",
        "source_id": SOURCE,
        "publication_sources": ["skyhook-v1", "radarr-skyhook-v1"],
        "limits": {
            "publish_interval_s": 300,
            "state_disk_bytes": 18_000_000_000,
            "total_disk_bytes": 28_000_000_000,
        },
        "bind_host": "127.0.0.1" if mode == "aio" else "0.0.0.0",
        "bind_port": 8080,
    }


def api_environment(mode: str) -> dict[str, str]:
    settings = load_settings(Path("/config/settings.json"))
    host = "127.0.0.1" if mode == "aio" else "metadata"
    credentials = json.loads(Path("/data/credentials.json").read_bytes())
    return {
        **{name: credentials[name] for name in CREDENTIALS},
        "QBIT_USERNAME": "anibridge",
        "QBIT_COOKIE_SECURE": str(settings["secure_cookies"]).lower(),
        "STRM_FILES_MODE": settings["streaming"],
        "CATALOG_MODE": "query",
        "CATALOG_SOURCE_ID": SOURCE,
        "CATALOG_API_URL": f"http://{host}:8080",
        "CATALOG_ALLOW_PRIVATE_HTTP": "true",
        "CATALOG_API_TOKEN_FILE": "/config/metadata-token",
        "CATALOG_DEMAND_DIR": "/demand",
        "CATALOG_SITES": ",".join(settings["providers"]),
        "CATALOG_RELEASE_LANGUAGES": ",".join(settings["languages"]),
        "ANIBRIDGE_CORS_ORIGINS": "off",
        "LOG_LEVEL": "WARNING",
    }
