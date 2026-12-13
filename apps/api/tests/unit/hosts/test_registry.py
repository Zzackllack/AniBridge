from __future__ import annotations

import warnings

import pytest

import app.hosts as host_registry
from app.hosts import detect_host, resolve_host_url
from app.hosts.base import VideoHost
from app.hosts.bridge import resolve_via_aniworld
from app.hosts.gxplayer import resolve_gxplayer


REPRESENTATIVE_URLS = {
    "VOE": "https://voe.sx/e/abc123",
    "Doodstream": "https://doodstream.com/e/abc123",
    "Filemoon": "https://filemoon.sx/e/abc123",
    "Streamtape": "https://streamtape.com/e/abc123",
    "Vidmoly": "https://vidmoly.to/embed-abc123.html",
    "LoadX": "https://loadx.to/embed/abc123",
    "Luluvdo": "https://luluvdo.com/e/abc123",
    "Vidoza": "https://vidoza.net/embed-abc123",
    "GXPlayer": "https://watch.gxplayer.xyz/embed/abc123",
}


def test_detect_host_matches_known_embed_domain():
    host = detect_host(REPRESENTATIVE_URLS["VOE"])
    assert host is not None
    assert host.name == "VOE"


def test_detect_host_ignores_userinfo_host_confusion():
    host = detect_host("https://voe.sx@evil.example/embed/abc123")
    assert host is None


def test_voe_host_uses_local_non_browser_resolver(monkeypatch):
    calls: list[tuple[str, str]] = []

    def _resolve(*, redirect_url: str, site: str) -> str:
        calls.append((redirect_url, site))
        return "https://cdn.example/master.m3u8"

    monkeypatch.setattr("app.hosts.voe.resolve_direct_link_from_redirect", _resolve)

    direct_url, host_name = resolve_host_url(REPRESENTATIVE_URLS["VOE"])

    assert direct_url == "https://cdn.example/master.m3u8"
    assert host_name == "VOE"
    assert calls == [(REPRESENTATIVE_URLS["VOE"], "")]


def test_resolve_host_url_returns_embed_when_unknown():
    direct_url, host_name = resolve_host_url("https://example.invalid/embed/123")
    assert direct_url is None
    assert host_name == "EMBED"


@pytest.mark.parametrize("host_name, url", sorted(REPRESENTATIVE_URLS.items()))
def test_registry_hosts_are_discoverable(host_name: str, url: str):
    host = detect_host(url)
    assert host is not None
    assert host.name == host_name


def test_resolve_host_url_uses_registry(monkeypatch):
    fake_hosts = tuple(
        VideoHost(
            name=host.name,
            hints=host.hints,
            resolver=lambda url, *, expected=host.name: f"https://direct/{expected}",
        )
        for host in host_registry.VIDEO_HOSTS
    )
    monkeypatch.setattr(host_registry, "VIDEO_HOSTS", fake_hosts)
    monkeypatch.setattr(
        host_registry,
        "VIDEO_HOSTS_BY_NAME",
        {host.name: host for host in fake_hosts},
    )

    for host_name, url in REPRESENTATIVE_URLS.items():
        direct_url, resolved_name = resolve_host_url(url)
        assert direct_url == f"https://direct/{host_name}"
        assert resolved_name == host_name


def test_resolve_via_aniworld_falls_back_to_provider_functions(monkeypatch):
    def fake_import_module(name: str):
        if name == "aniworld.extractors.provider.voe":
            raise ImportError("missing provider module")
        if name == "aniworld.extractors":

            class ExtractorsModule:
                provider_functions = {
                    "get_direct_link_from_voe": lambda url: f"{url}/fallback"
                }

            return ExtractorsModule()
        raise AssertionError(f"unexpected module import: {name}")

    monkeypatch.setattr("app.hosts.bridge.prepare_aniworld_home", lambda: None)
    monkeypatch.setattr("app.hosts.bridge.import_module", fake_import_module)

    resolved = resolve_via_aniworld(
        module_name="voe",
        function_name="get_direct_link_from_voe",
        url="https://voe.sx/e/abc123",
        host_name="VOE",
    )

    assert resolved == "https://voe.sx/e/abc123/fallback"


def test_resolve_via_aniworld_prefers_provider_function_registry(monkeypatch):
    class ExtractorsModule:
        provider_functions = {"get_direct_link_from_voe": lambda url: f"{url}/registry"}

    class ProviderModule:
        @staticmethod
        def get_direct_link_from_voe(url: str) -> str:
            return f"{url}/module"

    monkeypatch.setattr("app.hosts.bridge.prepare_aniworld_home", lambda: None)
    monkeypatch.setattr(
        "app.hosts.bridge.import_module",
        lambda name: (
            ExtractorsModule()
            if name == "aniworld.extractors"
            else ProviderModule()
            if name == "aniworld.extractors.provider.voe"
            else None
        ),
    )

    resolved = resolve_via_aniworld(
        module_name="voe",
        function_name="get_direct_link_from_voe",
        url="https://voe.sx/e/abc123",
        host_name="VOE",
    )

    assert resolved == "https://voe.sx/e/abc123/registry"


def test_resolve_via_aniworld_propagates_extractor_errors(monkeypatch):
    class ProviderModule:
        @staticmethod
        def get_direct_link_from_voe(url: str) -> str:
            raise ValueError(f"boom: {url}")

    monkeypatch.setattr("app.hosts.bridge.prepare_aniworld_home", lambda: None)
    monkeypatch.setattr(
        "app.hosts.bridge.import_module",
        lambda name: (
            ProviderModule() if name == "aniworld.extractors.provider.voe" else None
        ),
    )

    with pytest.raises(ValueError, match="boom: https://voe.sx/e/abc123"):
        resolve_via_aniworld(
            module_name="voe",
            function_name="get_direct_link_from_voe",
            url="https://voe.sx/e/abc123",
            host_name="VOE",
        )


def test_resolve_gxplayer_accepts_whitespace_and_encodes_values(monkeypatch):
    response = type(
        "Response",
        (),
        {
            "text": '{ "uid" : "uid/with space", "md5" : "hash+slash/", "id" : "video id" }'
        },
    )()
    monkeypatch.setattr(
        "app.hosts.gxplayer.get_megakino_base_url", lambda: "https://megakino.example"
    )
    monkeypatch.setattr("app.hosts.gxplayer.http_get", lambda *args, **kwargs: response)

    resolved = resolve_gxplayer("https://watch.gxplayer.xyz/embed/abc123")

    assert resolved == (
        "https://watch.gxplayer.xyz/m3u8/uid%2Fwith%20space/hash%2Bslash%2F/master.txt"
        "?s=1&id=video+id&cache=1"
    )


def test_megakino_client_warns_for_preferred_provider_alias(monkeypatch):
    from app.providers.megakino.client import MegakinoClient

    client = MegakinoClient(sitemap_url="http://example.com", refresh_hours=0.0)
    monkeypatch.setattr(client, "resolve_url", lambda slug: None)

    with warnings.catch_warnings(record=True) as caught:
        warnings.simplefilter("always")
        with pytest.raises(ValueError, match="Megakino page not found"):
            client.resolve_direct_url("slug", preferred_provider="VOE")

    assert any(item.category is DeprecationWarning for item in caught)


def test_hosts_are_available_unless_backend_says_otherwise():
    """Local hosts are always available; bridged ones ask aniworld."""
    assert VideoHost(name="X", hints=("x",), resolver=lambda _u: None).is_available()


def test_bridged_host_reports_removed_upstream_extractor(monkeypatch):
    """aniworld 5.1 dropped Streamtape; AniBridge must notice without I/O."""
    from app.hosts import bridge

    monkeypatch.setattr(bridge, "prepare_aniworld_home", lambda: None)
    monkeypatch.setattr(
        bridge,
        "_get_registry_extractor",
        lambda name: None if name == "get_direct_link_from_streamtape" else len,
    )

    def _no_module(name):
        raise ImportError(name)

    monkeypatch.setattr(bridge, "import_module", _no_module)

    assert not host_registry.get_host("Streamtape").is_available()
    assert host_registry.get_host("Filemoon").is_available()


def test_availability_uses_the_resolver_module_fallback(monkeypatch):
    """An extractor only reachable through its module still counts."""
    import types

    from app.hosts import bridge

    module = types.SimpleNamespace(get_direct_link_from_streamtape=lambda url: url)
    monkeypatch.setattr(bridge, "prepare_aniworld_home", lambda: None)
    monkeypatch.setattr(bridge, "_get_registry_extractor", lambda _name: None)
    monkeypatch.setattr(bridge, "import_module", lambda _name: module)

    host = host_registry.get_host("Streamtape")
    assert host.is_available()
    assert host.resolve("https://streamtape.example/e/a") == (
        "https://streamtape.example/e/a"
    )


def test_unavailable_host_is_skipped_before_any_request(monkeypatch):
    """No redirect (and no browser gate) is attempted for a dead extractor."""
    from app.core.downloader import episode as episode_module
    from app.core.downloader.errors import ProviderUnavailableError

    monkeypatch.setattr(
        "app.hosts.streamtape.upstream_extractor_available", lambda *_args: False
    )

    def _no_network(**_kwargs):
        raise AssertionError("resolution must stop before any request")

    # Not even the episode page is fetched for a host that cannot resolve.
    monkeypatch.setattr(
        "app.core.downloader.sto_source.fetch_episode_provider_data", _no_network
    )
    monkeypatch.setattr(episode_module, "_get_direct_link_with_retries", _no_network)
    episode = episode_module.build_episode(
        slug="show", season=1, episode=1, site="s.to"
    )

    with pytest.raises(ProviderUnavailableError, match="installed aniworld"):
        episode.get_direct_link("Streamtape", "German Dub")
