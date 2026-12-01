"""Opt-in browser challenge solving: gate handling, cookie reuse, limits."""

from __future__ import annotations

from dataclasses import dataclass, field
import threading

import pytest
from requests.cookies import RequestsCookieJar, create_cookie

from app.core.downloader import browser_challenge as bc
from app.core.downloader.errors import (
    ProviderVerificationRequiredError,
    UnsupportedProviderResponseError,
)

EPISODE = "https://serienstream.to/serie/show/staffel-1/episode-1"
REDIRECT = "https://serienstream.to/r?t=token-1"
EMBED = "https://voe.sx/e/abc123"
GATE = "<script>window.parent.postMessage({type: 'frameBridge', t: t});</script>"


@dataclass
class FakeResponse:
    url: str
    text: str = ""


@dataclass
class FakeSession:
    cookies: RequestsCookieJar = field(default_factory=RequestsCookieJar)
    headers: dict[str, str] = field(default_factory=dict)


@pytest.fixture(autouse=True)
def _isolated_state(monkeypatch):
    """Enable the feature with fresh module state and no real I/O."""
    monkeypatch.setattr(bc, "_clearances", {})
    monkeypatch.setattr(bc, "_generations", {})
    monkeypatch.setattr(bc, "_host_locks", {})
    monkeypatch.setattr(bc, "_cooldown_until", {})
    monkeypatch.setattr(bc, "_browser_slots", None)
    # The navigation guard wraps aniworld's launcher; undo it after each test.
    import aniworld.playwright.captcha as captcha

    monkeypatch.setattr(
        captcha, "_launch_browser_context", captcha._launch_browser_context
    )
    monkeypatch.setattr(bc, "BROWSER_CHALLENGE_SOLVING", True)
    monkeypatch.setattr(bc, "PROVIDER_REDIRECT_RETRIES", 0)
    monkeypatch.setattr(bc, "prepare_aniworld_home", lambda: None)
    monkeypatch.setattr(bc, "host_is_public", lambda _host: True)
    # _run_browser exports these for aniworld; restore them after each test.
    monkeypatch.setenv("ANIWORLD_NO_AUTO_INSTALL", "1")
    monkeypatch.setenv("ANIWORLD_CAPTCHA_TIMEOUT", "90")
    monkeypatch.setenv("ANIWORLD_CAPTCHA_MANUAL", "0")
    monkeypatch.setenv("ANIWORLD_UBLOCK", "0")


@pytest.fixture
def browser_session(monkeypatch):
    """Stand in for aniworld's GLOBAL_SESSION that receives browser cookies."""
    import aniworld.config as aniworld_config

    session = FakeSession(headers={"User-Agent": "BrowserUA/1.0"})
    monkeypatch.setattr(aniworld_config, "GLOBAL_SESSION", session)
    return session


@pytest.fixture
def solver(monkeypatch, browser_session):
    """Fake ``solve_sto_modal`` that sets a session cookie like the browser."""
    import aniworld.playwright.captcha as captcha

    calls: list[dict] = []

    def _solve(episode_url, provider_name, language_label, redirect_url=None):
        calls.append(
            {
                "episode_url": episode_url,
                "provider": provider_name,
                "label": language_label,
                "redirect": redirect_url,
            }
        )
        for domain, name in (
            (".serienstream.to", "laravel_session"),
            ("voe.sx", "foreign"),
        ):
            browser_session.cookies.set_cookie(
                create_cookie(name, "v", domain=domain, path="/")
            )
        return EMBED

    monkeypatch.setattr(captcha, "solve_sto_modal", _solve)
    return calls


def _gate_until_cookie(monkeypatch, *, cookie: str = "laravel_session=v"):
    """Serve the gate unless the request carries the browser's cookie."""
    seen: list[dict[str, str]] = []

    def _fetch(url, *, stage, headers, timeout_seconds):
        del timeout_seconds
        seen.append(dict(headers))
        if cookie in headers.get("Cookie", ""):
            return FakeResponse(EMBED)
        raise ProviderVerificationRequiredError("gate", stage=stage, host="x")

    monkeypatch.setattr(bc, "fetch_verified_response", _fetch)
    return seen


def _resolve(redirect: str = REDIRECT) -> str:
    return bc.resolve_sto_redirect(
        redirect,
        episode_url=EPISODE,
        provider_name="VOE",
        language="German Dub",
        headers={"User-Agent": "AniBridge"},
    )


def test_gate_is_solved_once_and_cookies_are_reused(monkeypatch, solver):
    """First redirect opens the browser; the next one reuses its cookies."""
    seen = _gate_until_cookie(monkeypatch)

    assert _resolve() == EMBED
    assert solver == [
        {
            "episode_url": EPISODE,
            "provider": "VOE",
            "label": "Deutsch",
            "redirect": REDIRECT,
        }
    ]

    assert _resolve("https://serienstream.to/r?t=token-2") == EMBED
    assert len(solver) == 1, "second episode must not launch Chromium"
    assert seen[-1]["Cookie"] == "laravel_session=v"
    assert seen[-1]["User-Agent"] == "BrowserUA/1.0"


def test_browser_cookies_never_leave_their_host(monkeypatch, solver):
    """Cookies are scoped to the gated host, not to the video host."""
    _gate_until_cookie(monkeypatch)
    _resolve()

    assert "foreign" not in bc.clearance_headers(REDIRECT)["Cookie"]
    assert bc.clearance_headers(EMBED) == {}
    assert bc.clearance_headers("https://other.example/r") == {}


def test_stale_cookies_trigger_one_new_solve(monkeypatch, solver):
    """An expired server-side session is replaced by exactly one new solve."""
    _gate_until_cookie(monkeypatch)
    _resolve()
    seen = _gate_until_cookie(monkeypatch, cookie="never-accepted")

    assert _resolve("https://serienstream.to/r?t=token-2") == EMBED
    assert len(solver) == 2
    assert seen[0]["Cookie"] == "laravel_session=v"


def test_waiting_thread_reuses_a_solve_that_finished_meanwhile(solver):
    """A caller that saw an older generation retries instead of re-solving."""
    bc._generations["serienstream.to"] = 1

    result = bc._solve_sto_gate(
        episode_url=EPISODE,
        redirect_url=REDIRECT,
        provider_name="VOE",
        language="German Dub",
        seen_generation=0,
    )

    assert result is None
    assert solver == []


def test_concurrent_gate_hits_share_one_browser(monkeypatch, solver):
    """Several probes hitting the gate together launch Chromium once."""
    _gate_until_cookie(monkeypatch)
    barrier = threading.Barrier(4)
    results: list[str] = []

    def _probe(n: int) -> None:
        barrier.wait()
        results.append(_resolve(f"https://serienstream.to/r?t=token-{n}"))

    threads = [threading.Thread(target=_probe, args=(n,)) for n in range(4)]
    for thread in threads:
        thread.start()
    for thread in threads:
        thread.join(timeout=10)

    assert results == [EMBED] * 4
    assert len(solver) == 1


def test_failed_solve_pauses_further_browser_attempts(monkeypatch, browser_session):
    """One failed browser attempt must not repeat for every episode."""
    import aniworld.playwright.captcha as captcha

    calls: list[str] = []

    def _no_result(*_args, **_kwargs):
        calls.append("solve")
        return None

    monkeypatch.setattr(captcha, "solve_sto_modal", _no_result)
    _gate_until_cookie(monkeypatch)

    with pytest.raises(ProviderVerificationRequiredError, match="did not reach"):
        _resolve()
    with pytest.raises(ProviderVerificationRequiredError, match="failed recently"):
        _resolve("https://serienstream.to/r?t=token-2")
    assert calls == ["solve"]


def test_browser_errors_become_bounded_verification_errors(
    monkeypatch, browser_session
):
    """A missing Chromium surfaces as an actionable, classified error."""
    import aniworld.playwright.captcha as captcha

    def _missing(*_args, **_kwargs):
        raise RuntimeError("Patchright's Chromium browser is missing.")

    monkeypatch.setattr(captcha, "solve_sto_modal", _missing)
    _gate_until_cookie(monkeypatch)

    with pytest.raises(ProviderVerificationRequiredError, match="Chromium"):
        _resolve()


def test_disabled_feature_never_imports_the_browser(monkeypatch):
    """With the default setting no browser helper is ever called."""
    import aniworld.playwright.captcha as captcha

    def _forbidden(*_args, **_kwargs):
        raise AssertionError("browser must not start when disabled")

    monkeypatch.setattr(bc, "BROWSER_CHALLENGE_SOLVING", False)
    monkeypatch.setattr(captcha, "solve_sto_modal", _forbidden)
    monkeypatch.setattr(captcha, "solve_captcha_page", _forbidden)
    _gate_until_cookie(monkeypatch)

    with pytest.raises(
        ProviderVerificationRequiredError, match="BROWSER_CHALLENGE_SOLVING"
    ):
        _resolve()
    with pytest.raises(ProviderVerificationRequiredError):
        bc.fetch_challenge_page_html(EMBED, stage="VOE page")


def test_busy_browser_slots_fail_within_the_timeout(monkeypatch, solver):
    """Callers wait for a browser slot only for a bounded time."""
    monkeypatch.setattr(bc, "MAX_CONCURRENCY", 1)
    monkeypatch.setattr(bc, "BROWSER_CHALLENGE_TIMEOUT_SECONDS", 0.05)
    _gate_until_cookie(monkeypatch)
    bc._slots().acquire()

    with pytest.raises(ProviderVerificationRequiredError, match="busy"):
        _resolve()
    assert solver == []


def test_redirect_on_another_origin_is_rejected(solver):
    """The browser only opens the configured catalogue's episode page."""
    with pytest.raises(UnsupportedProviderResponseError):
        bc.resolve_sto_redirect(
            "https://evil.example/r?t=x",
            episode_url=EPISODE,
            provider_name="VOE",
            language="German Dub",
            headers={},
        )
    assert solver == []


def test_challenge_page_html_comes_from_the_browser(monkeypatch):
    """VOE's DDoS-Guard page is replaced by the HTML the browser loaded."""
    import aniworld.playwright.captcha as captcha

    monkeypatch.setattr(
        captcha, "solve_captcha_page", lambda url: f"<html>player {url}</html>"
    )

    assert bc.fetch_challenge_page_html(EMBED, stage="VOE page") == (
        f"<html>player {EMBED}</html>"
    )


def test_challenge_page_still_blocked_is_reported(monkeypatch):
    """A browser that never passed DDoS-Guard yields a verification error."""
    import aniworld.playwright.captcha as captcha

    monkeypatch.setattr(
        captcha,
        "solve_captcha_page",
        lambda _url: "<title>DDoS-Guard</title>Checking your browser",
    )

    with pytest.raises(ProviderVerificationRequiredError, match="did not get past"):
        bc.fetch_challenge_page_html(EMBED, stage="VOE page")


def test_gate_document_fixture_is_classified_as_verification():
    """Guard the fixture shape the gate tests rely on."""
    from app.core.downloader.provider_policy import looks_like_verification_page

    assert looks_like_verification_page(GATE)


def test_sto_episode_passes_gate_before_extracting(monkeypatch):
    """EpisodeCompat hands its own URL and language to the gate resolver."""
    from app.core.downloader import episode as episode_module

    gate_calls: list[dict] = []

    def _resolve_gate(redirect_url, **kwargs):
        gate_calls.append({"redirect": redirect_url, **kwargs})
        return EMBED

    extracted: list[str] = []

    def _voe(*, redirect_url: str, site: str) -> str:
        extracted.append(redirect_url)
        return "https://cdn.example/master.m3u8"

    monkeypatch.setattr(bc, "resolve_sto_redirect", _resolve_gate)
    monkeypatch.setattr(
        episode_module.voe_extractor, "build_provider_headers", lambda **_k: {}
    )
    monkeypatch.setattr(
        episode_module.voe_extractor, "resolve_direct_link_from_redirect", _voe
    )
    monkeypatch.setattr(
        "app.core.downloader.sto_source.fetch_episode_provider_data",
        lambda **_kwargs: {"German Dub": {"VOE": REDIRECT}},
    )

    episode = episode_module.build_episode(
        slug="show", season=1, episode=1, site="s.to"
    )
    assert episode.get_direct_link("VOE", "German Dub").endswith("master.m3u8")
    assert gate_calls[0]["redirect"] == REDIRECT
    assert gate_calls[0]["episode_url"] == episode.link
    assert gate_calls[0]["language"] == "German Dub"
    assert extracted == [EMBED]


def test_upstream_env_defaults_cannot_enable_runtime_installs(monkeypatch):
    """aniworld's .env merge sets NO_AUTO_INSTALL=0; AniBridge overrides it."""
    import os

    import aniworld.playwright.captcha as captcha

    monkeypatch.setenv("ANIWORLD_NO_AUTO_INSTALL", "0")
    monkeypatch.setenv("ANIWORLD_CAPTCHA_MANUAL", "1")
    monkeypatch.setenv("ANIWORLD_UBLOCK", "1")
    seen: dict[str, str] = {}

    def _solve(url):
        for key in (
            "ANIWORLD_NO_AUTO_INSTALL",
            "ANIWORLD_CAPTCHA_MANUAL",
            "ANIWORLD_UBLOCK",
        ):
            seen[key] = os.environ[key]
        return f"<html>player {url}</html>"

    monkeypatch.setattr(captcha, "solve_captcha_page", _solve)
    bc.fetch_challenge_page_html(EMBED, stage="VOE page")

    assert seen == {
        "ANIWORLD_NO_AUTO_INSTALL": "1",
        "ANIWORLD_CAPTCHA_MANUAL": "0",
        "ANIWORLD_UBLOCK": "0",
    }


def test_video_host_challenge_is_not_treated_as_the_sto_gate(monkeypatch, solver):
    """A DDoS-Guard page on VOE behind /r?t= goes to the video-host flow.

    The Serienstream solver must not start, and Serienstream must not be
    paused, because the gate itself was passed.
    """

    def _fetch(url, *, stage, headers, timeout_seconds):
        del url, headers, timeout_seconds
        raise ProviderVerificationRequiredError(
            "challenge", stage=stage, host="voe.sx", url=EMBED
        )

    monkeypatch.setattr(bc, "fetch_verified_response", _fetch)

    assert _resolve() == EMBED
    assert solver == []
    assert "serienstream.to" not in bc._cooldown_until


@pytest.mark.parametrize(
    ("url", "allowed"),
    [
        ("https://voe.sx/e/abc", True),
        ("wss://challenges.example/ws", True),
        ("data:text/html,hi", True),
        ("blob:https://voe.sx/123", True),
        ("http://127.0.0.1:8000/", False),
        ("http://localhost/", False),
        ("http://192.168.1.29/api", False),
        ("http://[::1]/", False),
        ("file:///etc/passwd", False),
        ("chrome://settings", False),
    ],
)
def test_browser_requests_must_target_public_hosts(monkeypatch, url, allowed):
    """Chromium gets the same public-host policy as the HTTP transport."""
    from app.core.downloader import provider_policy

    def _public(host):
        return host in {"voe.sx", "challenges.example"}

    monkeypatch.setattr(bc, "host_is_public", _public)
    assert bc._browser_url_allowed(url, {}) is allowed
    # The real check agrees for literal private addresses (no DNS needed).
    if url.startswith(("http://127.", "http://192.168.", "http://[::1]")):
        assert not provider_policy.host_is_public(urlparse_host(url))


def urlparse_host(url: str) -> str:
    from urllib.parse import urlparse

    return urlparse(url).hostname or ""


class _FakeRoute:
    def __init__(self, url: str) -> None:
        self.request = type("Req", (), {"url": url})()
        self.outcome: str | None = None

    def fallback(self) -> None:
        self.outcome = "fallback"

    def abort(self, error_code=None) -> None:
        self.outcome = f"abort:{error_code}"


class _FakeContext:
    def __init__(self) -> None:
        self.routes: list[tuple[str, object]] = []

    def route(self, pattern, handler) -> None:
        self.routes.append((pattern, handler))


def test_guard_aborts_private_redirect_targets(monkeypatch):
    """Every request in the context is checked, including redirect hops."""
    monkeypatch.setattr(bc, "host_is_public", lambda host: host == "voe.sx")
    context = _FakeContext()
    bc._guard_browser_context(context)
    [(pattern, handler)] = context.routes
    assert pattern == "**/*"

    public, private = _FakeRoute(EMBED), _FakeRoute("http://127.0.0.1:8000/")
    handler(public)
    handler(private)
    assert public.outcome == "fallback"
    assert private.outcome == "abort:blockedbyclient"


def test_every_aniworld_browser_context_gets_the_guard(monkeypatch):
    """The wrapped launcher guards each new context, and wraps only once."""
    import aniworld.playwright.captcha as captcha

    contexts: list[_FakeContext] = []
    launches: list[dict] = []

    class _Chromium:
        executable_path = "/opt/chrome"

        def launch(self, **options):
            launches.append(options)
            return "browser"

    def _launch(runtime, offscreen=False):
        del offscreen
        # aniworld reads the path and launches through runtime.chromium.
        assert runtime.chromium.executable_path == "/opt/chrome"
        runtime.chromium.launch(headless=False, args=["--x"])
        context = _FakeContext()
        contexts.append(context)
        return type("Handle", (), {"context": context, "close": lambda self: None})()

    monkeypatch.setattr(captcha, "_launch_browser_context", _launch)
    monkeypatch.setattr(
        bc.browser_proxy, "proxy_server_url", lambda: "http://127.0.0.1:9"
    )
    bc._install_navigation_guard()
    bc._install_navigation_guard()
    runtime = type("Runtime", (), {"chromium": _Chromium()})()
    captcha._launch_browser_context(runtime, offscreen=True)

    assert getattr(captcha._launch_browser_context, "_anibridge_guarded", False)
    assert len(contexts) == 1 and len(contexts[0].routes) == 1
    [options] = launches
    assert options["proxy"] == {"server": "http://127.0.0.1:9"}
    assert options["args"][0] == "--x"
    assert (
        "--force-webrtc-ip-handling-policy=disable_non_proxied_udp" in (options["args"])
    )


def test_browser_is_not_started_without_the_guard(monkeypatch):
    """If aniworld drops its launcher hook, no unguarded browser runs."""
    import aniworld.playwright.captcha as captcha

    started: list[str] = []
    monkeypatch.delattr(captcha, "_launch_browser_context")
    monkeypatch.setattr(
        captcha, "solve_captcha_page", lambda url: started.append(url) or "x"
    )

    with pytest.raises(ProviderVerificationRequiredError, match="unguarded"):
        bc.fetch_challenge_page_html(EMBED, stage="VOE page")
    assert started == []


def test_host_lock_wait_is_bounded(monkeypatch, solver):
    """A request waits for at most one running solve on the same host."""
    import time

    monkeypatch.setattr(bc, "BROWSER_CHALLENGE_TIMEOUT_SECONDS", 0.05)
    monkeypatch.setattr(bc, "_SOLVE_OVERHEAD_SECONDS", 0.05)
    lock = bc._host_lock("serienstream.to")
    lock.acquire()  # another thread's solve that never finishes
    try:
        started = time.monotonic()
        with pytest.raises(ProviderVerificationRequiredError, match="still running"):
            bc._solve_sto_gate(
                episode_url=EPISODE,
                redirect_url=REDIRECT,
                provider_name="VOE",
                language="German Dub",
                seen_generation=0,
            )
        assert time.monotonic() - started < 1
    finally:
        lock.release()
    assert solver == []
