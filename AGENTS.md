# AniBridge Agent Guide

AniBridge bridges AniWorld/Serienstream/megakino catalogs to Torznab and
qBittorrent-compatible APIs. Filmo movies require explicit catalog query mode.

Essentials

- Python runtime baseline: 3.14.
- Package manager: uv for Python dependencies.
- Repo-wide: do not commit artifacts under `data/`.
- Specifications describe contracts and decisions, not a development journal.
  Keep audit reports, PR drafts, historical reviews and generated evidence local
  under `internal/local/`, regardless of Markdown/JSON format. Track only current
  contracts, concise open work, operator instructions and executable test fixtures.
- Database: SQLite with Alembic migrations in `apps/api/app/db/migrations`.
- Use of Context7 for up-to-date external documentation.
- On change of any environment variable, update `apps/api/.env.example`.
- Local priority indexing is opt-in. Share `CATALOG_DEMAND_DIR` only between
  the query API client and its own collector daemon. See
  [self-hosted setup](scripts/catalog/query_pilot/SELF_HOSTED.md).
- Keep upstream state under `ANIWORLD_INSTALL_FOLDER` (default
  `${DATA_DIR}/aniworld`); do not mutate process `HOME` for library imports.
- Keep the code vocabulary explicit: `providers/` means catalogue sites
  (`aniworld.to`, `s.to`, `megakino`, `filmo.to`), while direct video hosts belong under
  `apps/api/app/hosts/`.

Common pitfalls

- The README of this repository is not at ./README.md but at ./.github/README.md.

Non-standard commands

- Tests: `cd apps/api && pytest`
- Format: `cd apps/api && ruff format app`
- Docs build (local): `pnpm --prefix docs run build`
- Docs build (Cloudflare/wrangler): `pnpm --prefix docs install --frozen-lockfile && pnpm --prefix docs run build`

More guidance

- [Overview](internal/agents/overview.md)
- [Architecture](internal/agents/architecture.md)
- [Repository Map](internal/agents/repo-map.md)
- [Domain Models](internal/agents/domain-models.md)
- [API Contracts](internal/agents/api.md)
- [Configuration](internal/agents/configuration.md)
- [Coding Standards](internal/agents/coding-standards.md)
- [Development Workflow](internal/agents/dev-workflows.md)
- [Testing](internal/agents/testing.md)
- [Deployment](internal/agents/deployment.md)
- [Docs Site](internal/agents/docs-site.md)
- [Release & CI](internal/agents/release-ci.md)
- [Security & Legal](internal/agents/security-legal.md)
- [Onboarding & Collaboration](internal/agents/onboarding-collaboration.md)
- [References](internal/agents/references.md)

Maintenance notice

- This guide and the specification directories are not development journals.
- Update `AGENTS.md` and the relevant `internal/agents/*` files whenever changes would make agent guidance outdated.

## Household v3 previews

- Keep [AIO and split instructions](docs/src/guide/household.md) aligned with
  both pull-only Compose files in `docker/`. They intentionally share volume
  names for stopped upgrades. Use fresh project names for acceptance.
- `docker/household` is packaged in all three images. Retain the standalone
  API and worker entrypoints for legacy and remote use. Never copy test-only
  upstream hooks into a runtime image.
- Preserve the frozen household v1 configuration generator. Exercise stopped
  profile changes and both topologies with `scripts/household/switch.py`.
  See [household acceptance](internal/agents/testing.md#household-acceptance)
  for cold client tests, fixtures and evidence boundaries.
