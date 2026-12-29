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

Cloudflare uses `npm ci` for docs builds. Because this repo uses `vitepress@2.0.0-alpha.*`, npm may treat it as not satisfying peer ranges unless peer checks are relaxed. We ship `docs/.npmrc` with `legacy-peer-deps=true` to make CI installs deterministic.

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

- `tests.yml`: runs `cd apps/api && uv sync --frozen`, executes pytest, and uploads captured
  failure output for pull request feedback. It ignores `v*` release-tag pushes.
- `pr-test-feedback.yml`: posts or updates tool-specific pull request comments
  when `tests.yml` or `pylint-quality.yml` fails, includes captured output in a
  collapsed Markdown details block, and removes each comment once its check
  passes.
- `codeowners-review.yml` checks proposed patterns and owner references with
  a read-only token. Inaccessible teams produce a warning. Confirm their
  visibility and write access separately. GitHub enforces required reviews.
- `pylint-quality.yml`: enforces the pylint score gate on branch pushes and pull
  requests, captures failure output for PR feedback, and ignores `v*`
  release-tag pushes.
- `format-and-run.yml`: runs `cd apps/api && ruff format app tests` and auto-commits formatting
  changes on branch pushes and pull requests, but ignores `v*` release-tag
  pushes.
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
