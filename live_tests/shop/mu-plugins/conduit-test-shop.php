<?php
/**
 * Plugin Name: Conduit Test Shop
 * Description: What the live tests' shop needs of kosiarkiluba.pl's plugins.
 */

// The shop has no mail server
add_filter( 'pre_wp_mail', '__return_false' );

// The two order statuses kosiarkiluba.pl adds with Custom Order Status Manager for WooCommerce
const CONDUIT_TEST_STATUSES = array(
	'wc-przedsprzedaz'     => 'Przedsprzedaż',
	'wc-przedsprzedaz-opl' => 'Przedsprzedaż opłacona',
);

add_action(
	'init',
	function () {
		foreach ( CONDUIT_TEST_STATUSES as $status => $label ) {
			register_post_status(
				$status,
				array(
					'label'                     => $label,
					'public'                    => false,
					'exclude_from_search'       => false,
					'show_in_admin_all_list'    => true,
					'show_in_admin_status_list' => true,
				)
			);
		}
	}
);

add_filter(
	'wc_order_statuses',
	function ( $statuses ) {
		return array_merge( $statuses, CONDUIT_TEST_STATUSES );
	}
);

// kosiarkiluba.pl's bank transfers wait for their money in pending, as on-hold is a person's stop there.
// WooCommerce's BACS gateway puts them on hold.
add_filter(
	'woocommerce_bacs_process_payment_order_status',
	function () {
		return 'pending';
	}
);

// And WooCommerce doesn't cancel them, nor a cash on delivery order, once "Hold stock (minutes)" have passed,
// as it does a checkout's unpaid pending order
add_filter(
	'woocommerce_cancel_unpaid_order',
	function ( $cancel, $order ) {
		return $cancel && ! in_array( $order->get_payment_method(), array( 'bacs', 'cod' ), true );
	},
	10,
	2
);
