# Open edX Plugins Repository - Agent Guide

## Repository Overview

This repository contains a collection of 25 Open edX plugins that extend and enhance the Open edX platform functionality. The plugins are MIT Open Learning Engineering's custom extensions for features like system administration, authentication, monitoring, course management, and integrations.

**Repository Type:** Python monorepo with multiple independent plugin packages
**Languages/Frameworks:** Python 3.11+, Django 5.2+, Open edX platform
**Build System:** UV (modern Python package manager), Hatchling backend
**Target Runtime:** Open edX platform (tested against master, ulmo, and verawood releases)

## Repository Structure

```
open-edx-plugins/
├── src/                          # Source code (workspace with 25 plugin packages)
│   ├── edx_sysadmin/            # SysAdmin dashboard plugin
│   ├── edx_username_changer/    # Username modification plugin
│   ├── ol_openedx_auto_select_language/    # Open edX plugin to auto select language based on course language
│   ├── ol_openedx_chat/         # Chat integration
│   ├── ol_openedx_chat_xblock/  # Chat XBlock
│   ├── ol_openedx_course_sync/  # Course synchronization
│   ├── ol_openedx_course_translations/  # Course translations
│   ├── ol_openedx_git_auto_export/ # Git export automation
│   ├── ol_openedx_lti_utilities/ # LTI Utilities
│   ├── ol_openedx_logging/      # Logging enhancements
│   ├── ol_openedx_otel_monitoring/ # OpenTelemetry monitoring
│   ├── ol_openedx_sentry/       # Sentry integration
│   ├── ol_social_auth/          # Social authentication
│   ├── openedx_companion_auth/  # Companion authentication
│   ├── rapid_response_xblock/   # Rapid response XBlock
│   └── [others...]              # Additional plugins
├── docs/                         # Installation and testing guide (README.rst)
├── .github/workflows/            # CI workflows (publishing is not here, see below)
│   ├── ci.yml                   # Build + integration tests with Tutor/edX
│   ├── ci-image-cache.yml       # Builds and pushes the cached openedx-dev images to GHCR
│   ├── autofix.yml              # prek hooks via autofix.ci (required check)
│   ├── actions-static-analysis.yml # zizmor workflow scan
│   └── ghcr-cleanup.yml         # Nightly prune of old openedx-dev-cache images
├── .github/edx-branches.json    # Open edX branch matrix shared by ci.yml and ci-image-cache.yml
├── .github/actions/setup-tutor/ # Installs the Tutor version matching each edX branch
├── pyproject.toml               # Root workspace configuration
├── uv.lock                      # Locked dependencies
├── setup.cfg                    # Legacy flake8/mypy config
├── .pre-commit-config.yaml      # prek hooks configuration
└── run_edx_integration_tests.sh # Test runner script

Each plugin directory contains:
- pyproject.toml          # Plugin-specific package metadata
- setup.cfg               # Additional configuration (some plugins)
- <plugin_name>/          # Source code directory
  ├── apps.py            # Django app configuration
  ├── models.py          # Django models
  ├── views.py           # Views/APIs
  ├── settings/          # Plugin settings (some plugins)
  ├── static/            # Static assets
  └── templates/         # Django templates
- tests/                 # Plugin tests
- README.rst             # Plugin documentation
```

## Build & Development Workflow

### Prerequisites
- Python 3.11 or later
- UV package manager (installed automatically in CI, or install via: `curl -LsSf https://astral.sh/uv/install.sh | sh`)
- For integration tests: Tutor and Docker (Open edX development environment)

### Essential Commands

**Install dependencies:**
```bash
uv sync --dev
```
This installs all workspace dependencies and dev tools (pytest, ruff, prek, etc.). Always run this first in a clean environment or after pulling changes.

**Build all packages:**
```bash
uv build --all-packages
```
Builds wheel and source distributions for all plugins. Output goes to `dist/` directory. Takes ~30-60 seconds.

**Run linter:**
```bash
uv run ruff check .
uv run ruff format .  # Auto-format code
```
Lints all Python code using Ruff with extensive rule set (see pyproject.toml). Must pass for CI.

**Install and run prek hooks:**
```bash
uv run prek install -f  # replaces an existing pre-commit git hook
uv run prek run --all-files
```
Runs all quality checks (see prek Hooks below). Takes ~2-3 minutes on first run (caches environments).

**Unit tests (standalone - will fail):**
```bash
uv run pytest --cov=src --cov-report=xml
```
**NOTE:** Unit tests CANNOT run standalone without Open edX environment. They require Django settings from edx-platform and will fail with "django.core.exceptions.ImproperlyConfigured" or module import errors. See integration tests section below.

### Integration Tests (Required for Testing)

**IMPORTANT:** Tests must be run inside a Tutor/Open edX container with edx-platform installed.

**Setup (one-time):**
```bash
# From host machine
git clone https://github.com/mitodl/open-edx-plugins/
cd open-edx-plugins
uv build --all-packages

# Install Tutor (version depends on Open edX release)
pip install "tutor>=21.0.0,<22.0.0"  # For ulmo release
# OR pip install "tutor>=22.0.0,<23.0.0"  # For verawood release
# OR install from main branch for master

# Mount plugin directory
tutor mounts add lms,cms:/path/to/open-edx-plugins:/openedx/open-edx-plugins

# Launch Tutor (takes 10-15 minutes first time)
tutor dev launch -I --skip-build
```

**Run tests:**
```bash
# Access LMS container
tutor dev exec lms bash

# Navigate to mounted plugins
cd /openedx/open-edx-plugins

# Run all tests (takes 5-10 minutes)
./run_edx_integration_tests.sh --skip-build

# Run specific plugin tests
./run_edx_integration_tests.sh --plugin edx_sysadmin --skip-build
```

**Test script flags:**
- `--plugin <name>`: Test only specified plugin (e.g., `edx_sysadmin`)
- `--mount-dir <path>`: Specify different mount directory
- `--skip-build`: Skip UV installation and dependency setup (use after first run)
- `--shard <index>/<count>`: Run only every `count`-th plugin with tests, starting at `index` (CI uses `0/3`, `1/3`, `2/3`)

**Test script behavior:**
- Activates edx-platform's venv
- Installs test dependencies from workspace
- Copies edx-platform test_root to each plugin
- Installs plugin from dist/ or in dev mode
- Runs pytest with coverage, picking settings in this order: `--ds=settings.test` if the plugin dir has a top-level `settings/test.py` (no plugin currently does), then `--ds=<pkg>.settings.test` when that file defines `INSTALLED_APPS` (ol_openedx_logging, ol_openedx_sentry), otherwise `--ds=lms.envs.test`
- Some plugins (ol_openedx_chat, ol_openedx_chat_xblock, ol_openedx_course_sync, ol_openedx_canvas_integration) run a second time with CMS settings
- CMS-only plugins run with `--ds=cms.envs.test` only: ol_openedx_uai_content_customization, plus ol_openedx_git_auto_export and ol_openedx_course_export (with `--nomigrations`)
- Isolated plugins (`isolated_plugins`, currently openedx-companion-auth and ol-openedx-otel-monitoring) are uninstalled after testing to avoid interference

## CI/CD Workflows

### GitHub Actions Workflows

**1. CI Workflow (`.github/workflows/ci.yml`)**
- **Triggers:** Push to main, all PRs
- **Matrix:** Open edX branches from `.github/edx-branches.json` (master, release/verawood, release/ulmo) — Python 3.11 for ulmo, 3.12 for the others; each branch is split into 3 plugin shards
- **Steps:**
  1. Build all packages once with `uv build --all-packages` and share `dist/` as an artifact
  2. Install Tutor for the edX branch (`.github/actions/setup-tutor`)
  3. Clone edx-platform at the target branch
  4. Pull the cached openedx-dev image from GHCR; build it locally only on a cache miss
  5. Run `run_edx_integration_tests.sh` in an `lms` container via `docker compose run` (no `tutor dev launch`)
  6. Upload coverage to CodeCov
- **Critical:** The `ci-gate` job rolls up the matrix and is a required check (alongside `prek`); every matrix combination must pass for merge

**2. CI Image Cache (`.github/workflows/ci-image-cache.yml`)**
- Rebuilds and pushes the openedx-dev images nightly, on manual dispatch, and on main pushes that touch the workflow, `setup-tutor` or `edx-branches.json`

**3. prek (`.github/workflows/autofix.yml`)**
- Runs `prek run --all-files`; on PRs autofix.ci pushes fixes back, on main it fails if hooks would change files. The `prek` job is a required check

**4. Static analysis (`.github/workflows/actions-static-analysis.yml`)**
- Runs zizmor over the GitHub Actions workflows when `.github/workflows/**` changes

### Publishing
PyPI publishing is not a GitHub Actions workflow. A Concourse pipeline (`publish-open-edx-plugins-pypi`) builds and publishes each plugin on main. Its definition (`mitodl/ol-infrastructure` `src/ol_concourse/pipelines/open_edx/open_edx_plugins/build_publish_plugins.py`) discovers plugins from `src/*/pyproject.toml`, so a new plugin needs no infrastructure code change: regenerate the definition from an updated checkout of this repo and re-apply it with `fly set-pipeline`.

### prek Hooks
After `uv run prek install -f`, all the following run automatically on `git commit` or via `uv run prek run --all-files`:
- trailing-whitespace, end-of-file-fixer, check-yaml, check-toml
- check-added-large-files, check-merge-conflict, debug-statements
- yamlfmt (format YAML with specific width/indent rules)
- yamllint (lint YAML with relaxed rules)
- detect-secrets (excludes uv.lock)
- ruff-format, ruff linting (with --extend-ignore=D1, --fix)
- mypy type checking (with types-pytz, types-requests, types-python-dateutil, types-setuptools)
- rstcheck (every `.rst` file except those under a plugin's nested `docs/` dir)
- actionlint (GitHub Actions workflow validation)
- uv-lock (keeps uv.lock in sync with pyproject.toml)
- zizmor (GitHub Actions security lint)

## Plugin Architecture

**Plugin Entry Points:**
Each plugin registers with Open edX via entry points in `pyproject.toml`:
```toml
[project.entry-points."lms.djangoapp"]
plugin_name = "plugin_name.apps:ConfigClass"

[project.entry-points."cms.djangoapp"]  # If CMS support needed
plugin_name = "plugin_name.apps:ConfigClass"
```

**Common Plugin Components:**
- `apps.py`: Django AppConfig with plugin metadata and ready() hook
- `models.py`: Database models (if needed)
- `views.py` or `api/views.py`: REST API endpoints
- `urls.py`: URL routing
- `settings/`: Plugin-specific settings (production.py, common.py, test.py)
- `conf/`: Configuration templates
- `management/commands/`: Django management commands
- `migrations/`: Database migrations
- `static/`: CSS, JS, images
- `templates/`: Django templates
- `templatetags/`: Custom template tags
- `test_utils/`: Testing utilities

**Plugin Types:**
- Django apps: Standard Open edX plugins (most plugins)
- XBlocks: Course content components (ol_openedx_chat_xblock, rapid_response_xblock)

## Making Changes

**Workflow for code changes:**

1. **Always run linting before committing:**
   ```bash
   uv run ruff format .
   uv run ruff check . --fix
   uv run prek run --all-files
   ```

2. **Test changes:**
   - Build packages: `uv build --all-packages`
   - For edX integration changes, run integration tests in Tutor container
   - Cannot validate with standalone pytest

3. **Version updates:**
   - **CRITICAL:** Update version in `src/<plugin>/pyproject.toml` before merging to main
   - Version follows semantic versioning
   - Publishing to PyPI happens automatically on main branch merge (Concourse, see Publishing)
   - **If this release changes which Open edX release(s) the plugin supports**
     (e.g. a dependency-floor bump like the Django 5.2 floor raised for
     Ulmo/Verawood), update the Open edX Release Compatibility table in
     `docs/README.rst` with the new min/max version boundary, and update the
     plugin's own `Version Compatibility` section in its `README.rst` if it
     has release-specific notes beyond a link to that table.

4. **Common issues:**
   - **Django not configured:** Tests need Open edX environment
   - **Module import errors:** Missing edx-platform dependencies
   - **Isolated plugin test failures:** Some plugins (openedx-companion-auth) modify auth flow and must be tested in isolation

## Validation Checklist

Before submitting changes:
- [ ] Updated plugin version in `src/<plugin>/pyproject.toml` (if applicable)
- [ ] Updated the Open edX Release Compatibility table in `docs/README.rst` (if this version changes which Open edX release the plugin supports)
- [ ] Code formatted: `uv run ruff format .`
- [ ] Linting passes: `uv run ruff check .`
- [ ] prek hooks pass: `uv run prek run --all-files`
- [ ] Packages build successfully: `uv build --all-packages`
- [ ] Integration tests pass (if modifying plugin logic)
- [ ] Documentation updated (if changing functionality)

## Important Notes

1. **Trust these instructions:** This repository requires specific tooling (UV, Tutor) and workflow. Running standard pytest will fail - always use the integration test script inside Tutor containers.

2. **Test environment dependency:** All plugin tests depend on Open edX's edx-platform being installed and configured. This is why CI uses Tutor.

3. **Plugin isolation:** The `openedx-companion-auth` plugin modifies authentication flow and can break other tests. The test script uninstalls every plugin in `isolated_plugins` after testing.

4. **Multiple test runs:** Some plugins (ol_openedx_chat, ol_openedx_course_sync, ol_openedx_canvas_integration) must be tested with both LMS and CMS Django settings, so tests run twice. ol_openedx_chat_xblock also runs twice because the script's `*"ol_openedx_chat"*` match catches it. CMS-only plugins skip the LMS run.

5. **Build artifacts:** The `dist/` directory contains built packages. The test script prefers installing from dist/ over editable installs.

6. **Tutor version matching:** CI matrix tests against multiple Open edX releases, each requiring specific Tutor versions. Match your local Tutor version to the target Open edX release.

7. **First-time setup time:** Building the Tutor openedx-dev image locally takes 15-20 minutes. CI avoids this with the GHCR image cache.

8. **Search only when needed:** These instructions cover standard workflows. Only search the codebase if you encounter errors not described here or need to understand specific plugin implementation details.
