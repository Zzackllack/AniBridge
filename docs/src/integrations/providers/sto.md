---
title: S.to (SerienStream)
outline: deep
---

# S.to Provider

<div class="provider-banner">
  <img src="./img/sto.png" alt="S.to banner image" title="S.to provider banner" width="1225" height="896" />
</div>

::: danger Legal And Jurisdiction Notice
Before enabling this provider, read the [Legal and Compliance
overview](/legal).  
You are responsible for ensuring that access, automation, and downloads are legal in your jurisdiction and allowed by the third-party service terms.
:::

If you are setting up AniBridge for TV/series automation, S.to (SerienStream) is one of the supported providers.

## Quick User Summary

S.to is the short-domain branding of SerienStream and is widely used as a German-language TV/series index.

## Background And History

- **19 Jan 2015** – The project launches under the domain `SerienStream.to`, offering a dedicated index for TV series to separate itself from movie-focused portals. [Wikipedia (DE)](https://de.wikipedia.org/wiki/S.to "German Wikipedia entry for SerienStream")
- **22 Mar 2018** – The primary domain is switched to the short URL `s.to`. This rebrand becomes the site's permanent identity, though the original long domain remains active as a redirect.
- **Dec 2018** – First major ISP blocks occur in Austria (specifically T-Mobile Austria), marking the start of regulator-backed DNS blocking in the DACH region.
- **11 Mar 2021** – Operators publish the "DNS Zensur" support article, confirming that German ISPs (Telekom, Vodafone, 1&1) have begun blocking the domain following a **CUII** (Clearingstelle Urheberrecht im Internet) recommendation from Feb 2021.
- **31 Jan 2026** – Official announcement of **"Version2"**, a complete infrastructure rewrite. The update modernizes the backend while preserving user watchlists and accounts, securing the platform for the next decade.

For users, this history is useful context: domain changes, blocks, or infrastructure updates can affect setup stability even if your AniBridge config is correct.

## What You Can Expect In AniBridge

- AniBridge can resolve S.to slugs from your queries.
- It can target episodes by `(slug, season, episode)`.
- It parses available hosters and language variants from episode pages.
- It uses this data to build Torznab items and download jobs.

## Practical Notes For Setup

- Provider key in config: `s.to`
- Slugs typically follow: `/serie/<slug>`
- AniBridge can read a live alphabet page or local HTML fallback for title indexing.
- Default language candidates in AniBridge:
  - `German Dub`
  - `English Dub`

## Episode Provider Parsing (S.to v2)

AniBridge includes S.to-specific parsing for episode pages. In practical terms, this means AniBridge can discover available hosters and language options directly from the provider page:

- builds episode URLs as `/serie/<slug>/staffel-<season>/episode-<episode>`
- extracts `data-play-url`, provider name, and language metadata
- maps language IDs to AniBridge language labels
- enriches episode objects with provider/language choices used later for resolution

Episode metadata is fetched only from the configured `STO_BASE_URL`, with TLS
verification and bounded redirects. AniBridge does not inherit upstream's
automatic mirror or raw-IP fallback. If Serienstream returns a CAPTCHA or
Turnstile document, the request fails with a verification-required error;
browser solving is not part of the default runtime.

### Verification gate

Serienstream's `/r?t=...` provider links no longer redirect directly. Until
the episode page's player modal has passed its ALTCHA/Turnstile check, they
return a small `frameBridge` document instead. By default AniBridge reports
this as a verification-required error (it is not a VOE failure).

Opt in with `BROWSER_CHALLENGE_SOLVING=true` and an image built with
`--build-arg ANIBRIDGE_BROWSER=true`:

```bash
docker build -f apps/api/Dockerfile --build-arg ANIBRIDGE_BROWSER=true \
  -t anibridge:browser .
```

AniBridge then opens the episode page in the bundled aniworld package's
Chromium (headed, inside Xvfb), clicks the requested provider, lets the
check finish without user interaction and takes the provider URL. The browser's
cookies are kept for that host only and are never sent to another host, so
later episodes resolve over plain HTTP until the session expires. VOE's
DDoS-Guard page, when it appears, is handled the same way: the HTML the browser
received is decoded. Challenges that need a human (for example an hCaptcha
image puzzle) are not attempted.

Limits:

- One browser runs at a time. A request waits for at most one verification
  already running for the same host (up to `BROWSER_CHALLENGE_TIMEOUT_SECONDS`
  plus 60 s), then for a free browser slot (up to
  `BROWSER_CHALLENGE_TIMEOUT_SECONDS`); at most `MAX_CONCURRENCY` requests wait.
- One verification spends at most `BROWSER_CHALLENGE_TIMEOUT_SECONDS` on the
  challenge, plus up to about 60 s for browser start-up and page loads.
- After a failed attempt the host is paused for
  `PROVIDER_CHALLENGE_BACKOFF_SECONDS`.
- The browser can only reach public addresses. Chromium runs through a
  loopback-only proxy that applies AniBridge's public-address check to every
  connection, including redirects, so a page cannot send it to `localhost`,
  your LAN or containers sharing its network.

## Configuration

Common environment variables:

- `CATALOG_SITES` (include `s.to` to enable)
- `STO_BASE_URL`
- `STO_ALPHABET_URL`
- `STO_ALPHABET_HTML`
- `STO_TITLES_REFRESH_HOURS`

See [Environment](/api/environment) for full definitions.

## Things To Keep In Mind

- Provider markup changes can affect parser results until AniBridge is updated.
- Availability, language options, and hosters are provider-controlled and can change at any time.
- Legal and provider-policy status can change. Re-check before long-term automation.
