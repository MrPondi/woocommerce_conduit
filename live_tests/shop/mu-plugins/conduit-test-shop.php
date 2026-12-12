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
