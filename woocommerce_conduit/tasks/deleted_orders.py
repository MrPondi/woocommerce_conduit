"""
The shop orders whose Sales Order a person deleted in ERPNext. Deleted stays deleted: every sync that would
make a Sales Order leaves them out (the webhooks, the hourly sync, the retry of orders without a Sales Order, an
Order Import, the WooCommerce Order form), until a person undoes it in WooCommerce Deleted Orders. An order that
still has another Sales Order (an amendment, or the cancelled one it amends) isn't deleted: the sync goes on with
that one.
"""

from collections.abc import Iterable

import frappe
from frappe import _
from frappe.utils import cstr, now

from woocommerce_conduit.woocommerce.woocommerce_api import (
	generate_woocommerce_record_name_from_domain_and_id,
	get_domain_and_id_from_woocommerce_record_name,
)

DELETED_ORDER_DOCTYPE = "WooCommerce Deleted Order"
# How many order ids a lookup reads at once
LOOKUP_BATCH_SIZE = 500


def record_deleted_sales_order(doc, method=None) -> None:
	"""
	Sales Order on_trash: keep the order of a Sales Order a person deletes, once it has no other, so the sync
	doesn't make it again
	"""
	if not (doc.get("woocommerce_server") and doc.get("woocommerce_id")):
		return
	if frappe.db.exists(
		"Sales Order",
		{
			"woocommerce_server": doc.woocommerce_server,
			"woocommerce_id": cstr(doc.woocommerce_id),
			"name": ["!=", doc.name],
		},
	):
		return
	name = generate_woocommerce_record_name_from_domain_and_id(doc.woocommerce_server, doc.woocommerce_id)
	if frappe.db.exists(DELETED_ORDER_DOCTYPE, name):
		return
	frappe.get_doc(
		{
			"doctype": DELETED_ORDER_DOCTYPE,
			"woocommerce_server": doc.woocommerce_server,
			"woocommerce_id": cstr(doc.woocommerce_id),
			"order_number": doc.get("po_no"),
			"sales_order": doc.name,
			"customer": doc.get("customer"),
			"deleted_by": frappe.session.user,
			"deleted_on": now(),
		}
	).insert(ignore_permissions=True)
	frappe.msgprint(
		_(
			"The sync won't make the Sales Order of order {0} of {1} again. WooCommerce Deleted Orders lists it,"
			" where it can be made again."
		).format(frappe.bold(doc.get("po_no") or doc.woocommerce_id), doc.woocommerce_server),
		alert=True,
	)


def forget_deleted_order(doc, method=None) -> None:
	"""
	Sales Order after_insert: an order that has a Sales Order again (restored from Deleted Documents, say) is no
	longer a deleted one
	"""
	if doc.get("woocommerce_server") and doc.get("woocommerce_id"):
		frappe.db.delete(
			DELETED_ORDER_DOCTYPE,
			{"woocommerce_server": doc.woocommerce_server, "woocommerce_id": cstr(doc.woocommerce_id)},
		)


def is_deleted_order(woocommerce_order_name: str) -> bool:
	"""
	Whether a person deleted the Sales Order of the order, which the sync doesn't make again
	"""
	return bool(frappe.db.exists(DELETED_ORDER_DOCTYPE, woocommerce_order_name))


def get_deleted_order_ids(woocommerce_server: str, order_ids: Iterable) -> set[str]:
	"""
	The ids, as text, of those of the shop's orders whose Sales Order a person deleted
	"""
	order_ids = [cstr(order_id) for order_id in order_ids]
	deleted = set()
	for start in range(0, len(order_ids), LOOKUP_BATCH_SIZE):
		deleted.update(
			frappe.get_all(
				DELETED_ORDER_DOCTYPE,
				filters={
					"woocommerce_server": woocommerce_server,
					"woocommerce_id": ["in", order_ids[start : start + LOOKUP_BATCH_SIZE]],
				},
				pluck="woocommerce_id",
			)
		)
	return deleted


def leave_out_deleted(names: list[str]) -> list[str]:
	"""
	The WooCommerce Orders, by name, whose Sales Order no person deleted
	"""
	ids_by_server: dict[str, set[str]] = {}
	for name in names:
		server, order_id = get_domain_and_id_from_woocommerce_record_name(name)
		ids_by_server.setdefault(server, set()).add(cstr(order_id))
	deleted = {
		generate_woocommerce_record_name_from_domain_and_id(server, order_id)
		for server, order_ids in ids_by_server.items()
		for order_id in get_deleted_order_ids(server, order_ids)
	}
	return [name for name in names if name not in deleted]


@frappe.whitelist(methods=["POST"])
def make_sales_order_again(name: str) -> None:
	"""
	Undo the deletion of an order's Sales Order, from its WooCommerce Deleted Order: the row goes, and the order
	is synced at once, so its Sales Order is made again if its status makes one
	"""
	doc = frappe.get_doc(DELETED_ORDER_DOCTYPE, name)
	doc.check_permission("delete")
	frappe.has_permission("Sales Order", "create", throw=True)
	doc.delete()

	# Imported here, as the sync imports this module
	from woocommerce_conduit.tasks.sync_sales_orders import enqueue_sales_order_sync

	enqueue_sales_order_sync(woocommerce_order_name=name)
