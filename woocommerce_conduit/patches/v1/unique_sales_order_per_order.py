"""
One Sales Order that isn't cancelled per WooCommerce order, kept by a unique index (unique_order_index.py). The
migrate stops, naming them, when Sales Orders share an order already, for a person to cancel or delete the extra
ones and migrate again.
"""

from woocommerce_conduit.unique_order_index import ensure_unique_order_index


def execute():
	ensure_unique_order_index()
