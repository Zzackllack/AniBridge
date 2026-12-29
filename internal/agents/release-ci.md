# Release and CI

## Scripts and Tooling

- `scripts/local_build_release.sh` — local artifact build helper.
- `scripts/local_build_release.ps1` — PowerShell equivalent.
- `scripts/release/cut_release.py` — authoritative semver bump helper used by CI.

## Build and Release

- Version source: `VERSION` file.
- Releases are cut by the `Release / Cut Release` GitHub Actions workflow.
- `Makefile` release targets are wrappers around `gh workflow run`; they do not
  create release commits or tags locally.
- Only the current tip of `main` can cut stable v2 patch/minor releases.
  The Actions form defaults to a dry run. Changing the GitHub default branch
  does not promote v3. Major bumps are rehearsal-only pending v3 release policy.
- Preflight applies the bump in the disposable checkout and refreshes the API
  lockfile offline. Real releases commit that lockfile alongside the version.
- Version bumps also update `docs/src/openapi.json` (`info.version`) and `docs/package.json` (`version`) for the docs API reference.
- Python distributions built via `uv run --with build python -m build`.
- PyInstaller builds use `apps/api/anibridge.spec` and `apps/api/hooks/hook-fake_useragent.py`.
- Release refs are created in CI only after tests and package-build preflight
  pass.
- The release workflow pushes the release commit and tag over SSH with a
  repository deploy key; it requires the Actions secrets `RELEASE_DEPLOY_KEY`
  and `RELEASE_SSH_KNOWN_HOSTS`, and that deploy key must be allowed in the
  branch ruleset bypass list for `main`.
- Gemini release notes are best-effort; the workflow falls back to GitHub's
  generated notes if Gemini is unavailable or fails.
- GitHub release publication is centralized in one job so assets and release
  notes are published atomically.

## Docs Build (Cloudflare)

Build with `pnpm --prefix docs install --frozen-lockfile` followed by
`pnpm --prefix docs run build`. Verify Cloudflare's production branch and
build settings separately before switching the GitHub default.

For Pull Request preview links in Cloudflare's native PR status comment, use
`npx wrangler versions upload` as the Cloudflare Builds deploy command and keep
`preview_urls = true` in `wrangler.toml`.

## Release Playbook

1. Run tests: `cd apps/api && pytest`.
2. Update docs as needed.
3. Dispatch `make patch` or `make minor` from a machine with
   authenticated `gh`, or run `Release / Cut Release` on `main` in GitHub with dry run unchecked.
4. For rehearsal on a feature branch, run `make release-dry-run
   RELEASE_TYPE=patch|minor|major`.
5. Verify the workflow creates the release commit, annotated tag, GitHub
   release assets, and versioned GHCR image tags.
6. Deploy docs with `wrangler publish` after a successful docs build.

## CI/CD Workflows

- `tests.yml`: runs independent frozen API/core/worker projects and installed
  core/worker wheel smoke checks, with an unconditional `Tests / Required Gate`
  for PRs into main/v3. It uploads API failure output to the workflow run
  and ignores `v*` release-tag pushes.
- `pr-test-feedback.yml`: posts or updates tool-specific pull request comments
  when `tests.yml` or `pylint-quality.yml` fails, links to the workflow run for
  logs and failure artifacts, and removes each comment once its check passes.
- `codeowners-review.yml` checks proposed patterns and owner references with
  a read-only token. Inaccessible teams produce a warning. Confirm their
  visibility and write access separately. GitHub enforces required reviews.
- `pylint-quality.yml`: enforces the pylint score gate on branch pushes and pull
  requests, uploads failure output to the workflow run, and ignores `v*`
  release-tag pushes.
- `format-and-run.yml`: runs check-only API Ruff lint/format validation with
  read-only permissions. It never commits, rebases or pushes a reviewed branch.
- `pr-title-conventional.yml` runs the required `Conventional Commit Title`
  check without token permissions. Both CQ checks use `pull_request` and
  report failures directly in Checks without writing PR comments.
- `publish.yml`: builds and pushes continuous-delivery GHCR images from `main`
  only.
- `cut-release.yml`: authoritative release workflow that validates `main`,
  creates the release commit and tag in CI, builds release artifacts, publishes
  versioned GHCR images, and creates the GitHub release.
- `release-on-tag.yml` requires a v2 tag, matching release subject and commit
  reachable from a freshly fetched `main`. When the workflow runs it removes
  invalid tags, including blob and tree targets, only if the inspected object
  is unchanged. Git errors leave tags intact for investigation.
  Use a tag ruleset to enforce who may create tags. Run the offline regression
  checks with `uv run .github/scripts/test_workflow_guards.py` (Git and Node).

## v3 integration and preview images

`v3` is the development base. `main` remains the stable v2 release source.
Follow [the transition checklist](../releases/v3-transition.md) before changing
the GitHub default, branch rules, release policy or image channels.

`preview-images.yml` publishes separate AIO/API/worker GHCR preview packages for
same-repository PRs into `v3` or `aio/**` and pushes to `v3`/`preview/**`, using native AMD64
and ARM64 runners. It checks installed imports, then runs the host-side role
smokes with read-only package access before tagging combined manifests by full SHA plus a moving PR/branch alias. Forks
and Dependabot events cannot publish. Pin digests for deployments; this workflow
does not deploy or update stable images.

## v3 required checks

The `v3` copy of `tests.yml` accepts branch pushes and PRs targeting
`main`, `v3` or `aio/**`, without path filters. It runs independent frozen API, core
and worker projects. The workflow on the stable v2 branch has its own path
filters and API-only suite.

Core/worker jobs build and import installed wheels. `Tests / Required Gate`
always runs and requires all projects and native AMD64/ARM64 AIO/API/worker image
smoke builds to succeed.
Smoke builds use read-only permissions, no registry login, no publication, no
path/actor exclusions and no saved checkout credentials, including fork and
Dependabot PRs. They check the tested checkout's source label and installed
imports offline. PR smoke builds test GitHub's merge revision; published preview
images separately identify the PR head. Verify hosted results against the selected
head; historical run reports belong under ignored `internal/local/`.
Native API image jobs also run the complete behavioral suite as UID 1000 at
2 CPU/2 GiB, without network, using the image's locked dependencies and FFmpeg.
The reviewed checkout is mounted read-only for test sources; writable scratch
stays inside the ephemeral container. The ordinary API job installs FFmpeg so
generated-media checks cannot silently skip merely because the runner lacks it.
Both native worker image jobs also run full core/worker suites against installed
packages with the same Linux-local scratch/resource boundaries. These image
behavior checks are required dependencies of the aggregate gate, not deployments.
Effective v3 protection requires both `Conventional Commit Title` and
`Tests / Required Gate` from GitHub Actions. The aggregate gate rejects failed,
cancelled or skipped dependencies; path-filtered publishing checks cannot replace
it. Existing review, code-scanning and bypass rules remain separate constraints.

Ruff uses check-only lint and format jobs. Workflow permissions are contents:read,
checkout persists no credentials, and main/v3 PRs run without path filtering.
Local fixes remain explicit maintainer commits; CI never moves the reviewed SHA.

Action references are pinned to verified upstream commit SHAs with version
comments. Dependabot's GitHub Actions group maintains those pins. Image inputs
(Python, uv and the Dockerfile frontend) are pinned by manifest digest; the API
job has a 60-minute ceiling. Registry tags named after source commits are still
mutable and cannot replace digest pins in reviewed migration/rollback plans.
