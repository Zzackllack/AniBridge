"""Opt-in browser fallback for provider verification challenges.

AniBridge's default transport never starts a browser. When
``BROWSER_CHALLENGE_SOLVING`` is enabled, two specific challenges are handed to
the browser helpers of the bundled ``aniworld`` package (Patchright Chromium,
headed; aniworld starts Xvfb when no display exists):

* Serienstream's redirect gate. ``/r?t=...`` answers with a ``frameBridge``
  document until the episode page's player modal passed its ALTCHA/Turnstile
  check. ``aniworld.playwright.captcha.solve_sto_modal`` passes it and returns
  the provider URL. The browser's cookies for that exact host are kept, so
  later redirects on the same host resolve over AniBridge's plain transport
  until the session expires; only then is the browser used again.
* VOE's DDoS-Guard page. Its clearance is not accepted by HTTP clients, so
  ``aniworld.playwright.captcha.solve_captcha_page`` returns the HTML the
  browser loaded and the regular VOE decoder reads that instead.

Concurrency: aniworld runs one browser at a time behind a process-wide lock.
AniBridge lets at most ``MAX_CONCURRENCY`` callers queue for it, each for a
bounded time, and collapses concurrent gate hits on one host into one solve.
"""

from __future__ import annotations

from dataclasses import dataclass
import os
import threading
import time
from typing import Callable, Mapping, Optional, TypeVar
from urllib.parse import urlparse

from loguru import logger

from app.config import (
    BROWSER_CHALLENGE_SOLVING,
    BROWSER_CHALLENGE_TIMEOUT_SECONDS,
    MAX_CONCURRENCY,
    PROVIDER_CHALLENGE_BACKOFF_SECONDS,
    PROVIDER_REDIRECT_RETRIES,
    PROVIDER_REDIRECT_TIMEOUT_SECONDS,
)
from app.core.downloader import browser_proxy
from app.core.downloader.errors import (
    ProviderResolutionError,
    ProviderTransportError,
    ProviderVerificationRequiredError,
    UnsupportedProviderResponseError,
)
from app.core.downloader.provider_policy import (
    describe_url,
    fetch_verified_response,
    host_is_public,
    looks_like_verification_page,
)
from app.utils.aniworld_compat import prepare_aniworld_home

__all__ = [
    "clearance_headers",
    "fetch_challenge_page_html",
    "is_enabled",
    "resolve_sto_redirect",
]

_T = TypeVar("_T")

# s.to labels its player buttons in German; AniBridge uses English names.
_STO_LANGUAGE_LABELS = {"German Dub": "Deutsch", "English Dub": "Englisch"}
# Allowance on top of BROWSER_CHALLENGE_TIMEOUT_SECONDS for one solve's
# browser start-up and page loads (aniworld's page load limit is 30 s).
_SOLVE_OVERHEAD_SECONDS = 60

DISABLED_HINT = (
    "Set BROWSER_CHALLENGE_SOLVING=true with a browser-enabled image "
    "(ANIBRIDGE_BROWSER=true) to let AniBridge pass it automatically."
)


@dataclass(frozen=True, slots=True)
class _Clearance:
    """Browser cookies for one host, as ``(name, value, expires_at)``."""

    cookies: tuple[tuple[str, str, Optional[float]], ...]
    user_agent: Optional[str]


_state_lock = threading.Lock()
_clearances: dict[str, _Clearance] = {}
_generations: dict[str, int] = {}
_host_locks: dict[str, threading.Lock] = {}
_cooldown_until: dict[str, float] = {}
_browser_slots: Optional[threading.BoundedSemaphore] = None


def is_enabled() -> bool:
    """Return whether operators opted into browser challenge solving."""
    return BROWSER_CHALLENGE_SOLVING


def _hostname(url: str) -> str:
    return (urlparse(url).hostname or "").lower()


def _host_lock(host: str) -> threading.Lock:
    with _state_lock:
        return _host_locks.setdefault(host, threading.Lock())


def _slots() -> threading.BoundedSemaphore:
    global _browser_slots
    with _state_lock:
        if _browser_slots is None:
            _browser_slots = threading.BoundedSemaphore(max(1, MAX_CONCURRENCY))
        return _browser_slots


def _generation(host: str) -> int:
    with _state_lock:
        return _generations.get(host, 0)


def clearance_headers(url: str) -> dict[str, str]:
    """Return browser cookies and User-Agent stored for this URL's exact host.

    Cookies are never sent to another host. Expired cookies are dropped.
    """
    host = _hostname(url)
    now = time.time()
    with _state_lock:
        clearance = _clearances.get(host)
        if clearance is None:
            return {}
        live = [
            (name, value)
            for name, value, expires in clearance.cookies
            if expires is None or expires > now
        ]
        if not live:
            _clearances.pop(host, None)
            return {}
    headers = {"Cookie": "; ".join(f"{name}={value}" for name, value in live)}
    if clearance.user_agent:
        headers["User-Agent"] = clearance.user_agent
    return headers


def _discard_clearance(host: str, generation: int) -> None:
    """Forget cookies that no longer pass the gate, unless already replaced."""
    with _state_lock:
        if _generations.get(host, 0) == generation:
            _clearances.pop(host, None)


def _store_clearance_from_aniworld(host: str) -> None:
    """Keep cookies aniworld copied from the browser, scoped to ``host``.

    aniworld exports the browser context's cookies into its shared
    ``aniworld.config.GLOBAL_SESSION`` after every solve.
    """
    import aniworld.config as aniworld_config  # type: ignore

    session = aniworld_config.GLOBAL_SESSION
    cookies: list[tuple[str, str, Optional[float]]] = []
    for cookie in session.cookies:
        domain = (cookie.domain or "").lstrip(".").lower()
        if not domain or cookie.is_expired():
            continue
        if host != domain and not host.endswith("." + domain):
            continue
        expires = float(cookie.expires) if cookie.expires else None
        cookies.append((cookie.name, cookie.value or "", expires))

    user_agent = session.headers.get("User-Agent")
    with _state_lock:
        _generations[host] = _generations.get(host, 0) + 1
        if cookies:
            _clearances[host] = _Clearance(tuple(cookies), user_agent)
        else:
            _clearances.pop(host, None)
    logger.info(
        "Stored {} browser cookie(s) for {}",
        len(cookies),
        describe_url(f"https://{host}"),
    )


def _verification_error(
    message: str, *, stage: str, host: Optional[str]
) -> ProviderVerificationRequiredError:
    return ProviderVerificationRequiredError(
        message,
        stage=stage,
        host=host,
        retry_after_seconds=PROVIDER_CHALLENGE_BACKOFF_SECONDS,
    )


def _apply_browser_policy() -> None:
    """Pin aniworld's browser settings right before every solve.

    These are assigned, not defaulted: importing ``aniworld.config`` merges
    upstream's ``.env.example`` into ``os.environ`` (e.g.
    ``ANIWORLD_NO_AUTO_INSTALL=0``), so earlier values cannot be trusted.
    """
    # Never download Chromium/uBlock or run sudo/apt from a request thread;
    # the image provisions the browser (ANIBRIDGE_BROWSER=true).
    os.environ["ANIWORLD_NO_AUTO_INSTALL"] = "1"
    os.environ["ANIWORLD_UBLOCK"] = "0"
    # Unattended only: manual mode would wait for a human to click.
    os.environ["ANIWORLD_CAPTCHA_MANUAL"] = "0"
    os.environ["ANIWORLD_CAPTCHA_TIMEOUT"] = str(BROWSER_CHALLENGE_TIMEOUT_SECONDS)


_NETWORK_SCHEMES = frozenset({"http", "https", "ws", "wss"})
_LOCAL_SCHEMES = frozenset({"about", "blob", "data"})


def _browser_url_allowed(url: str, cache: dict[str, bool]) -> bool:
    """Whether Chromium may request ``url``.

    Mirrors the HTTP transport's policy: network requests must target hosts
    that resolve only to public addresses. ``cache`` holds one browser
    session's per-host answers.
    """
    parsed = urlparse(url)
    scheme = parsed.scheme.lower()
    if scheme in _LOCAL_SCHEMES:
        return True
    host = (parsed.hostname or "").lower()
    if scheme not in _NETWORK_SCHEMES or not host:
        return False
    if host not in cache:
        cache[host] = host_is_public(host)
    return cache[host]


def _guard_browser_context(context) -> None:
    """Abort every browser request to a non-public address.

    Covers navigations, redirects, subframes and subresources of all pages
    in the context, not only the first URL. Allowed requests fall through
    unchanged (``fallback``), so Patchright's own handling still applies.
    """
    cache: dict[str, bool] = {}
    reported: set[str] = set()

    def _handle(route) -> None:
        url = route.request.url
        if _browser_url_allowed(url, cache):
            route.fallback()
            return
        origin = describe_url(url)
        if origin not in reported:  # e.g. DNS-blocked ad hosts repeat a lot
            reported.add(origin)
            logger.warning(
                "Blocked browser request to a non-public address: {}", origin
            )
        route.abort("blockedbyclient")

    context.route("**/*", _handle)


class _ProxiedChromium:
    """Patchright ``BrowserType`` that launches through the browser proxy."""

    def __init__(self, chromium, proxy_url: str) -> None:
        self._chromium = chromium
        self._proxy_url = proxy_url

    def __getattr__(self, name: str):
        return getattr(self._chromium, name)

    def _with_proxy(self, options: dict) -> dict:
        options["proxy"] = {"server": self._proxy_url}
        # WebRTC UDP would otherwise reach addresses directly, past the proxy.
        options["args"] = [
            *(options.get("args") or []),
            "--force-webrtc-ip-handling-policy=disable_non_proxied_udp",
        ]
        return options

    def launch(self, **options):
        return self._chromium.launch(**self._with_proxy(options))

    def launch_persistent_context(self, user_data_dir, **options):
        return self._chromium.launch_persistent_context(
            user_data_dir, **self._with_proxy(options)
        )


class _ProxiedRuntime:
    """Patchright runtime whose ``chromium`` always uses the browser proxy."""

    def __init__(self, runtime, proxy_url: str) -> None:
        self._runtime = runtime
        self.chromium = _ProxiedChromium(runtime.chromium, proxy_url)

    def __getattr__(self, name: str):
        return getattr(self._runtime, name)


def _install_navigation_guard() -> None:
    """Confine every aniworld browser to public addresses.

    aniworld creates its browser inside its helpers, so its launcher is
    wrapped: Chromium is launched through ``browser_proxy`` (enforces the
    policy for every connection, including redirect hops, which Playwright
    routes never see), and each context also gets ``_guard_browser_context``
    for fast, logged blocks. If aniworld stops exposing the launcher, fail
    closed: no unguarded browser is started.
    """
    import aniworld.playwright.captcha as captcha  # type: ignore

    with _state_lock:
        launch = getattr(captcha, "_launch_browser_context", None)
        if launch is None:
            raise RuntimeError(
                "aniworld.playwright.captcha._launch_browser_context is "
                "missing; refusing to start an unguarded browser"
            )
        if getattr(launch, "_anibridge_guarded", False):
            return

        def _guarded_launch(runtime, offscreen=False):
            proxied = _ProxiedRuntime(runtime, browser_proxy.proxy_server_url())
            handle = launch(proxied, offscreen=offscreen)
            try:
                _guard_browser_context(handle.context)
            except Exception:
                handle.close()
                raise
            return handle

        _guarded_launch._anibridge_guarded = True  # type: ignore[attr-defined]
        captcha._launch_browser_context = _guarded_launch


def _mark_failed(host: str) -> None:
    """Pause browser attempts for ``host`` after a failed verification."""
    with _state_lock:
        _cooldown_until[host] = time.monotonic() + PROVIDER_CHALLENGE_BACKOFF_SECONDS


def _run_browser(stage: str, host: str, solve: Callable[[], _T]) -> _T:
    """Run one aniworld browser helper under AniBridge's resource policy."""
    if not is_enabled():
        raise _verification_error(
            f"{stage} requires browser verification, which is disabled. "
            + DISABLED_HINT,
            stage=stage,
            host=host,
        )
    with _state_lock:
        paused_for = _cooldown_until.get(host, 0.0) - time.monotonic()
    if paused_for > 0:
        # One failed browser attempt must not turn into one per episode.
        raise _verification_error(
            f"{stage}: browser verification failed recently; "
            f"retrying in {paused_for:.0f}s.",
            stage=stage,
            host=host,
        )

    prepare_aniworld_home()
    _apply_browser_policy()

    slots = _slots()
    if not slots.acquire(timeout=BROWSER_CHALLENGE_TIMEOUT_SECONDS):
        raise _verification_error(
            f"{stage}: all browser verification slots stayed busy.",
            stage=stage,
            host=host,
        )
    started = time.monotonic()
    try:
        logger.info(
            "Opening browser for {} at {}", stage, describe_url(f"https://{host}")
        )
        _install_navigation_guard()
        return solve()
    except ProviderResolutionError:
        _mark_failed(host)
        raise
    except Exception as exc:
        # e.g. Chromium or Xvfb not installed, or Chromium crashed.
        _mark_failed(host)
        raise _verification_error(
            f"{stage}: browser verification failed ({type(exc).__name__}: {exc})",
            stage=stage,
            host=host,
        ) from exc
    finally:
        slots.release()
        logger.info(
            "Browser for {} finished after {:.1f}s",
            stage,
            time.monotonic() - started,
        )


def _solve_sto_gate(
    *,
    episode_url: str,
    redirect_url: str,
    provider_name: str,
    language: str,
    seen_generation: int,
) -> Optional[str]:
    """Pass the redirect gate in a browser and return the provider URL.

    Returns ``None`` without opening a browser when another thread stored
    fresh cookies after the caller saw the gate; the caller then retries.
    """
    host = _hostname(redirect_url)
    lock = _host_lock(host)
    # Wait for at most one solve already running for this host.
    if not lock.acquire(
        timeout=BROWSER_CHALLENGE_TIMEOUT_SECONDS + _SOLVE_OVERHEAD_SECONDS
    ):
        raise _verification_error(
            "Serienstream redirect gate: another browser verification for this "
            "host is still running.",
            stage="Serienstream redirect gate",
            host=host,
        )
    try:
        if _generation(host) != seen_generation:
            return None

        def _solve() -> Optional[str]:
            from aniworld.playwright.captcha import solve_sto_modal  # type: ignore

            return solve_sto_modal(
                episode_url,
                provider_name,
                _STO_LANGUAGE_LABELS.get(language, language),
                redirect_url=redirect_url,
            )

        provider_url = _run_browser("Serienstream redirect gate", host, _solve)
        provider_host = _hostname(provider_url or "")
        reached_provider = bool(
            provider_url
            and urlparse(provider_url).scheme == "https"
            and provider_host
            and provider_host != host
            and host_is_public(provider_host)
        )
        if reached_provider:
            try:
                _store_clearance_from_aniworld(host)
            except Exception as exc:  # cookies are an optimization only
                logger.warning("Could not keep browser cookies: {}", exc)
        else:
            _mark_failed(host)
    finally:
        lock.release()

    if not reached_provider:
        raise _verification_error(
            "Serienstream redirect gate: the browser did not reach a video host "
            f"within {BROWSER_CHALLENGE_TIMEOUT_SECONDS}s.",
            stage="Serienstream redirect gate",
            host=host,
        )
    return provider_url


def resolve_sto_redirect(
    redirect_url: str,
    *,
    episode_url: str,
    provider_name: str,
    language: str,
    headers: Mapping[str, str],
) -> str:
    """Follow a Serienstream ``/r?t=`` link, passing its gate if needed.

    Plain HTTP (with stored cookies for this host) is tried first. Only a
    recognized verification page opens the browser.

    Returns:
        The final URL: normally the video host's embed URL.
    """
    host = _hostname(redirect_url)
    stage = f"{provider_name} redirect"
    if _hostname(episode_url) != host:
        raise UnsupportedProviderResponseError(
            f"{stage}: episode and redirect are on different origins.",
            stage=stage,
            host=host,
        )

    transport_failures = 0
    gate_attempts = 0
    while True:
        generation = _generation(host)
        cookies = clearance_headers(redirect_url)
        try:
            response = fetch_verified_response(
                redirect_url,
                stage=stage,
                headers={**headers, **cookies},
                timeout_seconds=PROVIDER_REDIRECT_TIMEOUT_SECONDS,
            )
            return str(response.url)
        except ProviderTransportError:
            transport_failures += 1
            if transport_failures > PROVIDER_REDIRECT_RETRIES:
                raise
            continue
        except ProviderVerificationRequiredError as exc:
            challenged_url = exc.url or redirect_url
            if _hostname(challenged_url) != host:
                # The redirect worked; the video host (e.g. VOE's DDoS-Guard)
                # is challenging. That is not the Serienstream gate: hand the
                # URL to the video-host flow, which has its own handling.
                return challenged_url
            gate_attempts += 1
            if gate_attempts > 2:
                raise _verification_error(
                    f"{stage} is still gated after browser verification.",
                    stage=stage,
                    host=host,
                ) from None
            if cookies:
                _discard_clearance(host, generation)

        provider_url = _solve_sto_gate(
            episode_url=episode_url,
            redirect_url=redirect_url,
            provider_name=provider_name,
            language=language,
            seen_generation=generation,
        )
        if provider_url:
            return provider_url


def fetch_challenge_page_html(url: str, *, stage: str) -> str:
    """Return the page HTML a browser gets after passing its challenge."""
    host = _hostname(url)
    if urlparse(url).scheme != "https" or not host or not host_is_public(host):
        raise UnsupportedProviderResponseError(
            f"{stage}: refusing to open a browser for a non-public URL.",
            stage=stage,
            host=host or None,
        )

    def _solve() -> str:
        from aniworld.playwright.captcha import solve_captcha_page  # type: ignore

        return solve_captcha_page(url) or ""

    html = _run_browser(stage, host, _solve)
    if not html or looks_like_verification_page(html):
        _mark_failed(host)
        raise _verification_error(
            f"{stage}: the browser did not get past the challenge within "
            f"{BROWSER_CHALLENGE_TIMEOUT_SECONDS}s.",
            stage=stage,
            host=host,
        )
    return html
