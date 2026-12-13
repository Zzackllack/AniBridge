from __future__ import annotations

from .base import VideoHost
from .bridge import resolve_via_aniworld, upstream_extractor_available


HOST = VideoHost(
    name="Vidmoly",
    hints=("vidmoly",),
    resolver=lambda url: resolve_via_aniworld(
        module_name="vidmoly",
        function_name="get_direct_link_from_vidmoly",
        url=url,
        host_name="Vidmoly",
    ),
    available=lambda: upstream_extractor_available(
        "vidmoly", "get_direct_link_from_vidmoly"
    ),
)
