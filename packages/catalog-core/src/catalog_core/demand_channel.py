"""Private, local volume shared only by AniBridge and the collecting worker."""

from pathlib import Path

from .files import atomic_write
from .identity import PROVIDERS
from .json_codec import require


def directory(value: str) -> Path | None:
    if not value.strip():
        return None
    path = Path(value.strip())
    require(
        path.is_absolute() and path.is_dir(),
        "CATALOG_DEMAND_DIR must be an existing absolute directory",
    )
    return path


def marker(root: Path, provider: str) -> Path:
    require(provider in PROVIDERS, "unknown provider")
    return root / f"{provider}.revision"


def announce(root: Path, provider: str, revision: int) -> None:
    atomic_write(marker(root, provider), str(revision).encode("ascii"))


def hint(root: Path | None, provider: str) -> int:
    """An untrusted freshness hint can prompt a read, never advance a revision floor."""
    if root is None:
        return 0
    try:
        with marker(root, provider).open("rb") as stream:
            raw = stream.read(20)
        return int(raw) if raw.isdigit() and len(raw) < 20 else 0
    except OSError:
        return 0
