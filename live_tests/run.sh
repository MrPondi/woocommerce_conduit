#!/usr/bin/env bash
# Runs the live tests on GitHub Actions (.github/workflows/live.yml), in a stack of their own
# (docker-compose.yml): the shop, and a bench of the Frappe and ERPNext versions .github/workflows/versions.yml
# names, which app-live.yml passes as FRAPPE_VERSION and ERPNEXT_VERSION. It builds the stack, runs the tests
# and throws the stack away. It runs only there, never beside a development bench.
set -uo pipefail
cd "$(dirname "$0")"

if [[ "${GITHUB_ACTIONS:-}" != true ]]; then
	echo "The live tests run on GitHub Actions only: start the Live tests workflow there" >&2
	exit 2
fi

if [[ -z "${FRAPPE_VERSION:-}" || -z "${ERPNEXT_VERSION:-}" ]]; then
	echo "FRAPPE_VERSION and ERPNEXT_VERSION come from the Live tests workflow (app-live.yml)" >&2
	exit 2
fi
export FRAPPE_VERSION ERPNEXT_VERSION

docker compose run --rm -T tests
status=$?

if [[ $status != 0 ]]; then
	echo "--- The shop's logs"
	docker compose logs --no-color --tail=100 shop-setup wordpress nginx
fi
docker compose down -v
exit $status
