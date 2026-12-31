from collections import defaultdict
from collections.abc import Collection
from dataclasses import dataclass, field

import frappe
from frappe import _
from frappe.query_builder import Criterion
from frappe.utils import cint, create_batch, cstr, escape_html

from woocommerce_conduit.tasks.sync_items import load_wc_product
from woocommerce_conduit.woocommerce.doctype.woocommerce_product.woocommerce_product import (
	WooCommerceProduct,
)
from woocommerce_conduit.woocommerce.woocommerce_api import (
	WC_BATCH_LIMIT,
	generate_woocommerce_record_name_from_domain_and_id,
)

# The Items one job of a price or stock push takes: as many as one WooCommerce batch request takes
ITEMS_PER_JOB = WC_BATCH_LIMIT
# The Number Card of the Items linked to products the shop no longer has
MISSING_PRODUCTS_CARD = "WooCommerce Products Missing in the Shop"


@dataclass
class PushResult:
	# How many products were written
	written: int = 0
	# The products that couldn't be read or written, by name, each logged where it failed
	failed: list[str] = field(default_factory=list)
	# The products the shop answered it has no such product for, by name, which aren't errors
	missing: list[str] = field(default_factory=list)

	def add(self, other: "PushResult"):
		self.written += other.written
		self.failed += other.failed
		self.missing += other.missing


def push_to_products(server: str, values: dict[str, dict], error_title: str) -> PushResult:
	"""
	Write values to the WooCommerce Products of one server, as every price and stock push does, one Item's
	or a hundred's. The products are read 100 a request with only the fields a push writes (load_products),
	and only what differs from them is sent to WooCommerce's batch endpoints, WC_BATCH_LIMIT updates a
	request, as WooCommerce dates every save as a change. A product that fails is logged, and the others go
	on.

	A product the shop answers it has no such product for (deleted for good) isn't an error: the links to it
	are marked missing in the shop (mark_missing_products), which the automatic pushes then leave out, and a
	person removes the link. A product read again unmarks its links.

	Args:
		values: the values to push to each product, by its id as Item WooCommerce Server has it
		error_title: the title of the Error Logs
	"""
	result = PushResult()
	missing = set()
	products = load_products(server, list(values), error_title, missing=missing)
	if missing:
		mark_missing_products(server, missing)
	if products:
		unmark_missing_products(server, list(products))
	updates = defaultdict(list)
	for woocommerce_id, product_values in values.items():
		name = generate_woocommerce_record_name_from_domain_and_id(server, woocommerce_id)
		if woocommerce_id in missing:
			result.missing.append(name)
			continue
		if not (product := products.get(woocommerce_id)):
			# Logged where it failed
			result.failed.append(name)
			continue
		changes = product.get_changes(product_values)
		# Shaped as a save shapes it, which leaves out the prices of a variable product, for example
		if changes and (body := product.before_db_update(changes)):
			updates[product.get_batch_endpoint()].append({"id": cint(woocommerce_id), **body})

	for endpoint, endpoint_updates in updates.items():
		for chunk in create_batch(endpoint_updates, WC_BATCH_LIMIT):
			result.add(send_updates(server, endpoint, list(chunk), error_title))
	return result


def throw_unpushed(item_code: str, result: PushResult, failed_message: str) -> None:
	"""
	Tell the person who pushed an Item from its form of the products it couldn't be pushed to: those that
	failed (`failed_message`, with the Item and the products), and those the shop no longer has
	"""
	messages = []
	if result.failed:
		messages.append(failed_message.format(escape_html(item_code), ", ".join(result.failed)))
	if result.missing:
		messages.append(
			_(
				"The shop has no product {0} any more. Remove the link from the Item's WooCommerce tab, or link"
				" the product the shop has now."
			).format(", ".join(result.missing))
		)
	if messages:
		frappe.throw("<br><br>".join(messages))


def load_products(
	server: str,
	woocommerce_ids: list[str],
	error_title: str,
	fields: list[str] | None = None,
	meta_keys: Collection[str] | None = (),
	missing: set[str] | None = None,
) -> dict[str, WooCommerceProduct]:
	"""
	These products of the server, by id, read 100 a request with only `fields`, by default those a push
	writes, and of their meta (when `fields` has it) only `meta_keys`, by default none (see
	WooCommerceDocument.get_wc_params). A variation is read with the others of its parent, which ERPNext
	knows from its Item's template, unless a field asked for isn't the same there
	(WooCommerceProduct.variation_list_has, its name say): then on its own, at `products/{id}`, as the Item
	sync reads it. A product that its list leaves out is read on its own too: a variation whose Item isn't a
	variant (linked by its SKU) or whose template isn't linked to the shop, or a product that was trashed or
	deleted. One that can't be read is logged and left out. With `missing`, the ids of those the shop answers
	it has no such product for go there, without an Error Log.
	"""
	fields = list(fields or WooCommerceProduct.writable_fields)
	through_parent = WooCommerceProduct.variation_list_has(fields)
	parents = get_variation_parents(server, woocommerce_ids)
	groups = defaultdict(list)
	for woocommerce_id in woocommerce_ids:
		parent_id = parents.get(woocommerce_id)
		if through_parent or not parent_id:
			groups[parent_id].append(woocommerce_id)

	products, unread = {}, set()
	for parent_id, ids in groups.items():
		try:
			products.update(
				WooCommerceProduct.load_records(
					server,
					ids,
					fields,
					endpoint=f"products/{parent_id}/variations" if parent_id else None,
					meta_keys=meta_keys,
				)
			)
		except Exception:
			# Reading them one by one would only ask the failing shop again
			frappe.log_error(error_title, f"{frappe.get_traceback()}\n\nProducts: {get_names(server, ids)}")
			unread.update(ids)

	for woocommerce_id in woocommerce_ids:
		if woocommerce_id in products or woocommerce_id in unread:
			continue
		name = generate_woocommerce_record_name_from_domain_and_id(server, woocommerce_id)
		try:
			products[woocommerce_id] = load_wc_product(name, meta_keys=meta_keys)
		except frappe.DoesNotExistError:
			# The shop's answer that the id is no product of it (is_invalid_id), not a failure
			if missing is None:
				frappe.log_error(error_title, f"{frappe.get_traceback()}\n\nProduct: {name}")
			else:
				missing.add(woocommerce_id)
		except Exception:
			frappe.log_error(error_title, f"{frappe.get_traceback()}\n\nProduct: {name}")
	return products


def get_linked_items(item_codes: Collection[str] | None = None) -> list[str]:
	"""
	The Items, all or among these, that are linked to a WooCommerce Product with their sync on, which the shop
	has (mark_missing_products)
	"""
	filters = {"parenttype": "Item", "enable_sync": 1, "woocommerce_missing": 0}
	if item_codes is not None:
		filters["parent"] = ["in", list(item_codes)]
	return sorted(set(frappe.get_all("Item WooCommerce Server", filters=filters, pluck="parent")))


def mark_missing_products(server: str, woocommerce_ids) -> None:
	"""
	Mark the Items' links to these products of the server as missing in the shop, which the automatic price
	and stock pushes leave out, so they don't fail on every push. A comment on each Item that wasn't marked
	says so. The link stays, for a person to remove (or to link the product the shop has now): the Number Card
	MISSING_PRODUCTS_CARD counts them.
	"""
	rows = frappe.get_all(
		"Item WooCommerce Server",
		filters={
			"parenttype": "Item",
			"woocommerce_server": server,
			"woocommerce_id": ["in", [cstr(woocommerce_id) for woocommerce_id in woocommerce_ids]],
			"woocommerce_missing": 0,
		},
		fields=["name", "parent", "woocommerce_id"],
	)
	for row in rows:
		frappe.db.set_value(
			"Item WooCommerce Server", row.name, "woocommerce_missing", 1, update_modified=False
		)
		frappe.get_doc("Item", row.parent).add_comment(
			"Info",
			_(
				"WooCommerce Server {0} has no product {1} any more, so this Item's prices and stock are no longer"
				" pushed to it. Remove the link, or link the product the shop has now."
			).format(server, row.woocommerce_id),
		)


def unmark_missing_products(server: str, woocommerce_ids) -> None:
	"""
	Unmark the links to these products of the server, which the shop has (again)
	"""
	link = frappe.qb.DocType("Item WooCommerce Server")
	(
		frappe.qb.update(link)
		.set(link.woocommerce_missing, 0)
		.where(link.parenttype == "Item")
		.where(link.woocommerce_server == server)
		.where(link.woocommerce_id.isin([cstr(woocommerce_id) for woocommerce_id in woocommerce_ids]))
		.where(link.woocommerce_missing == 1)
	).run()


@frappe.whitelist()
def count_items_missing_in_shop(filters: str | dict | list | None = None) -> dict:
	"""
	The Number Card MISSING_PRODUCTS_CARD: the Items linked to a product their shop no longer has, which it
	opens as a list. Of none it opens nothing: the desk would keep the list's filter, and show no Items the next
	time.
	"""
	frappe.has_permission("Item", "read", throw=True)
	item_codes = sorted(
		set(
			frappe.get_all(
				"Item WooCommerce Server",
				filters={"parenttype": "Item", "woocommerce_missing": 1},
				pluck="parent",
			)
		)
	)
	return {
		"value": len(item_codes),
		"fieldtype": "Int",
		"route": ["List", "Item"] if item_codes else None,
		"route_options": {"name": ["in", item_codes]} if item_codes else {},
	}


def get_variation_parents(server: str, woocommerce_ids: list[str]) -> dict[str, str]:
	"""
	The parents of those of these products of the server whose Item is a variant: the product of its
	template in the same shop, by id as text
	"""
	if not woocommerce_ids:
		return {}
	link = frappe.qb.DocType("Item WooCommerce Server")
	item = frappe.qb.DocType("Item")
	template_link = frappe.qb.DocType("Item WooCommerce Server").as_("template_link")
	rows = (  # pyright: ignore[reportCallIssue]
		frappe.qb.from_(link)
		.inner_join(item)
		.on(item.name == link.parent)
		.inner_join(template_link)
		.on(
			(template_link.parent == item.variant_of)
			& (template_link.parenttype == "Item")
			& (template_link.woocommerce_server == link.woocommerce_server)
		)
		.select(link.woocommerce_id, template_link.woocommerce_id.as_("parent_id"))
		.where(
			Criterion.all(
				[
					link.parenttype == "Item",
					link.woocommerce_server == server,
					link.woocommerce_id.isin(woocommerce_ids),
				]
			)
		)
		.run(as_dict=True)
	)
	return {row.woocommerce_id: row.parent_id for row in rows if row.parent_id}


def send_updates(server: str, endpoint: str, updates: list[dict], error_title: str) -> PushResult:
	"""
	Send one batch request: what WooCommerce took, and what it refused or couldn't take as the request
	failed, which is logged
	"""
	try:
		answers = WooCommerceProduct.write_batch(server, endpoint, updates)
	except Exception:
		# The request is logged where it failed. This says which products it held.
		names = get_names(server, [update["id"] for update in updates])
		frappe.log_error(error_title, f"{frappe.get_traceback()}\n\nProducts: {names}")
		return PushResult(
			failed=[
				generate_woocommerce_record_name_from_domain_and_id(server, update["id"])
				for update in updates
			]
		)

	result = PushResult()
	for update in updates:
		answer = answers.get(cstr(update["id"])) or {}
		if answer and "error" not in answer:
			result.written += 1
			continue
		name = generate_woocommerce_record_name_from_domain_and_id(server, update["id"])
		result.failed.append(name)
		frappe.log_error(
			error_title,
			f"WooCommerce didn't take the update of {name}: {answer.get('error') or 'no answer'}\n\n"
			f"Update: {update}",
		)
	return result


def get_names(server: str, woocommerce_ids) -> str:
	return ", ".join(
		generate_woocommerce_record_name_from_domain_and_id(server, woocommerce_id)
		for woocommerce_id in woocommerce_ids
	)
