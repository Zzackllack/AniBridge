---
title: AniWorld
outline: deep
---

# AniWorld Provider

<div class="provider-banner">
  <img src="./img/aniworld.png" alt="AniWorld banner image" title="AniWorld provider banner" width="900" height="550" />
</div>

::: danger Legal And Jurisdiction Notice
Before enabling this provider, read the [Legal and Compliance
overview](/legal).  
You are responsible for ensuring that access, automation, and downloads are legal in your jurisdiction and allowed by the third-party service terms.
:::

If you are setting up AniBridge for anime workflows, AniWorld is one of the main provider options.

## Quick User Summary

AniWorld (formerly AniCloud) is a German-language anime-focused platform. For most users, it is known for German Dub and German Sub availability, with some English-sub entries depending on title and hoster.

## Background And History

- **Early 2021** – Popular unofficial anime streaming sites like Anime4You shut down, creating demand for alternatives.  [firmenbild.com](https://firmenbild.com/firma/aniworld-to/)
- **Feb 2021** – AniCloud (also referred to as Animecloud) appears as a new anime streaming/aggregation site.  [AniWorld - Support](https://aniworld.to/support/frage/was-is-mit-der-alten-website-passiert)
- **7 April 2022** – Official announcement that AniCloud rebrands to **AniWorld**, with domain migration to AniWorld.to.  [AniWorld - Support](https://aniworld.to/support/frage/neu-aniworld-alt-anicloud)
- **Oct 2023** – AniWorld site updates legal and terms pages under the AniWorld brand.  [AniWorld - Regeln](https://aniworld.to/support/regeln)
- **Dec 2024** – Media coverage highlights AniWorld’s prominence and legality questions.  [GIGA](https://www.giga.de/artikel/aniworld-ist-der-streamingdienst-legal-oder-illegal--5j3c64qfjm)

Because branding and domains in this ecosystem can change quickly, treat these details as point-in-time context.

## What You Can Expect In AniBridge

- Legacy mode resolves AniWorld series slugs from your Sonarr/Prowlarr queries
  during each search.
- Query mode searches previously collected AniWorld metadata. It uses canonical
  episode mappings when the collector publishes them and native AniWorld
  numbering otherwise.
- Episode checks are performed per season/episode and language.
- Release names are generated so *arr tools can parse episodes more reliably.
- AniWorld lists movies and specials under season zero. AniBridge uses metadata to match them to Sonarr episodes.

AniBridge does not convert Sonarr "Anime/Absolute" requests into AniWorld
seasons/episodes. Sonarr must send coordinates that match the source or a
published mapping. See [Catalog Query Mode](/guide/catalog-query#numbering-and-id-matching).

## Practical Notes For Setup

- Provider key in config: `aniworld.to`
- Current title links use `/anime/<slug>`. AniBridge still recognizes `/anime/stream/<slug>` in saved grabs and catalog records.
- If you pinned `ANIWORLD_ALPHABET_URL` to the old `/animes-alphabet` page, remove the override or change the path to `/animes?by=alpha`.
- AniBridge can pull title index data from a live alphabet URL or a local HTML fallback.
- Default language candidates in AniBridge:
  - `German Dub`
  - `German Sub`
  - `English Sub`

## Specials Handling

AniBridge includes dedicated mapping logic for AniWorld specials.  
When AniWorld source numbering differs from Sonarr metadata numbering, AniBridge can:

- probe/download with AniWorld source coordinates
- still emit Sonarr-facing alias numbering in release names

This behavior reduces import mismatches for specials and extras.

## Configuration

Common environment variables:

- `CATALOG_SITES` (include `aniworld.to` to enable)
- `ANIWORLD_BASE_URL`
- `ANIWORLD_ALPHABET_URL`
- `ANIWORLD_ALPHABET_HTML`
- `ANIWORLD_TITLES_REFRESH_HOURS`
- `ANIWORLD_INSTALL_FOLDER` (defaults to `DATA_DIR/aniworld` for isolated
  upstream configuration)
- `CATALOG_MODE=query` plus collector settings for metadata-backed search

Related specials-mapping controls are documented in:

- [Environment](/api/environment)

## Things To Keep In Mind

- AniBridge does not control AniWorld uptime, layout changes, or regional blocking.
- VOE resolution uses the installed upstream HTML decoder through AniBridge's
  bounded verified transport. It does not invoke upstream browser solving.
- AniWorld-side changes can temporarily affect search quality or episode resolution.
- The legal situation and site terms may change. Re-check them regularly.
