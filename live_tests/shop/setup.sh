#!/bin/sh
# Runs in the wp-cli container: installs WordPress and WooCommerce in Polish and seeds them like
# kosiarkiluba.pl (seed.php), then writes the shop's URL and API key to /shared/shop/shop.env.
set -eu
cd /var/www/html

# wordpress.org answers a download with a 502 now and then: try it again, 5 times in all
retry() {
	n=1
	until "$@"; do
		[ $n -lt 5 ] || return 1
		echo "Trying again in $((n * 15))s: $*" >&2
		sleep $((n * 15))
		n=$((n + 1))
	done
}

# The wordpress image copies WordPress into its volume and writes wp-config.php when it first starts
i=0
until [ -f wp-config.php ]; do
	i=$((i + 1))
	[ $i -le 120 ] || { echo "WordPress didn't write wp-config.php" >&2; exit 1; }
	sleep 1
done

wp core install --url=https://woo.test --title="Conduit Test Shop" --admin_user=admin \
	--admin_password=admin --admin_email=admin@woo.test --skip-email
wp rewrite structure '/%postname%/'
retry wp plugin install woocommerce --version="$WOOCOMMERCE_VERSION" --force
wp plugin activate woocommerce
retry wp language core install pl_PL
wp site switch-language pl_PL
retry wp language plugin install woocommerce pl_PL

{
	echo "WOOCOMMERCE_TEST_URL=https://woo.test"
	wp eval-file /shop/seed.php
} >/shared/shop/shop.env

echo "The shop is up at https://woo.test: $(wp option get blogname), WooCommerce $(wp eval "echo WC()->version;")"
