import frappe
from frappe.custom.doctype.custom_field.custom_field import create_custom_fields

from woocommerce_conduit.custom_fields import get_custom_fields
from woocommerce_conduit.tasks.sync_sales_orders import get_payment_method_id


def execute():
	"""
	Give the Sales Orders made before it their gateway's id, read from their orders, 100 a request. A shop that
	can't be read is logged and left: its Sales Orders get the id at their next pull, and migrate goes on.
	"""
	# The custom fields are brought up to date after the patches
	create_custom_fields(get_custom_fields())

	from woocommerce_conduit.woocommerce.doctype.woocommerce_order.woocommerce_order import (
		WooCommerceOrder,
	)

	sales_orders = frappe.get_all(
		"Sales Order",
		filters={
			"woocommerce_server": ["is", "set"],
			"woocommerce_id": ["is", "set"],
			"woocommerce_payment_method_id": ["is", "not set"],
		},
		fields=["name", "woocommerce_server", "woocommerce_id"],
	)
	by_server: dict[str, list] = {}
	for sales_order in sales_orders:
		by_server.setdefault(sales_order.woocommerce_server, []).append(sales_order)

	for server, rows in by_server.items():
		if not frappe.db.get_value("WooCommerce Server", server, "enabled"):
			continue
		try:
			orders = WooCommerceOrder.load_records(
				server, {row.woocommerce_id for row in rows}, fields=["payment_method"], meta_keys=()
			)
		except Exception:
			frappe.log_error(
				"WooCommerce Error",
				f"{frappe.get_traceback()}\n\nThe payment methods of the Sales Orders of {server}",
			)
			continue
		for row in rows:
			if order := orders.get(row.woocommerce_id):
				if payment_method_id := get_payment_method_id(order):
					frappe.db.set_value(
						"Sales Order",
						row.name,
						"woocommerce_payment_method_id",
						payment_method_id,
						update_modified=False,
					)
