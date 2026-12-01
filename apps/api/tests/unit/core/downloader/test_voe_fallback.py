import pytest
import requests


def test_choose_redirect_candidate_prefers_embed_target(monkeypatch):
    from app.core.downloader.extractors import voe as voe_module

    html = """
    <html>
      <head>
        <script src="https://challenges.cloudflare.com/turnstile/v0/api.js"></script>
        <link href="https://fonts.gstatic.com/example.woff2" rel="preload">
      </head>
      <body>
        <script>
          window.location.href = 'https://mirror.example/e/abc123';
        </script>
      </body>
    </html>
    """

    monkeypatch.setattr(voe_module, "host_is_public", lambda _host: True)

    assert (
        voe_module.choose_redirect_candidate(html, "https://voe.sx/e/original")
        == "https://mirror.example/e/abc123"
    )


def test_voe_resolution_bounds_unique_page_chain(monkeypatch):
    from aniworld.extractors.provider import voe as upstream_voe

    from app.core.downloader.errors import ProviderTransportError
    from app.core.downloader.extractors import voe as voe_module

    monkeypatch.setattr(
        upstream_voe, "extract_voe_source_from_html", lambda _html: None
    )
    monkeypatch.setattr(voe_module, "prepare_aniworld_home", lambda: None)
    monkeypatch.setattr(voe_module, "build_provider_headers", lambda **_kwargs: {})
    monkeypatch.setattr(voe_module, "_MAX_PROVIDER_PAGES", 3)

    calls: list[str] = []

    def _fetch(*, url: str, headers: dict[str, str]):
        del headers
        calls.append(url)
        return url, "<html></html>"

    monkeypatch.setattr(voe_module, "fetch_provider_page", _fetch)
    monkeypatch.setattr(
        voe_module,
        "choose_redirect_candidate",
        lambda _html, _url: f"https://voe.example/e/{len(calls)}",
    )

    with pytest.raises(ProviderTransportError, match="3-page limit"):
        voe_module.resolve_direct_link_from_redirect(
            redirect_url="https://catalog.example/r/token",
            site="s.to",
        )

    assert len(calls) == 3


def test_sto_voe_redirect_resolver_follows_nested_redirects(monkeypatch):
    import importlib
    import sys
    import types
    from enum import Enum

    class Audio(Enum):
        GERMAN = "German"

    class Subtitles(Enum):
        NONE = "None"

    german_tuple = (Audio.GERMAN, Subtitles.NONE)
    raw_redirect = "https://s.to/r/voe-token"
    embed_url = "https://voe.sx/e/abc123"
    nested_embed_url = "https://dianaavoidthey.com/e/abc123"
    final_source = "https://cdn.example/master.m3u8"

    class FakeResponse:
        def __init__(self, *, url: str, text: str = ""):
            self.url = url
            self.text = text
            self.status_code = 200

        def raise_for_status(self):
            """
            No-op replacement for Response.raise_for_status that never raises an exception.

            This method intentionally does not raise for any HTTP status and can be used on fake response objects to bypass HTTP error checking in tests.
            """
            return None

    class FakeStoEpisode:
        def __init__(self, *, url: str):
            """
            Initialize a fake episode object with a VOE provider redirect entry.

            Sets the instance's `url` attribute to the given `url` and populates `provider_data`
            with a mapping from `german_tuple` to a dict containing the `"VOE"` redirect token.

            Parameters:
                url (str): The episode URL to store on the instance.
            """
            self.url = url
            self.provider_data = {german_tuple: {"VOE": raw_redirect}}

        def _normalize_language(self, language):
            return {"German Dub": german_tuple}[language]

    fake_models = types.ModuleType("aniworld.models")
    fake_models.AniworldEpisode = FakeStoEpisode
    fake_models.SerienstreamEpisode = FakeStoEpisode

    fake_config = types.ModuleType("aniworld.config")
    fake_config.DEFAULT_USER_AGENT = "test-agent"
    fake_config.GLOBAL_SESSION = types.SimpleNamespace(
        get=lambda url, **_kwargs: (_ for _ in ()).throw(
            AssertionError(f"Unexpected fallback redirect fetch: {url}")
        )
    )
    fake_config.PROVIDER_HEADERS_D = {"VOE": {"User-Agent": "test-agent"}}

    fake_extractors = types.ModuleType("aniworld.extractors")

    def _broken_voe_extractor(_url: str):
        raise ValueError("No VOE video source found in page.")

    fake_extractors.provider_functions = {
        "get_direct_link_from_voe": _broken_voe_extractor
    }

    fake_voe = types.ModuleType("aniworld.extractors.provider.voe")

    def _extract_voe_source_from_html(html: str):
        return final_source if html == "<html>final-html</html>" else None

    fake_voe.extract_voe_source_from_html = _extract_voe_source_from_html

    monkeypatch.setitem(sys.modules, "aniworld.models", fake_models)
    monkeypatch.setitem(sys.modules, "aniworld.config", fake_config)
    monkeypatch.setitem(sys.modules, "aniworld.extractors", fake_extractors)
    monkeypatch.setitem(sys.modules, "aniworld.extractors.provider.voe", fake_voe)

    original_episode_module = sys.modules.get("app.core.downloader.episode")
    sys.modules.pop("app.core.downloader.episode", None)
    episode_module = importlib.import_module("app.core.downloader.episode")
    if original_episode_module is not None:
        monkeypatch.setitem(
            sys.modules, "app.core.downloader.episode", original_episode_module
        )
    monkeypatch.setattr(
        episode_module.voe_extractor,
        "fetch_verified_response",
        lambda url, **_kwargs: (
            FakeResponse(
                url=embed_url,
                text=f"<script>window.location.href='{nested_embed_url}'</script>",
            )
            if url == raw_redirect
            else (
                FakeResponse(url=nested_embed_url, text="<html>final-html</html>")
                if url == nested_embed_url
                else (_ for _ in ()).throw(
                    AssertionError(f"Unexpected URL fetched: {url}")
                )
            )
        ),
    )
    monkeypatch.setattr(
        "app.core.downloader.sto_source.fetch_episode_provider_data",
        lambda **_kwargs: {"German Dub": {"VOE": raw_redirect}},
    )

    episode = episode_module.build_episode(
        slug="better-call-saul",
        season=1,
        episode=1,
        site="s.to",
    )

    assert episode.get_direct_link("VOE", "German Dub") == final_source


def test_voe_direct_link_fallback_follows_nested_redirects(monkeypatch):
    import importlib
    import sys
    import types
    import aniworld

    provider_url = "https://voe.sx/e/abc123"
    nested_embed_url = "https://dianaavoidthey.com/e/abc123"
    final_source = "https://cdn.example/master.m3u8"

    class FakeResponse:
        def __init__(self, *, url: str, text: str):
            """
            Initialize the fake HTTP response with its final URL and body text.

            Parameters:
                url (str): The response's final URL (after redirects).
                text (str): The response body content, typically HTML.
            """
            self.url = url
            self.text = text
            self.status_code = 200
            self.headers = {}

        def raise_for_status(self):
            """
            No-op replacement for Response.raise_for_status that never raises an exception.

            This method intentionally does not raise for any HTTP status and can be used on fake response objects to bypass HTTP error checking in tests.
            """
            return None

    class FakeSession:
        def __init__(self):
            """
            Initialize the fake session and create a list to record requested (url, timeout) pairs.

            The `calls` attribute is an empty list that will be appended with tuples `(url, timeout)` each time `get` is invoked.
            """
            self.calls: list[tuple[str, int]] = []

        def get(self, url: str, **kwargs):
            """
            Simulated session GET that records the timeout and returns canned FakeResponse objects for two specific test URLs.

            Parameters:
                url (str): URL requested.
                **kwargs: Arbitrary keyword arguments; expects a `timeout` key which is recorded.

            Returns:
                FakeResponse: For `provider_url`, a response whose text contains a script redirecting to `nested_embed_url`; for `nested_embed_url`, a response with text `"<html>final-html</html>"`.

            Raises:
                AssertionError: If an unexpected URL is requested.
            """
            self.calls.append((url, kwargs["timeout"]))
            if url == provider_url:
                return FakeResponse(
                    url=provider_url,
                    text=f"<script>window.location.href='{nested_embed_url}'</script>",
                )
            if url == nested_embed_url:
                return FakeResponse(
                    url=nested_embed_url, text="<html>final-html</html>"
                )
            raise AssertionError(f"Unexpected URL fetched: {url}")

    fake_config = types.ModuleType("aniworld.config")
    fake_config.DEFAULT_USER_AGENT = "test-agent"
    fake_config.GLOBAL_SESSION = FakeSession()
    fake_config.PROVIDER_HEADERS_D = {"VOE": {"User-Agent": "test-agent"}}

    fake_voe = types.ModuleType("aniworld.extractors.provider.voe")
    fake_voe.extract_voe_source_from_html = lambda html: (
        final_source if html == "<html>final-html</html>" else None
    )

    monkeypatch.setitem(sys.modules, "aniworld.config", fake_config)
    monkeypatch.setitem(sys.modules, "aniworld.extractors.provider.voe", fake_voe)
    monkeypatch.setattr(aniworld, "config", fake_config, raising=False)

    original_voe_module = sys.modules.get("app.core.downloader.extractors.voe")
    sys.modules.pop("app.core.downloader.extractors.voe", None)
    voe_module = importlib.import_module("app.core.downloader.extractors.voe")
    if original_voe_module is not None:
        monkeypatch.setitem(
            sys.modules, "app.core.downloader.extractors.voe", original_voe_module
        )
    monkeypatch.setattr(voe_module, "PROVIDER_REDIRECT_TIMEOUT_SECONDS", 7)
    monkeypatch.setattr(
        voe_module,
        "fetch_verified_response",
        lambda url, **kwargs: fake_config.GLOBAL_SESSION.get(
            url,
            timeout=kwargs["timeout_seconds"],
        ),
    )

    assert (
        voe_module.resolve_direct_link_fallback(initial_urls=[provider_url])
        == final_source
    )
    assert fake_config.GLOBAL_SESSION.calls == [
        (provider_url, 7),
        (nested_embed_url, 7),
    ]


def test_resolve_provider_redirect_url_retries_on_timeout(monkeypatch):
    import importlib

    from app.core.downloader.errors import ProviderTransportError

    attempts = {"count": 0}

    class FakeResponse:
        url = "https://voe.sx/e/recovered"

    episode_module = importlib.import_module("app.core.downloader.episode")
    monkeypatch.setattr(episode_module, "PROVIDER_REDIRECT_TIMEOUT_SECONDS", 3)
    monkeypatch.setattr(episode_module, "PROVIDER_REDIRECT_RETRIES", 2)

    def _fetch(url: str, **kwargs):
        attempts["count"] += 1
        assert url == "https://s.to/r/token"
        assert kwargs["timeout_seconds"] == 3
        if attempts["count"] < 3:
            raise ProviderTransportError(
                "timed out",
                stage="VOE redirect",
                host="s.to",
            )
        return FakeResponse()

    monkeypatch.setattr(episode_module, "fetch_verified_response", _fetch)

    assert (
        episode_module._resolve_provider_redirect_url(
            "https://s.to/r/token", "VOE", "s.to"
        )
        == "https://voe.sx/e/recovered"
    )
    assert attempts["count"] == 3


def test_voe_direct_link_retries_on_transient_fetch_abort(monkeypatch):
    import importlib
    import sys
    import types
    from enum import Enum

    class Audio(Enum):
        GERMAN = "German"

    class Subtitles(Enum):
        NONE = "None"

    german_tuple = (Audio.GERMAN, Subtitles.NONE)
    redirect_url = "https://s.to/r/voe-token"
    request_attempts = {"count": 0}

    class FakeResponse:
        def __init__(self, url: str, text: str = "<html>ok</html>"):
            """
            Initialize a fake HTTP response used in tests.

            Parameters:
                url (str): The response URL.
                text (str): The response body text; defaults to "<html>ok</html>".

            Notes:
                The instance will have a `status_code` attribute set to 200.
            """
            self.url = url
            self.text = text
            self.status_code = 200

        def raise_for_status(self):
            """
            No-op replacement for Response.raise_for_status that never raises an exception.

            This method intentionally does not raise for any HTTP status and can be used on fake response objects to bypass HTTP error checking in tests.
            """
            return None

    def _fake_requests_get(url: str, **_kwargs):
        """
        Simulates a requests.get call that fails once with a transient connection error then returns a recovered FakeResponse.

        Parameters:
            url (str): Expected request URL; the function asserts it equals the test's `redirect_url`.
            **_kwargs: Ignored keyword arguments forwarded by callers.

        Returns:
            FakeResponse: A response whose `.url` is "https://dianaavoidthey.com/e/recovered" after the first failed attempt.

        Raises:
            requests.ConnectionError: Raised on the first invocation to simulate a transient network failure.

        Side effects:
            Increments `request_attempts["count"]` on each call.
        """
        request_attempts["count"] += 1
        assert url == redirect_url
        if request_attempts["count"] == 1:
            raise requests.ConnectionError(
                "('Connection aborted.', OSError(5, 'Input/output error'))"
            )
        return FakeResponse(url="https://dianaavoidthey.com/e/recovered")

    class FakeStoEpisode:
        def __init__(self, *, url: str):
            """
            Initialize the fake episode with the given URL and a preset VOE provider mapping for the German Dub language.

            Parameters:
                url (str): The episode URL to store on the instance (assigned to `self.url`).

            Attributes set:
                provider_data (dict): A mapping from `german_tuple` to `{"VOE": redirect_url}` used by tests to simulate provider data.
            """
            self.url = url
            self.provider_data = {german_tuple: {"VOE": redirect_url}}

        def _normalize_language(self, language):
            """
            Map a human-readable language label to the episode's normalized language tuple.

            Parameters:
                language (str): Human-readable language label (for example, "German Dub").

            Returns:
                tuple: The internal language tuple corresponding to the provided label.
            """
            return {"German Dub": german_tuple}[language]

    fake_models = types.ModuleType("aniworld.models")
    fake_models.AniworldEpisode = FakeStoEpisode
    fake_models.SerienstreamEpisode = FakeStoEpisode

    fake_config = types.ModuleType("aniworld.config")
    fake_config.DEFAULT_USER_AGENT = "test-agent"
    fake_config.GLOBAL_SESSION = types.SimpleNamespace(
        get=lambda url, **_kwargs: (_ for _ in ()).throw(
            AssertionError(f"Unexpected fallback redirect fetch: {url}")
        )
    )
    fake_config.PROVIDER_HEADERS_D = {"VOE": {"User-Agent": "test-agent"}}
    fake_extractors = types.ModuleType("aniworld.extractors")
    fake_voe = types.ModuleType("aniworld.extractors.provider.voe")

    fake_extractors.provider_functions = {"get_direct_link_from_voe": lambda _url: None}
    fake_voe.extract_voe_source_from_html = lambda html: (
        "https://voe.sx/e/second-attempt/master.m3u8"
        if html == "<html>ok</html>"
        else None
    )
    monkeypatch.setitem(sys.modules, "aniworld.models", fake_models)
    monkeypatch.setitem(sys.modules, "aniworld.config", fake_config)
    monkeypatch.setitem(sys.modules, "aniworld.extractors", fake_extractors)
    monkeypatch.setitem(sys.modules, "aniworld.extractors.provider.voe", fake_voe)

    episode_module = importlib.import_module("app.core.downloader.episode")
    monkeypatch.setattr(episode_module, "PROVIDER_REDIRECT_RETRIES", 2)
    monkeypatch.setattr(episode_module.time, "sleep", lambda _seconds: None)

    def _fetch_with_transport_classification(url: str, **kwargs):
        try:
            return _fake_requests_get(url, timeout=kwargs["timeout_seconds"])
        except requests.RequestException as exc:
            from app.core.downloader.errors import ProviderTransportError

            raise ProviderTransportError(
                "VOE page request failed: ConnectionError.",
                stage="VOE page",
                host="s.to",
            ) from exc

    monkeypatch.setattr(
        episode_module.voe_extractor,
        "fetch_verified_response",
        _fetch_with_transport_classification,
    )
    monkeypatch.setattr(
        "app.core.downloader.sto_source.fetch_episode_provider_data",
        lambda **_kwargs: {"German Dub": {"VOE": redirect_url}},
    )

    episode = episode_module.build_episode(
        slug="better-call-saul",
        season=2,
        episode=1,
        site="s.to",
    )

    assert (
        episode.get_direct_link("VOE", "German Dub")
        == "https://voe.sx/e/second-attempt/master.m3u8"
    )
    assert request_attempts["count"] == 2


def test_voe_direct_link_reports_turnstile_requirement(monkeypatch):
    import importlib
    import sys
    import types
    from enum import Enum

    class Audio(Enum):
        GERMAN = "German"

    class Subtitles(Enum):
        NONE = "None"

    german_tuple = (Audio.GERMAN, Subtitles.NONE)
    redirect_url = "https://serienstream.to/r?token=abc"

    class FakeResponse:
        def __init__(self, text: str):
            """
            Initialize a test response object with the given HTML body.

            Parameters:
                text (str): The HTML response body to expose via the `text` attribute.

            Attributes created:
                url (str): Preexisting redirect URL captured from the surrounding test scope.
                text (str): The provided HTML body.
                status_code (int): HTTP status code, set to 200.
            """
            self.url = redirect_url
            self.text = text
            self.status_code = 200

        def raise_for_status(self):
            """
            No-op replacement for Response.raise_for_status that never raises an exception.

            This method intentionally does not raise for any HTTP status and can be used on fake response objects to bypass HTTP error checking in tests.
            """
            return None

    class FakeStoEpisode:
        def __init__(self, *, url: str):
            """
            Initialize the fake episode with the given URL and a preset VOE provider mapping for the German Dub language.

            Parameters:
                url (str): The episode URL to store on the instance (assigned to `self.url`).

            Attributes set:
                provider_data (dict): A mapping from `german_tuple` to `{"VOE": redirect_url}` used by tests to simulate provider data.
            """
            self.url = url
            self.provider_data = {german_tuple: {"VOE": redirect_url}}

        def _normalize_language(self, language):
            """
            Map a human-readable language label to the episode's normalized language tuple.

            Parameters:
                language (str): Human-readable language label (for example, "German Dub").

            Returns:
                tuple: The internal language tuple corresponding to the provided label.
            """
            return {"German Dub": german_tuple}[language]

    fake_models = types.ModuleType("aniworld.models")
    fake_models.AniworldEpisode = FakeStoEpisode
    fake_models.SerienstreamEpisode = FakeStoEpisode

    fake_config = types.ModuleType("aniworld.config")
    fake_config.DEFAULT_USER_AGENT = "test-agent"
    fake_config.GLOBAL_SESSION = types.SimpleNamespace(
        get=lambda url, **_kwargs: types.SimpleNamespace(
            url=url,
            text="",
            raise_for_status=lambda: None,
        )
    )
    fake_config.PROVIDER_HEADERS_D = {"VOE": {"User-Agent": "test-agent"}}

    fake_extractors = types.ModuleType("aniworld.extractors")
    fake_extractors.provider_functions = {"get_direct_link_from_voe": lambda _url: None}
    fake_voe = types.ModuleType("aniworld.extractors.provider.voe")
    fake_voe.extract_voe_source_from_html = lambda _html: None

    monkeypatch.setitem(sys.modules, "aniworld.models", fake_models)
    monkeypatch.setitem(sys.modules, "aniworld.config", fake_config)
    monkeypatch.setitem(sys.modules, "aniworld.extractors", fake_extractors)
    monkeypatch.setitem(sys.modules, "aniworld.extractors.provider.voe", fake_voe)

    episode_module = importlib.import_module("app.core.downloader.episode")
    monkeypatch.setattr(
        episode_module.voe_extractor,
        "PROVIDER_CHALLENGE_BACKOFF_SECONDS",
        5,
    )
    monkeypatch.setattr(
        episode_module.voe_extractor,
        "fetch_verified_response",
        lambda url, **_kwargs: FakeResponse(
            """
            <html>
              <body>
                <p>Bitte löse das Captcha, um fortzufahren.</p>
                <form id="captcha-form"></form>
                <div class="cf-turnstile"></div>
              </body>
            </html>
            """
        ),
    )
    monkeypatch.setattr(
        "app.core.downloader.sto_source.fetch_episode_provider_data",
        lambda **_kwargs: {"German Dub": {"VOE": redirect_url}},
    )

    episode = episode_module.build_episode(
        slug="better-call-saul",
        season=1,
        episode=8,
        site="s.to",
    )

    from app.core.downloader.errors import ProviderVerificationRequiredError

    with pytest.raises(ProviderVerificationRequiredError) as exc_info:
        episode.get_direct_link("VOE", "German Dub")
    assert exc_info.value.retry_after_seconds == 5


def _challenged_voe_chain(
    monkeypatch, *, enabled: bool, challenged_url: str | None = None
):
    """Make the first VOE page a challenge; return the browser-call log."""
    from aniworld.extractors.provider import voe as upstream_voe

    from app.core.downloader import browser_challenge
    from app.core.downloader.errors import ProviderVerificationRequiredError
    from app.core.downloader.extractors import voe as voe_module

    monkeypatch.setattr(browser_challenge, "BROWSER_CHALLENGE_SOLVING", enabled)
    monkeypatch.setattr(voe_module, "prepare_aniworld_home", lambda: None)
    monkeypatch.setattr(voe_module, "build_provider_headers", lambda **_kwargs: {})
    monkeypatch.setattr(
        upstream_voe,
        "extract_voe_source_from_html",
        lambda html: "https://cdn.example/master.m3u8" if "player" in html else None,
    )

    def _fetch(*, url: str, headers: dict[str, str]):
        del headers
        raise ProviderVerificationRequiredError(
            "challenge",
            stage="VOE page",
            status_code=403,
            host="voe.sx",
            url=challenged_url,
        )

    browser_calls: list[str] = []

    def _browser_html(url: str, *, stage: str) -> str:
        del stage
        browser_calls.append(url)
        return "<html>player</html>"

    monkeypatch.setattr(voe_module, "fetch_provider_page", _fetch)
    monkeypatch.setattr(browser_challenge, "fetch_challenge_page_html", _browser_html)
    return voe_module, browser_calls


def test_voe_ddos_guard_uses_browser_page_when_enabled(monkeypatch):
    """With the opt-in flag, VOE reads the HTML the browser received."""
    voe_module, browser_calls = _challenged_voe_chain(monkeypatch, enabled=True)

    assert (
        voe_module.resolve_direct_link_from_redirect(
            redirect_url="https://voe.sx/e/abc", site="s.to"
        )
        == "https://cdn.example/master.m3u8"
    )
    assert browser_calls == ["https://voe.sx/e/abc"]


@pytest.mark.parametrize(
    ("enabled", "url"),
    [
        (False, "https://voe.sx/e/abc"),
        # The s.to gate only works inside its episode page, never top-level.
        (True, "https://serienstream.to/r?t=abc"),
    ],
)
def test_voe_challenge_without_browser_names_the_opt_in(monkeypatch, enabled, url):
    """Disabled flag or catalogue page: classified error, no browser."""
    from app.core.downloader.errors import ProviderVerificationRequiredError

    monkeypatch.setattr(
        "app.core.downloader.extractors.voe.CATALOG_SITE_CONFIGS",
        {"s.to": {"base_url": "https://serienstream.to"}},
    )
    voe_module, browser_calls = _challenged_voe_chain(monkeypatch, enabled=enabled)

    with pytest.raises(
        ProviderVerificationRequiredError, match="BROWSER_CHALLENGE_SOLVING"
    ):
        voe_module.resolve_direct_link_from_redirect(redirect_url=url, site="s.to")
    assert browser_calls == []


def test_catalogue_redirect_to_challenged_voe_opens_the_voe_page(monkeypatch):
    """An AniWorld redirect ending on a challenged VOE page is still solvable.

    Eligibility and navigation use the challenged URL from the error, not
    the catalogue URL the chain started on.
    """
    monkeypatch.setattr(
        "app.core.downloader.extractors.voe.CATALOG_SITE_CONFIGS",
        {"aniworld.to": {"base_url": "https://aniworld.to"}},
    )
    voe_module, browser_calls = _challenged_voe_chain(
        monkeypatch, enabled=True, challenged_url="https://voe.sx/e/abc"
    )

    assert (
        voe_module.resolve_direct_link_from_redirect(
            redirect_url="https://aniworld.to/redirect/123", site="aniworld.to"
        )
        == "https://cdn.example/master.m3u8"
    )
    assert browser_calls == ["https://voe.sx/e/abc"]
