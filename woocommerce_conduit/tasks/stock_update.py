import math
from collections import defaultdict

import frappe
from erpnext.stock.doctype.warehouse.warehouse import get_child_warehouses
from frappe import _
from frappe.utils import create_batch, cstr, escape_html, flt

from woocommerce_conduit.integrations import check_integrations_live, skip_while_off
from woocommerce_conduit.tasks.product_push import PushResult, push_to_products, throw_unpushed
from woocommerce_conduit.tasks.sync import enqueue_unless_queued, get_sales_units
from woocommerce_conduit.woocommerce.doctype.woocommerce_server.woocommerce_server import (
	WooCommerceServer,
)

# The Items one job of the daily push takes: as many as one WooCommerce batch request takes
ITEMS_PER_JOB = 100
# A transaction that moves more linked Items than this pushes them ITEMS_PER_JOB a job, as the daily push does,
# rather than in a job each. Up to this many, each Item's job is skipped while one for it still waits.
MAX_ITEMS_PUSHED_ALONE = 10
# The Items whose stock the current transaction changed, kept in frappe.flags until it is committed
PENDING_ITEMS_FLAG = "woocommerce_stock_items"
STOCK_ERROR_TITLE = "WooCommerce Error: Stock Sync"
# What a disabled Item is pushed as, on a server that pushes zero stock for disabled Items: none, and no
# backorders, whatever the woocommerce_stock_values hooks would make of it
DISABLED_ITEM_STOCK_VALUES = {"manage_stock": 1, "stock_quantity": 0, "backorders": "no"}


def stock_sync_is_enabled() -> bool:
	"""
	Whether any WooCommerce Server has its stock sync switched on
	"""
	return bool(
		frappe.db.exists("WooCommerce Server", {"enabled": 1, "enable_stock_level_synchronisation": 1})
	)


def reserved_stock_is_subtracted() -> bool:
	"""
	Whether a WooCommerce Server with stock sync subtracts the stock that Sales Orders reserve
	"""
	return bool(
		frappe.db.exists(
			"WooCommerce Server",
			{"enabled": 1, "enable_stock_level_synchronisation": 1, "subtract_reserved_stock": 1},
		)
	)


def update_stock_levels_from_ledger(doc, method=None):
	"""
	Intended to be triggered by the on_submit of a Stock Ledger Entry. ERPNext submits one for every stock
	movement of every document, and one that reverses it when the document is cancelled, so no stock change
	is missed, whichever doctype makes it. Each Item is pushed once the transaction is committed.
	"""
	if frappe.in_test or not doc.item_code:
		return
	enqueue_stock_updates({doc.item_code})


def update_stock_levels_for_woocommerce_item(doc, method=None):
	"""
	Intended to be triggered by the on_change of a Sales Order. A Sales Order reserves stock without a Stock
	Ledger Entry, and that only counts on a server that subtracts reserved stock. on_change runs when it is
	submitted or cancelled, when its lines change after it is submitted (Update Items), and when its status does
	(closed, re-opened, held, resumed), which ERPNext writes with db_set. Its Items are pushed when what it
	reserves may have changed (get_reservation), those of its lines before and after, each once a transaction,
	and not while a push of it still waits (push_pending_stock_updates).
	"""
	if frappe.in_test or doc.doctype != "Sales Order" or not reserved_stock_is_subtracted():
		return
	before = doc.get_doc_before_save()
	if get_reservation(doc) == get_reservation(before):
		return
	enqueue_stock_updates(
		{
			row.item_code
			for order in (doc, before)
			if order
			for row in order.get("items") or []
			if row.item_code
		}
	)


def get_reservation(sales_order) -> tuple | None:
	"""
	What a Sales Order reserves, as far as a change of it shows: the status of a submitted one, and its lines'
	Items, warehouses and quantities in the stock UOM. None for a draft or a cancelled one, which reserve
	nothing. What a delivery takes off comes with its Stock Ledger Entries.
	"""
	if not sales_order or sales_order.docstatus != 1:
		return None
	return (
		sales_order.status,
		sorted(
			(cstr(row.item_code), cstr(row.warehouse), flt(row.stock_qty))
			for row in sales_order.get("items") or []
		),
	)


def enqueue_stock_update(item_code: str):
	"""
	Push an Item's stock to WooCommerce in the background, once the current transaction is committed.
	Public, so other apps can request a push when something they feed into the stock changes (see the
	woocommerce_stock_values hook).
	"""
	enqueue_stock_updates({item_code})


def enqueue_stock_updates(item_codes: set[str]):
	"""
	Push the stock of these Items once the transaction is committed. Each Item is pushed once, however many
	documents and rows of the transaction move it, and only when it is linked to WooCommerce. A rollback
	drops them with the transaction.
	"""
	pending = frappe.flags.get(PENDING_ITEMS_FLAG)
	if pending is None:
		pending = frappe.flags[PENDING_ITEMS_FLAG] = set()
		frappe.db.after_commit.add(push_pending_stock_updates)
		frappe.db.after_rollback.add(forget_pending_stock_updates)
	pending.update(item_codes)


def push_pending_stock_updates():
	"""
	Push the Items of the committed transaction: each in a job of its own, which reads and writes its product,
	or, for a transaction of many (a Stock Reconciliation of 500 Items would make 500 jobs and up to 1000
	requests), ITEMS_PER_JOB a job, whose products are read and written in batches
	"""
	item_codes = frappe.flags.pop(PENDING_ITEMS_FLAG, None)
	# Checked once a transaction, not for each of its Stock Ledger Entries
	if not item_codes or not stock_sync_is_enabled() or skip_while_off("the stock push"):
		return
	linked = get_linked_items(item_codes)
	if len(linked) > MAX_ITEMS_PUSHED_ALONE:
		# On the queue of the single pushes it stands for, not behind the order syncs of the long one
		enqueue_batch_pushes(linked, queue="default")
		return
	for item_code in linked:
		enqueue_unless_queued(
			"woocommerce_conduit.tasks.stock_update.update_stock_levels_on_woocommerce_site",
			job_id=f"woocommerce_stock_update::{item_code}",
			item_code=item_code,
		)


def forget_pending_stock_updates():
	frappe.flags.pop(PENDING_ITEMS_FLAG, None)


def get_linked_items(item_codes) -> list[str]:
	"""
	The Items among these that are linked to a WooCommerce Product with their sync on, which the shop has
	(mark_missing_products)
	"""
	if not item_codes:
		return []
	return sorted(
		set(
			frappe.get_all(
				"Item WooCommerce Server",
				filters={
					"parenttype": "Item",
					"parent": ["in", list(item_codes)],
					"enable_sync": 1,
					"woocommerce_missing": 0,
				},
				pluck="parent",
			)
		)
	)


def update_stock_levels_for_all_enabled_items_in_background():
	"""
	Push the stock of every Item linked to a WooCommerce Product, ITEMS_PER_JOB Items a job. A safety net for
	stock that changed without one of the hooked documents.
	"""
	if not stock_sync_is_enabled() or skip_while_off("the daily stock push"):
		return

	item_codes = sorted(
		set(
			frappe.get_all(
				"Item WooCommerce Server",
				filters={"parenttype": "Item", "enable_sync": 1, "woocommerce_missing": 0},
				pluck="parent",
			)
		)
	)
	enqueue_batch_pushes(item_codes, queue="long")


def enqueue_batch_pushes(item_codes: list[str], queue: str):
	"""
	Push the stock of these Items in jobs of ITEMS_PER_JOB Items each (update_stock_levels_of_items)
	"""
	for item_codes_of_job in create_batch(item_codes, ITEMS_PER_JOB):
		frappe.enqueue(
			"woocommerce_conduit.tasks.stock_update.update_stock_levels_of_items",
			queue=queue,
			timeout=1800,
			item_codes=list(item_codes_of_job),
		)


def update_stock_levels_of_items(item_codes: list[str]):
	"""
	Background job of the daily push, and of a transaction that moves many Items: push the stock of these
	Items, their products read and written in batches (push_stock). An Item or product that fails is
	logged, and the others go on.
	"""
	if skip_while_off("the stock push"):
		return
	pushes = defaultdict(dict)
	for item_code in item_codes:
		try:
			item = frappe.get_doc("Item", item_code)
			if has_stock_to_sync(item):
				for server, woocommerce_id, stock_values in get_stock_pushes(item):
					pushes[server][woocommerce_id] = stock_values
		except Exception:
			frappe.log_error(STOCK_ERROR_TITLE, f"{frappe.get_traceback()}\n\nItem: {item_code}")
	push_stock(pushes)


@frappe.whitelist(methods=["POST"])
def sync_item_stock_to_woocommerce(item_code: str):
	"""
	Push one Item's stock to WooCommerce, from the Item form
	"""
	frappe.has_permission("Item", "write", doc=item_code, throw=True)
	if not stock_sync_is_enabled():
		frappe.throw(_("Stock sync is not enabled on any WooCommerce Server"))
	check_integrations_live()
	# A person's push tries the products the shop had no more, too
	return update_stock_levels_on_woocommerce_site(item_code, include_missing=True)


def update_stock_levels_on_woocommerce_site(item_code: str, include_missing: bool = False) -> bool:
	"""
	Push an Item's stock to the WooCommerce Product of each shop it is linked to that has stock sync on, the
	way a batch of Items is pushed (push_stock). The links to products the shop no longer has are left out
	(mark_missing_products), unless `include_missing`, which also says so to the person who pushed.

	Returns:
		bool: whether the Item has stock to sync at all

	Raises:
		frappe.ValidationError: If a product couldn't be read or written, which is logged, or with
			`include_missing`, the shop no longer has one
	"""
	# The Item form checked it already, so this is the job, queued before the switch went off
	if skip_while_off("the stock push"):
		return False
	item = frappe.get_doc("Item", item_code)
	if not has_stock_to_sync(item):
		return False

	pushes = defaultdict(dict)
	for server, woocommerce_id, stock_values in get_stock_pushes(item, include_missing):
		pushes[server][woocommerce_id] = stock_values
	result = push_stock(pushes)
	if include_missing:
		throw_unpushed(
			item_code, result, _("The stock of {0} could not be pushed to {1}. The Error Log says why.")
		)
	elif failed := result.failed:
		frappe.throw(
			_("The stock of {0} could not be pushed to {1}. The Error Log says why.").format(
				escape_html(item_code), ", ".join(failed)
			)
		)
	return True


def push_stock(pushes: dict[str, dict[str, dict]]) -> PushResult:
	"""
	Write stock values to the products of each server (push_to_products), by server and product id
	"""
	result = PushResult()
	for server, values in pushes.items():
		result.add(push_to_products(server, values, STOCK_ERROR_TITLE))
	return result


def has_stock_to_sync(item) -> bool:
	# A template's stock lives on its variants, as in WooCommerce
	return bool(item.get("woocommerce_servers") and item.is_stock_item and not item.has_variants)


def get_stock_pushes(item, include_missing: bool = False) -> list[tuple[str, str, dict]]:
	"""
	The stock to push for an Item, as (server, product id, stock values), for each shop it is linked to that
	has stock sync on, and has the product (mark_missing_products) unless `include_missing`
	"""
	bins = frappe.get_all(
		"Bin", filters={"item_code": item.name}, fields=["warehouse", "actual_qty", "reserved_qty"]
	)

	pushes = []
	for connection in item.woocommerce_servers:
		# A connection can be left out of the stock (and price) sync, to manage it by hand in that shop
		if not (connection.woocommerce_server and connection.woocommerce_id and connection.enable_sync):
			continue
		if connection.get("woocommerce_missing") and not include_missing:
			continue
		wc_server: WooCommerceServer = frappe.get_cached_doc(
			"WooCommerce Server", connection.woocommerce_server
		)  # type: ignore
		if not (wc_server.enabled and wc_server.enable_stock_level_synchronisation):
			continue
		if item.disabled and not wc_server.push_zero_stock_for_disabled_items:
			continue

		if item.disabled:
			# Not for sale: a hook mustn't take backorders for it (on a supplier's stock, say), as its orders
			# would find no Item, so the hooks aren't asked
			pushes.append((wc_server.name, connection.woocommerce_id, dict(DISABLED_ITEM_STOCK_VALUES)))
			continue

		sales_unit = (
			get_sales_units([item.name]).get(item.name) if wc_server.get("sync_in_sales_uom") else None
		)
		stock_values = apply_stock_value_hooks(
			item,
			wc_server,
			bins,
			get_woocommerce_stock_values(
				wc_server,
				bins,
				item_disabled=False,
				conversion_factor=sales_unit.factor if sales_unit else 1.0,
			),
		)
		pushes.append((wc_server.name, connection.woocommerce_id, stock_values))
	return pushes


def get_woocommerce_stock_values(
	wc_server: WooCommerceServer, bins: list, item_disabled: bool, conversion_factor: float = 1.0
) -> dict:
	"""
	The WooCommerce Product's stock fields for an Item's Bins.

	The quantity is the stock of the server's warehouses, rounded down, as WooCommerce only takes whole
	numbers. It is in the Stock UOM, or in Sales UOMs of `conversion_factor` Stock UOMs each. The shop's backorder setting is left as it is; another app can change it, or anything else
	in writable_fields, through the woocommerce_stock_values hook.
	"""
	own_qty = 0
	if not item_disabled:
		own_warehouses = get_warehouses_with_descendants(wc_server.warehouses)
		own_qty = sum(
			(row.actual_qty or 0) - ((row.reserved_qty or 0) if wc_server.subtract_reserved_stock else 0)
			for row in bins
			if row.warehouse in own_warehouses
		)
	# Rounded to six places first, so 3 / 0.1 is 30 and not 29.999...
	return {"manage_stock": 1, "stock_quantity": max(math.floor(flt(own_qty / conversion_factor, 6)), 0)}


def apply_stock_value_hooks(item, wc_server: WooCommerceServer, bins: list, stock_values: dict) -> dict:
	"""
	Let other apps adjust the stock values before they are pushed. Each method listed under the
	`woocommerce_stock_values` hook is called as

		method(item=item, wc_server=wc_server, bins=bins, stock_values=stock_values) -> dict | None

	and returns the values to push, or None to keep them. Only WooCommerce Product writable_fields
	(stock_quantity, stock_status, backorders, ...) reach WooCommerce.
	"""
	for method in frappe.get_hooks("woocommerce_stock_values"):
		result = frappe.get_attr(method)(
			item=item, wc_server=wc_server, bins=bins, stock_values=dict(stock_values)
		)
		if result is not None:
			stock_values = result
	return stock_values


def get_warehouses_with_descendants(rows) -> set[str]:
	"""
	The warehouses in a server's warehouse table, with the warehouses under any group among them
	"""
	warehouses = set()
	for row in rows or []:
		if row.warehouse:
			# ERPNext's own tree walk, cached for the request
			warehouses.update(get_child_warehouses(row.warehouse))
	return warehouses
