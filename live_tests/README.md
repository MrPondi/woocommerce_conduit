# Live tests

The tests in `woocommerce_conduit/tests/live` run against a real WooCommerce, on GitHub Actions only (`.github/workflows/live.yml`): at night when version-16 has commits since the last run, weekly, and when the Live tests workflow is started by hand. `run.sh` refuses to start anywhere else, so they never run beside a development bench. Elsewhere, `run-tests --app` included, the tests skip, as they need `WOOCOMMERCE_TEST_URL`.

`run.sh` builds a Docker stack of their own (`docker-compose.yml`), runs them and throws the stack away:

- **The shop**, set up like kosiarkiluba.pl: WordPress 7.2, WooCommerce 11.3.2, PHP 8.5 under php-fpm behind nginx, MariaDB 11.4, HPOS with compatibility sync, in Polish, PLN with a decimal comma, taxes off, the shop's tax classes, its shipping zone (`free_shipping:1`, `flat_rate:2`, `free_shipping:3`), its two custom order statuses, and its bank transfers, which wait in `pending` rather than `on-hold` and aren't cancelled with the checkout's unpaid orders (`shop/mu-plugins/conduit-test-shop.php`). `shop/setup.sh` installs it and `shop/seed.php` sets it up, with the API key of a shop manager, as WooCommerce asks for `edit_others_*` to batch. It answers at `https://woo.test` with a certificate of its own CA (`init.sh`). Bump the versions in `docker-compose.yml` when the shop updates (WooCommerce → Status, or `system_status` through the API).
- **A bench** of the Frappe, ERPNext and MariaDB versions `.github/workflows/versions.yml` names, the ones `ci.yml` tests against, on a MariaDB and Redis of its own, with the app's checkout and the site `live.test`, whose setup wizard made a company in Poland (`tests/live/site.py`). `bench.sh` builds it and runs each live test module.

The tests refuse a shop that isn't named "Conduit Test Shop", and delete what they make in it.
