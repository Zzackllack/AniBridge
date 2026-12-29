from __future__ import annotations

from .base import VideoHost
from .bridge import resolve_via_aniworld, upstream_extractor_available


HOST = VideoHost(
    name="Filemoon",
    hints=("filemoon",),
    resolver=lambda url: resolve_via_aniworld(
        module_name="filemoon",
        function_name="get_direct_link_from_filemoon",
        url=url,
        host_name="Filemoon",
    ),
    available=lambda: upstream_extractor_available(
        "filemoon", "get_direct_link_from_filemoon"
    ),
)
