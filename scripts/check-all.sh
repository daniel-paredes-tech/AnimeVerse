#!/usr/bin/env bash
# Runs every check that CI runs (.github/workflows/ci.yml), on this computer.
#
#     scripts/check-all.sh
#
# Run it before every commit. It doesn't stop at the first failure: it runs every
# check, prints a summary and exits with 1 if any check failed (0 if all passed).
#
# Needs: the virtual environment (.venv, with the [dev] extra), the web UI's
# dependencies (cd web && npm ci) and the database running (docker compose up -d),
# because pytest creates and migrates its own test database.
#
# The image build and the live AniList test are left out: CI runs them, and they
# are slow or depend on the network.

set -uo pipefail

cd "$(dirname "$0")/.." || exit 2

# Same version as the contract job in ci.yml, so the rules are the same.
REDOCLY_VERSION="2.82.0"

passed=()
failed=()

run() {
    local name="$1"
    shift
    echo
    echo "==> ${name}"
    if "$@"; then
        passed+=("${name}")
    else
        failed+=("${name}")
    fi
}

api_types_match_contract() {
    (cd web && npm run --silent gen:api) && git diff --exit-code -- web/src/api/schema.d.ts
}

if [[ ! -x .venv/bin/python ]]; then
    echo "No virtual environment in .venv. Create it first (see README.md)." >&2
    exit 2
fi
if [[ ! -d web/node_modules ]]; then
    echo "The web UI's dependencies are not installed. Run: cd web && npm ci" >&2
    exit 2
fi

run "Lint (ruff)" .venv/bin/ruff check .
run "Format (ruff)" .venv/bin/ruff format --check .
run "Types (mypy)" .venv/bin/mypy
run "Architecture rules (import-linter)" .venv/bin/lint-imports
run "Tests (pytest)" .venv/bin/python -m pytest -q
run "API contract (Redocly lint)" npx --yes "@redocly/cli@${REDOCLY_VERSION}" lint openapi.yaml
run "Web: API types match openapi.yaml" api_types_match_contract
run "Web: typecheck" npm --prefix web run --silent typecheck
run "Web: tests" npm --prefix web test --silent
run "Web: build" npm --prefix web run --silent build

echo
echo "==> Summary"
for name in "${passed[@]+"${passed[@]}"}"; do echo "  ok    ${name}"; done
for name in "${failed[@]+"${failed[@]}"}"; do echo "  FAIL  ${name}"; done

if (( ${#failed[@]} > 0 )); then
    echo
    echo "${#failed[@]} check(s) failed."
    exit 1
fi
echo
echo "Every check passed."
