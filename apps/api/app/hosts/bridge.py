from __future__ import annotations

from importlib import import_module
from typing import Optional

from loguru import logger

from app.utils.aniworld_compat import prepare_aniworld_home


def _get_registry_extractor(function_name: str):
    try:
        extractors_module = import_module("aniworld.extractors")
    except ImportError:
        return None

    provider_functions = getattr(extractors_module, "provider_functions", {})
    extractor = provider_functions.get(function_name)
    if callable(extractor):
        return extractor
    return None


def _get_module_extractor(module_name: str, function_name: str):
    try:
        module = import_module(f"aniworld.extractors.provider.{module_name}")
        extractor = getattr(module, function_name)
    except ImportError, AttributeError:
        return None
    return extractor if callable(extractor) else None


def _resolve_extractor(function_name: str, module_name: str | None = None):
    extractor = _get_registry_extractor(function_name)
    if extractor is not None:
        return extractor
    if module_name is None:
        prefix = "get_direct_link_from_"
        if not function_name.startswith(prefix):
            return None
        module_name = function_name.removeprefix(prefix)
    return _get_module_extractor(module_name, function_name)


def upstream_extractor_available(function_name: str) -> bool:
    """Return whether the installed aniworld can resolve an extractor function.

    Uses the same registry-then-provider-module lookup as
    :func:`resolve_via_aniworld`. aniworld 5.1 removed Streamtape, LoadX and
    Luluvdo; their AniBridge host entries stay so existing ``PROVIDER_ORDER``
    values remain valid, but resolution skips unavailable hosts without
    attempting any network request.
    """
    prepare_aniworld_home()
    return _resolve_extractor(function_name) is not None


def resolve_via_aniworld(
    *,
    module_name: str,
    function_name: str,
    url: str,
    host_name: str,
) -> Optional[str]:
    """Call an upstream aniworld extractor through a thin local host wrapper."""
    prepare_aniworld_home()

    extractor = _resolve_extractor(function_name, module_name)
    if extractor is not None:
        return extractor(url)

    logger.debug(
        "{} host extractor unavailable: {}",
        host_name,
        function_name,
    )
    return None
