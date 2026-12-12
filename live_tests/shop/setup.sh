#!/bin/sh
# Runs in the wp-cli container: on the shop's first start installs WordPress and WooCommerce in Polish and
# seeds them like kosiarkiluba.pl (seed.php), then writes the shop's URL and API key to /shared/shop/shop.env.
set -eu
cd /var/www/html

# The wordpress image copies WordPress into its volume and writes wp-config.php when it first starts
i=0
until [ -f wp-config.php ]; do
	i=$((i + 1))
	[ $i -le 120 ] || { echo "WordPress didn't write wp-config.php" >&2; exit 1; }
	sleep 1
done

if ! wp core is-installed 2>/dev/null; then
	wp core install --url=https://woo.test --title="Conduit Test Shop" --admin_user=admin \
		--admin_password=admin --admin_email=admin@woo.test --skip-email
	wp rewrite structure '/%postname%/'
	wp plugin install woocommerce --version="$WOOCOMMERCE_VERSION" --activate
	wp language core install pl_PL --activate
	wp language plugin install woocommerce pl_PL
fi

if [ ! -f /shared/shop/shop.env ]; then
	{
		echo "WOOCOMMERCE_TEST_URL=https://woo.test"
		wp eval-file /shop/seed.php
	} >/shared/shop/shop.env.new
	mv /shared/shop/shop.env.new /shared/shop/shop.env
fi

echo "The shop is up at https://woo.test: $(wp option get blogname), WooCommerce $(wp eval "echo WC()->version;")"
