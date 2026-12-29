# Contributing to AniBridge

Thank you for your interest in improving AniBridge! The following guidelines will help you get
started.

## Choosing a branch

Start new work from `v3` and target `v3` in your pull request. For a stable v2
fix, branch from `main` and target `main`. Bring applicable fixes forward to
`v3` in a separate PR. Keep each PR independently reviewable. For dependent
changes, use a [GitHub stack](https://docs.github.com/en/pull-requests/reference/stacked-pull-requests)
with the bottom PR targeting the intended branch.

## Code of Conduct

Please read and adhere to our [Code of Conduct](CODE_OF_CONDUCT.md).

## Development Setup

This repository uses [uv](https://docs.astral.sh/uv/). It is **highly recommended** to use it for development. Install it first if you haven't already:

### MacOS

```bash
brew install uv
```

### Linux/MacOS

```bash
curl -LsSf https://astral.sh/uv/install.sh | sh
```

### Windows

```powershell
powershell -ExecutionPolicy ByPass -c "irm https://astral.sh/uv/install.ps1 | iex"
```

*Or via winget:*

```powershell
winget install --id=astral-sh.uv  -e
```

### Setting up the development environment

Use `--branch v3` for development. For a stable v2 fix, replace it with
`--branch main`. Run the following commands from the directory where you
want to clone AniBridge.

```bash
git clone --branch v3 https://github.com/zzackllack/AniBridge.git
cd AniBridge/apps/api
uv sync --frozen
```

Run the application from `apps/api`:

```bash
uv run --frozen python -m app.main
```

Test changes to github workflows using a tool like [act](https://github.com/nektos/act).

## Testing

Run the API tests from `apps/api` before submitting a pull request.

```bash
uv run --frozen pytest
```

## Code Style

- Follow Python Enhancement Proposals (PEPs) for style and best practices. Especially PEP 8 and PEP 257.
- Format Python code with `ruff format`. And lint with `ruff check`.
- Keep imports tidy and avoid unused code.
- Update documentation and comments when behavior changes.

## Commit Messages

We follow the Conventional Commits specification: https://www.conventionalcommits.org/en/v1.0.0/#specification

## Codeowners

The codeowners for this repository are listed in the [CODEOWNERS](/.github/CODEOWNERS) file.
CODEOWNERS records ongoing review responsibility; it is not a list of every contributor.
Do not add yourself only because you opened a pull request. Maintainers may add recurring
contributors when they take ownership of an area.

Conventions and tips you should follow when editing the CODEOWNERS file:

- The last matching rule wins, so put broad rules first and narrow overrides later.
- Paths are repository-rooted and support `*` and `**` globs.
- Only `CODEOWNERS`, `.github/CODEOWNERS`, or `docs/CODEOWNERS` are recognized by GitHub.
- Use @org/team for teams.

The read-only PR checks report invalid titles and ownership rules in the Checks tab.
The ownership check validates the proposed file. Required reviews still use the
base branch's owners.

## Pull Request Process

1. Fork the repository and create a new branch.
2. Make your changes, including tests and docs.
3. Run `ruff format` on modified files and execute `pytest`.
4. Commit with clear messages and push your branch.
5. Open a Pull Request describing your changes.

## Questions?

Feel free to open an issue if you need help with contributing.
