import json

import frappe
from frappe.utils import cstr

from woocommerce_conduit.tasks.deleted_orders import DELETED_ORDER_DOCTYPE
from woocommerce_conduit.woocommerce.woocommerce_api import (
	generate_woocommerce_record_name_from_domain_and_id,
)


def execute():
	"""
	Keep the orders whose Sales Order a person deleted before the sync kept them (WooCommerce Deleted Order), as
	Frappe's Deleted Documents has them: those that have no Sales Order now, which the sync would otherwise make
	again. One restored, or made again since, has one.
	"""
	frappe.reload_doc("woocommerce", "doctype", "woocommerce_deleted_order")
	for row in frappe.get_all(
		"Deleted Document",
		filters={"deleted_doctype": "Sales Order", "restored": 0},
		fields=["deleted_name", "data", "owner", "creation"],
		order_by="creation asc",
	):
		try:
			data = json.loads(row.data or "{}")
		except ValueError:
			continue
		server, order_id = data.get("woocommerce_server"), cstr(data.get("woocommerce_id"))
		if not (server and order_id) or not frappe.db.exists("WooCommerce Server", server):
			continue
		if frappe.db.exists("Sales Order", {"woocommerce_server": server, "woocommerce_id": order_id}):
			continue
		if frappe.db.exists(
			DELETED_ORDER_DOCTYPE, generate_woocommerce_record_name_from_domain_and_id(server, order_id)
		):
			continue
		frappe.get_doc(
			{
				"doctype": DELETED_ORDER_DOCTYPE,
				"woocommerce_server": server,
				"woocommerce_id": order_id,
				"order_number": data.get("po_no"),
				"sales_order": row.deleted_name,
				"customer": data.get("customer"),
				"deleted_by": row.owner if frappe.db.exists("User", row.owner) else None,
				"deleted_on": row.creation,
			}
		).insert(ignore_permissions=True)
