# Making v3 the development default

The catalog foundation landed in [#170](https://github.com/Zzackllack/AniBridge/pull/170).
Use `v3` for development and `main` for stable v2 maintenance. Bring relevant
fixes forward in focused PRs. Keep historical snapshot branches out of this flow.

| Operation | Source | Result |
| --- | --- | --- |
| New development or a native stack | `v3` | Required title, test gate, review and code scanning |
| v2 maintenance | `main` | Stable fixes and dependency updates |
| Continuous GHCR build | `main` | `main`, `edge` and SHA tags on the existing API package |
| Stable release | Current `main` tip | v2 patch/minor, version tags, `latest` and release assets |
| Preview | Eligible v3 PR or push | Separate AIO, API and worker packages, no deployment |

The GitHub default controls the initial clone and PR base. Changing it neither
promotes v3 nor changes the supported release line. Major bumps are dry-run only.

## Cutover checklist

1. **Land both workflow copies.** Merge the v2 maintenance PR into `main` and
   the development stack into `v3`. Manual dispatch uses the workflow at the
   selected ref. Use only these reviewed branches for release operations.
   Confirm the title and CODEOWNERS checks run on `pull_request` without enabling
   `pull_request_target`. Check the actual required statuses on both branches.
2. **Preserve protection.** Record both tips, effective rules and bypass actors.
   Change `Main-Prot` from `~DEFAULT_BRANCH` to explicit `refs/heads/main`
   before the switch. Keep `V3 integration` on `refs/heads/v3`. Check the
   release deploy key's bypass on `main` and limit it to the release line.
   Verify the approval path for owner-authored PRs, especially with a single
   CODEOWNER. Decide whether automated Copilot review should follow the default.
3. **Rehearse.** With dry run checked, select `main` and patch, then `v3` and
   major. Confirm only preflight runs. A dry run tests planning, tests and a
   package build. It cannot verify deploy-key access, registry writes or assets.
   Never test a rejection by submitting a real release on a live branch.
4. **Check external consumers.** Keep production docs on the intended stable
   branch. Check Cloudflare previews, webhooks, deployment sources and automation
   that clones without a ref. Record the previous values and stable image digests.
5. **Switch the GitHub default to v3** only after these checks. Verify new PRs,
   CodeQL and branch protections on both lines. Confirm the scheduled stale sweep
   and QA feedback workflow now use the v3 definitions. The latter handles
   `QA / Tests` and `QA / Pylint Score` from both branches with run links only.
6. **Check dependency routing.** The default config covers API, core, worker,
   docs and Actions. Explicit `main` entries cover v2 version updates only.
   [Dependabot security updates](https://docs.github.com/en/code-security/dependabot/working-with-dependabot/dependabot-options-reference#target-branch)
   follow the default. Review advisories for v2 impact and backport fixes
   promptly, including dependencies found only on `main`.

If checks or integrations break, restore the GitHub default to `main` and
restore the recorded integration settings. Keep explicit branch protections.
Changing the default back cannot undo package or release publication.

## Separate decisions before shipping v3

- Specify v2 migration, recovery, support duration and eventual release handoff.
- Define prerelease version parsing, tags, GitHub prerelease status, release
  notes and artifact promotion before enabling any v3 release. Preserve stable
  image aliases until the explicit stable cutover.
- Verify pilot upgrades, backups, rollback, coverage and product acceptance
  against the [issue ledger](../specs/020-catalog-query-api-evaluation/ISSUES.md).
  Public catalog operation has [separate requirements](../specs/020-catalog-query-api-evaluation/PUBLIC_SERVICE.md).

## Preview containers for Coolify

Workflow: [Preview / Container Images](../../.github/workflows/preview-images.yml).
It builds the AIO, API and worker Dockerfiles for `linux/amd64` and
`linux/arm64` on native GitHub runners. The source is the actual PR head commit,
not GitHub's synthetic merge commit. Each architecture must build and import its
installed application modules with network access disabled before a combined
manifest is tagged. Provenance/SBOM metadata accompanies the images.

| Component | GHCR package | Deployment use |
| --- | --- | --- |
| AIO | `ghcr.io/zzackllack/anibridge-aio-preview` | Supervised household preview |
| API | `ghcr.io/zzackllack/anibridge-api-preview` | Disposable local AniBridge client |
| Catalog worker | `ghcr.io/zzackllack/anibridge-catalog-worker-preview` | Initializer, collector and metadata read service |

Triggers, when container inputs change:

- Same-repository PRs into `v3` or `aio/**`, including drafts: moving `pr-N` tag.
- Pushes to `v3`: moving `v3` tag.
- Pushes to `preview/**`: a Docker-normalized branch tag. A preview branch must
  contain the workflow and catalog Dockerfiles, so create it from `v3`.
- Every run also publishes `sha-<full-40-character-source-commit>`.
- Fork PRs and Dependabot events do not receive registry publication jobs. There
  is no `pull_request_target` checkout/build and no deployment trigger.

Separate package names prevent this workflow from replacing stable `latest`,
`main`, `edge` or version tags. A source tag identifies code, but a rebuild can
resolve a newer base image; **pin the manifest digest for an immutable deployment
and rollback**. The workflow summary prints the tags, source commit and manifest
information. A successful image build/import is not a substitute for full tests,
server acceptance or a release gate. A draft PR is not production-ready software.

Example inspection after a successful run:

```sh
REPAIR_COMMIT=$(git rev-parse HEAD)
API_PREVIEW="ghcr.io/zzackllack/anibridge-api-preview:sha-$REPAIR_COMMIT"
WORKER_PREVIEW="ghcr.io/zzackllack/anibridge-catalog-worker-preview:sha-$REPAIR_COMMIT"
docker buildx imagetools inspect "$API_PREVIEW"
docker buildx imagetools inspect "$WORKER_PREVIEW"
# Copy each printed sha256 manifest digest into the reviewed deployment plan.
```

New GHCR packages may initially be private. Confirm package visibility and
repository access after first publication. For private packages, configure
Coolify registry authentication with an operator-owned credential limited to
`read:packages`; the ephemeral workflow `GITHUB_TOKEN` is not a server credential.
Public visibility is a separate package-setting decision, not something this
workflow silently changes. Do not put registry credentials in compose or Git.

For the existing pilot, replace all three worker image references together and
set the initializer/collector/metadata image to the **same worker digest**. Pulling
registry images requires replacing the old local-image `pull_policy: never`
setting deliberately; preserve every other service setting. Retain the prior
local image and original compose for rollback. Update the disposable client to
its matching API digest separately. Do not deploy the worker image as the API.

The existing [local-image staging helper](../../scripts/catalog/query_pilot/stage_upgrade.py)
only accepts the previous local worker image naming convention. Do not feed it
registry refs or broaden its guard accidentally. A registry cutover needs its own
reviewed image/pull-policy patch against the then-current Coolify source, preserving
volumes, config, identities, checkpoints, retry deadlines and pre-v4 backups.
Use the [server guide](../../scripts/catalog/query_pilot/SERVER.md) for backup,
publication, validation and rollback sequencing. No preview workflow restarts the
collector, changes resource limits or routes, or schedules a bootstrap.

## References

- [GitHub default branches](https://docs.github.com/en/repositories/configuring-branches-and-merges-in-your-repository/managing-branches-in-your-repository/changing-the-default-branch)
- [GitHub workflow events](https://docs.github.com/en/actions/reference/workflows-and-actions/events-that-trigger-workflows)
- [Docker multi-platform builds](https://docs.docker.com/build/ci/github-actions/multi-platform/)
- [Container registry authentication](https://docs.github.com/en/packages/working-with-a-github-packages-registry/working-with-the-container-registry)
- [Current release/CI agent guide](../agents/release-ci.md)
