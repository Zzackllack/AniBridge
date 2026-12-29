---
title: Quickstart
outline: deep
---

# Quickstart

For a local catalog, see [Self-host the v3 preview](/guide/household). The stable `latest` image remains on v2.

Get AniBridge running in minutes. Pick one of the methods below.

## Video walkthrough

<div style="position: relative; width: 100%; padding-top: 56.25%;">
  <iframe
    src="https://www.youtube.com/embed/gbc24WHm7U4"
    title="AniBridge Quickstart Video"
    frameborder="0"
    allow="accelerometer; autoplay; clipboard-write; encrypted-media; gyroscope; picture-in-picture; web-share"
    referrerpolicy="strict-origin-when-cross-origin"
    allowfullscreen
    style="position: absolute; inset: 0; width: 100%; height: 100%;"
  ></iframe>
</div>

::: danger Legal & Ethics
Read the short [Legal and Compliance overview](/legal) before continuing.
AniBridge does not host or provide content. You are responsible for compliance
with laws and site terms in your jurisdiction.
:::

## Option A — Docker (recommended)

The simplest and most reliable way to run AniBridge.

### Minimal Compose

V3 previews require working process-lock exclusion for writable state. Docker
Desktop Mac bind mounts can accept conflicting `flock` owners; these builds
refuse to start on such storage. Use a Docker named volume for `/data` and keep
downloads separately mounted. For an existing installation, first prepare and
verify a stopped-writer SQLite backup including WAL data; changing a mount alone
would hide the existing database. Deleting a lock file cannot fix the filesystem.

```yaml
services:
  anibridge:
    image: ghcr.io/zzackllack/anibridge:latest
    container_name: anibridge
    ports:
      - "8000:8000"   # host:container
    environment:
      - QBIT_PUBLIC_SAVE_PATH=/downloads
    volumes:
      - ./downloads:/data/downloads   # host path → container path
      - ./data:/data                        # DB, logs
```

Verify:

```bash
docker compose up -d
curl -sS http://localhost:8000/health
# {"status":"ok"}
```

::: tip Sonarr/Prowlarr URLs

- Torznab: `http://anibridge:8000/torznab/api`
- qBittorrent base: `http://anibridge:8000/`
- If `QBIT_USERNAME` / `QBIT_PASSWORD` / `QBIT_SESSION_SECRET` are set, use those
  credentials in the qBittorrent download client. Otherwise any credentials work
  on a trusted private network.
:::

::: warning Stable vs preview
Stable release images (`ghcr.io/zzackllack/anibridge:latest` and version tags) are
cut from `main` and keep legacy search as the default. Catalog query
mode is developed on the `v3` branch and published through separate preview image
packages. Preview images are not
stable releases; pin them by digest. Do not assume a stable image already contains
the query work.
:::

### With Gluetun (VPN sidecar)

Recommended for privacy and stability. AniBridge shares the VPN network namespace and is exposed via Gluetun’s port mapping.

```yaml
services:
  gluetun:
    image: qmcgaw/gluetun:latest
    container_name: gluetun
    cap_add: ["NET_ADMIN"]
    ports:
      - "8001:8001/tcp"   # expose AniBridge through the VPN container
    environment:
      # Fill according to the Gluetun docs for your provider
      - VPN_SERVICE_PROVIDER=custom     # or your provider name
      - VPN_TYPE=wireguard              # or openvpn
      - WIREGUARD_PRIVATE_KEY=...       # required for WireGuard
      - WIREGUARD_ADDRESSES=10.64.0.2/32
      # - SERVER_COUNTRIES=...         # example for provider selection

  anibridge:
    image: ghcr.io/zzackllack/anibridge:latest
    container_name: anibridge
    network_mode: "service:gluetun"   # route all traffic via Gluetun
    environment:
      # Gluetun's control server already uses port 8000 in this namespace
      - ANIBRIDGE_PORT=8001
      - QBIT_PUBLIC_SAVE_PATH=/downloads
    volumes:
      - ./downloads:/data/downloads
      - ./data:/data
    healthcheck:
      test: ["CMD", "curl", "--fail", "--silent", "http://localhost:8001/health"]
      interval: 30s
      timeout: 5s
      retries: 3
```

::: warning Port collisions inside VPN namespace
Gluetun's HTTP control server listens on port `8000` by default. Containers
sharing Gluetun's network namespace cannot also bind that port, so the example
configures AniBridge to use `8001`. Every app sharing the namespace must listen
on a unique internal port.
:::

## Option B — Bare metal (prebuilt releases)

Download the binary for your OS/arch from GitHub Releases and run it.

```bash
# macOS (Apple Silicon example)
curl -L -o anibridge.tar.gz \
  "https://github.com/zzackllack/AniBridge/releases/latest/download/anibridge-macos-arm64.tar.gz"
tar -xzf anibridge.tar.gz && chmod +x anibridge
./anibridge
```

Place a `.env` file next to the binary if you need to customize paths. See [Environment](/api/environment).

## Option C — Python (from source)

::: code-group

```bash [uv]
cd apps/api
uv sync --frozen
uv run python -m app.main
```

:::

The API listens on `http://localhost:8000`.

## Next Steps

- Configure Prowlarr (Torznab): `http://localhost:8000/torznab/api`
- Configure Sonarr/Radarr (qBittorrent): `http://localhost:8000/`
- Browse [Environment](/api/environment) for available settings
- See [Integrations → Sonarr](/integrations/clients/sonarr), [Integrations → Radarr](/integrations/clients/radarr ) and [Integrations → Prowlarr](/integrations/clients/prowlarr) for setup guides
- Advanced operators can review [Catalog Query Mode](/guide/catalog-query) and
  optional [Filmo movies](/integrations/providers/filmo)
