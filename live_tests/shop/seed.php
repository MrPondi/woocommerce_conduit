<?php
/**
 * Sets a freshly installed WooCommerce up like kosiarkiluba.pl, and makes the API key of a shop manager.
 * Run by setup.sh with `wp eval-file`. Prints the key as WOOCOMMERCE_TEST_* lines for test_shop/.env.
 */

// The store: Poland only, PLN with a decimal comma, prices without tax and taxes off
$options = array(
	'timezone_string'                                  => 'Europe/Warsaw',
	'woocommerce_store_address'                        => 'ul. Testowa 1',
	'woocommerce_store_city'                           => 'Katowice',
	'woocommerce_store_postcode'                       => '40-748',
	'woocommerce_default_country'                      => 'PL',
	'woocommerce_allowed_countries'                    => 'specific',
	'woocommerce_specific_allowed_countries'           => array( 'PL' ),
	'woocommerce_ship_to_countries'                    => 'specific',
	'woocommerce_specific_ship_to_countries'           => array( 'PL' ),
	'woocommerce_default_customer_address'             => 'base',
	'woocommerce_currency'                             => 'PLN',
	'woocommerce_currency_pos'                         => 'right_space',
	'woocommerce_price_thousand_sep'                   => '',
	'woocommerce_price_decimal_sep'                    => ',',
	'woocommerce_price_num_decimals'                   => '2',
	'woocommerce_calc_taxes'                           => 'no',
	'woocommerce_prices_include_tax'                   => 'no',
	'woocommerce_tax_based_on'                         => 'shipping',
	'woocommerce_enable_coupons'                       => 'yes',
	'woocommerce_manage_stock'                         => 'yes',
	'woocommerce_hold_stock_minutes'                   => '60',
	'woocommerce_weight_unit'                          => 'kg',
	'woocommerce_dimension_unit'                       => 'cm',
	'woocommerce_coming_soon'                          => 'no',
	// HPOS, with the posts tables kept in sync, as the shop has it
	'woocommerce_custom_orders_table_enabled'          => 'yes',
	'woocommerce_custom_orders_table_data_sync_enabled' => 'yes',
);
foreach ( $options as $name => $value ) {
	update_option( $name, $value );
}

// The shop's tax classes, which the server's Tax Class Map maps (slugs obnizona-stawka and zerowa-stawka).
// WooCommerce made its default ones in English, as it was installed before its Polish translation.
$tax_classes = array( 'Obniżona stawka', 'Zerowa stawka' );
foreach ( WC_Tax::get_tax_classes() as $tax_class ) {
	if ( ! in_array( $tax_class, $tax_classes, true ) ) {
		WC_Tax::delete_tax_class_by( 'name', $tax_class );
	}
}
foreach ( $tax_classes as $tax_class ) {
	if ( ! WC_Tax::get_tax_class_by( 'name', $tax_class ) ) {
		WC_Tax::create_tax_class( $tax_class );
	}
}

// Zone 1, Polska, with its methods made in the order of their instance ids in the shop:
// free_shipping:1, flat_rate:2, free_shipping:3
if ( ! WC_Shipping_Zones::get_zones() ) {
	$zone = new WC_Shipping_Zone();
	$zone->set_zone_name( 'Polska' );
	$zone->add_location( 'PL', 'country' );
	$zone->save();
	$methods = array(
		array( 'free_shipping', array( 'title' => 'Darmowa wysyłka DHL' ) ),
		array( 'flat_rate', array( 'title' => 'Kurier małe paczki', 'cost' => '20', 'tax_status' => 'none' ) ),
		array( 'free_shipping', array( 'title' => 'KURIER INPOST' ) ),
	);
	foreach ( $methods as list( $method_id, $settings ) ) {
		$instance_id = $zone->add_shipping_method( $method_id );
		update_option(
			"woocommerce_{$method_id}_{$instance_id}_settings",
			array_merge( array( 'enabled' => 'yes' ), $settings )
		);
	}
}

// The core gateways as the shop has them. Its others (przelewy24, furgonetka_*) are plugins: an order made
// through the REST API takes any payment method id.
update_option( 'woocommerce_bacs_settings', array( 'enabled' => 'yes', 'title' => 'Przelew bankowy' ) );
update_option( 'woocommerce_cod_settings', array( 'enabled' => 'no', 'title' => 'Płatność przy odbiorze' ) );
update_option( 'woocommerce_cheque_settings', array( 'enabled' => 'no', 'title' => 'Czek' ) );

// The API key of a shop manager: WooCommerce asks for edit_others_* to batch
$user = get_user_by( 'login', 'shopmanager' );
$user_id = $user ? $user->ID : wp_insert_user(
	array(
		'user_login' => 'shopmanager',
		'user_email' => 'shopmanager@woo.test',
		'user_pass'  => wp_generate_password( 24 ),
		'role'       => 'shop_manager',
	)
);
if ( is_wp_error( $user_id ) ) {
	WP_CLI::error( $user_id );
}

global $wpdb;
$consumer_key    = 'ck_' . wc_rand_hash();
$consumer_secret = 'cs_' . wc_rand_hash();
$wpdb->delete( $wpdb->prefix . 'woocommerce_api_keys', array( 'description' => 'Conduit live tests' ) );
$wpdb->insert(
	$wpdb->prefix . 'woocommerce_api_keys',
	array(
		'user_id'         => $user_id,
		'description'     => 'Conduit live tests',
		'permissions'     => 'read_write',
		'consumer_key'    => wc_api_hash( $consumer_key ),
		'consumer_secret' => $consumer_secret,
		'truncated_key'   => substr( $consumer_key, -7 ),
	)
);

echo "WOOCOMMERCE_TEST_CONSUMER_KEY={$consumer_key}\n";
echo "WOOCOMMERCE_TEST_CONSUMER_SECRET={$consumer_secret}\n";
