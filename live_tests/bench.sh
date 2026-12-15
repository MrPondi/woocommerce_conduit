#!/usr/bin/env bash
# Runs in the tests container: builds a bench of the pinned Frappe and ERPNext with the app's checkout, makes
# the site (set up like the shop's company), and runs each live test module against the shop. Exits non-zero
# when a module fails.
set -euo pipefail
: "${FRAPPE_VERSION:?app-live.yml passes it to run.sh}" "${ERPNEXT_VERSION:?app-live.yml passes it to run.sh}"

SITE=live.test

cd /home/frappe/benches
bench init --skip-redis-config-generation --skip-assets --python python3.14 \
	--frappe-branch "$FRAPPE_VERSION" frappe-bench
cd frappe-bench
bench get-app --skip-assets --resolve-deps --branch "$ERPNEXT_VERSION" https://github.com/frappe/erpnext
bench setup requirements --dev
bench set-config -g db_host frappe-db
bench set-config -g redis_cache redis://redis-cache:6379
bench set-config -g redis_queue redis://redis-queue:6379
bench set-config -g redis_socketio redis://redis-queue:6379

# The app as checked out
mkdir apps/woocommerce_conduit
tar -C /src --exclude=.git --exclude=node_modules --exclude=__pycache__ -cf - . | tar -C apps/woocommerce_conduit -xf -
# apps.txt ends without a newline
sed -i -e '$a\' sites/apps.txt
echo woocommerce_conduit >>sites/apps.txt
bench pip install --quiet -e apps/woocommerce_conduit

bench new-site $SITE --db-root-password root --admin-password admin --mariadb-user-host-login-scope=% \
	--install-app erpnext
bench --site $SITE install-app woocommerce_conduit
bench --site $SITE set-config allow_tests true
# The app calls a shop only on a site that sets the switch, and its tests run on such a site only as live tests
bench --site $SITE set-config integrations_live 1
export LIVE_TESTS=1
bench --site $SITE execute woocommerce_conduit.tests.live.site.setup_site

# The shop's URL and API key, and its CA beside the ones requests trusts
set -a
source /shared/shop/shop.env
set +a
export REQUESTS_CA_BUNDLE=/tmp/ca-bundle.pem
cat "$(env/bin/python -c 'import certifi; print(certifi.where())')" /shared/certs/ca.crt >$REQUESTS_CA_BUNDLE

status=0
modules=$(cd apps/woocommerce_conduit && find woocommerce_conduit/tests/live -name 'test_*.py' | sort | sed 's/\.py$//; s#/#.#g')
for module in $modules; do
	bench --site $SITE run-tests --module "$module" || status=1
done
exit $status
