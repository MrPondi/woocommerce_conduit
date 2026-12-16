import json
from collections.abc import Collection
from dataclasses import dataclass
from datetime import datetime

import frappe
from erpnext.stock.doctype.item.item import Item, set_item_default
from frappe import ValidationError, _
from frappe.model.naming import append_number_if_name_exists
from frappe.query_builder import Criterion
from frappe.utils import cint, convert_utc_to_system_timezone, cstr, flt, get_datetime, getdate
from frappe.utils.html_utils import clean_html, sanitize_html

from woocommerce_conduit.exceptions import SyncDisabledError
from woocommerce_conduit.integrations import check_integrations_live, skip_while_off
from woocommerce_conduit.tasks.field_map import get_mapped_values, get_meta_keys
from woocommerce_conduit.tasks.sync import unescape_text
from woocommerce_conduit.tasks.taxes import PARENT_TAX_CLASS
from woocommerce_conduit.woocommerce.doctype.item_woocommerce_server.item_woocommerce_server import (
	ItemWooCommerceServer,
)
from woocommerce_conduit.woocommerce.doctype.woocommerce_product.woocommerce_product import (
	WooCommerceProduct,
)
from woocommerce_conduit.woocommerce.doctype.woocommerce_server.woocommerce_server import (
	WooCommerceServer,
)
from woocommerce_conduit.woocommerce.woocommerce_api import (
	WC_PAGE_LIMIT,
	generate_woocommerce_record_name_from_domain_and_id,
	get_domain_and_id_from_woocommerce_record_name,
)

# Item.item_name is a Data field without a length set, so it has the default length
ITEM_NAME_LENGTH = 140

# The longest a product import runs. At about a second a product, a shop of 5000 takes an hour and a half. An
# import that stops is carried on by starting it again, as the products that have an Item are skipped.
PRODUCT_IMPORT_TIMEOUT = 2 * 60 * 60
# The most products, and variations of one product, an import reads
MAX_PRODUCTS_TO_IMPORT = 100_000
# Products that can't be an order line: a grouped product holds others, an external one is bought elsewhere
UNORDERABLE_PRODUCT_TYPES = ("grouped", "external")
# The realtime event with the progress of an import, which the server's form shows
PRODUCT_IMPORT_EVENT = "woocommerce_product_import"


class SyncedItem(Item):
	woocommerce_servers: list[ItemWooCommerceServer]


def validate_primary_connection(doc, method=None):
	"""
	Intended to be triggered by a Document Controller hook from Item. An Item has one primary WooCommerce
	connection, the first one unless another is marked.
	"""
	connections = doc.get("woocommerce_servers") or []
	primaries = [row for row in connections if row.is_primary]
	if len(primaries) > 1:
		frappe.throw(
			_("Only one WooCommerce connection can be Primary, but rows {0} are").format(
				", ".join(str(row.idx) for row in primaries)
			)
		)
	if connections and not primaries:
		connections[0].is_primary = 1


def validate_unique_connections(doc, method=None):
	"""
	Intended to be triggered by a Document Controller hook from Item. A WooCommerce product is linked to one
	Item, which its orders, prices and stock go by, so a row that links a product another Item is linked to is
	refused. Only the rows the save adds or changes are checked, so an Item that shares a product already isn't
	kept from being saved: a person moves the link to the right Item. A row the save adds or changes is no
	longer marked missing in the shop.
	"""
	before = doc.get_doc_before_save()
	known = {
		(row.woocommerce_server, cstr(row.woocommerce_id))
		for row in ((before.get("woocommerce_servers") if before else None) or [])
	}
	for row in doc.get("woocommerce_servers") or []:
		link = (row.woocommerce_server, cstr(row.woocommerce_id))
		if link in known:
			continue
		# A link to another product isn't known to be missing in the shop (mark_missing_products)
		row.woocommerce_missing = 0
		if not all(link):
			continue
		other_item = frappe.db.get_value(
			"Item WooCommerce Server",
			{
				"parenttype": "Item",
				"parentfield": "woocommerce_servers",
				"parent": ("!=", doc.name),
				"woocommerce_server": link[0],
				"woocommerce_id": link[1],
			},
			"parent",
		)
		if other_item:
			frappe.throw(
				_("Row {0}: product {1} of WooCommerce Server {2} is linked to Item {3} already").format(
					row.idx, frappe.bold(link[1]), frappe.bold(link[0]), frappe.bold(other_item)
				),
				title=_("WooCommerce Product Linked Already"),
			)


def get_primary_connection(item) -> ItemWooCommerceServer | None:
	"""
	The connection whose WooCommerce Product the Item takes its fields from. Items saved before the Primary
	flag existed have none set, so fall back to the first row, as validate_primary_connection does.
	"""
	connections = item.get("woocommerce_servers") or []
	return next(
		(row for row in connections if row.get("is_primary")), connections[0] if connections else None
	)


def find_item_by_sku(woocommerce_server: str, sku: str | None, has_variants: bool = False) -> str | None:
	"""
	An enabled Item whose code or barcode is the SKU, and that isn't linked to a product of this server yet.
	A template only with `has_variants`, which a variable product needs: no other product can be one, as a
	template can't be on a Sales Order line.
	"""
	sku = cstr(sku).strip()
	if not sku:
		return None

	# The code as the Item has it, which can differ in case
	candidates = [item_code] if (item_code := frappe.db.exists("Item", sku)) else []
	candidates += frappe.get_all(
		"Item Barcode", filters={"barcode": sku, "parenttype": "Item"}, pluck="parent", order_by="idx"
	)
	for item_code in dict.fromkeys(candidates):
		item = frappe.db.get_value("Item", item_code, ["disabled", "has_variants"], as_dict=True)
		if not item or item.disabled or bool(item.has_variants) != has_variants:
			continue
		if frappe.db.exists(
			"Item WooCommerce Server",
			{"parenttype": "Item", "parent": item_code, "woocommerce_server": woocommerce_server},
		):
			continue
		return item_code
	return None


def get_linked_item_code(woocommerce_server: str, woocommerce_id) -> str | None:
	"""
	The Item a product of a shop is linked to, disabled or not, as the sync finds it
	"""
	return frappe.db.get_value(
		"Item WooCommerce Server",
		{
			"parenttype": "Item",
			"woocommerce_server": woocommerce_server,
			"woocommerce_id": cstr(woocommerce_id),
		},
		"parent",
	)


def set_default_warehouse(item_code: str, company: str):
	"""
	Give the Item the company's default warehouse in its Item Defaults, unless it has one for the company.
	ERPNext 16 moved the default warehouse from Stock Settings to the Company, but a new Item still looks
	for it among the global defaults, where Stock Settings kept it, so it gets none unless its Item Group
	has defaults. ERPNext's set_item_default writes the row without saving the Item, so the Item's modified,
	which a pull compares with the product's, stays as it is.
	"""
	if warehouse := frappe.get_cached_value("Company", company, "default_warehouse"):
		set_item_default(item_code, company, "default_warehouse", warehouse)


@frappe.whitelist(methods=["POST"])
def start_product_import(woocommerce_server: str) -> bool:
	"""
	From the server form: make an Item for every published product of the shop that has none, in the
	background. Returns whether the import was started, which it isn't while one runs already.
	"""
	server: WooCommerceServer = frappe.get_doc("WooCommerce Server", woocommerce_server)  # type: ignore
	server.check_permission("write")
	if not server.enabled:
		frappe.throw(_("Enable WooCommerce Server {0} first").format(frappe.bold(server.name)))
	# The job makes the Items and their prices as the user who starts it, and would fail at every product
	frappe.has_permission("Item", "create", throw=True)
	if server.price_list or server.sales_price_list:
		frappe.has_permission("Item Price", "create", throw=True)
	check_integrations_live()
	return enqueue_product_import(server.name)


def enqueue_product_import(woocommerce_server: str) -> bool:
	"""
	Import the products of a shop in the background, unless an import of it runs already. For bench execute
	too, as the form's button only starts the import of its own shop.
	"""
	return bool(
		frappe.enqueue(
			import_products,
			queue="long",
			timeout=PRODUCT_IMPORT_TIMEOUT,
			job_id=f"woocommerce_product_import::{woocommerce_server}",
			deduplicate=True,
			woocommerce_server=woocommerce_server,
		)
	)


def get_products_to_import(woocommerce_server: str) -> list[tuple[str, str | None]]:
	"""
	The server's published products and variations that no Item is linked to, each product before its
	variations, as (name, the name of the variation's product). Raises when the shop can't be read.
	"""
	args = {
		"doctype": "WooCommerce Product",
		"fields": ["name"],
		# A disabled variation is private, a product not yet for sale a draft: an order brings in those
		"filters": [["WooCommerce Product", "status", "=", "publish"]],
		"servers": [woocommerce_server],
		# By id, so a product made while the pages are read doesn't move the next page on
		"order_by": "name asc",
		"page_length": MAX_PRODUCTS_TO_IMPORT,
		"strict": True,
	}
	linked = set(
		frappe.get_all(
			"Item WooCommerce Server",
			filters={"parenttype": "Item", "woocommerce_server": woocommerce_server},
			pluck="woocommerce_id",
		)
	)

	products = []
	for product in WooCommerceProduct.get_list_of_records(args):
		if product.get("type") in UNORDERABLE_PRODUCT_TYPES:
			continue
		if cstr(product["woocommerce_id"]) not in linked:
			products.append((product["name"], None))
		# A linked variable product can have new variations
		if product.get("type") == "variable":
			variations = WooCommerceProduct.get_list_of_records(
				{**args, "endpoint": f"products/{product['woocommerce_id']}/variations"}
			)
			products += [
				(variation["name"], product["name"])
				for variation in variations
				if cstr(variation["woocommerce_id"]) not in linked
			]
	return products


def import_products(woocommerce_server: str):
	"""
	Background job: make an Item for each published product of the server that has none, one after the
	other, so a variation never makes its parent's Item while the parent's own sync does. Each product is
	committed when it is made: a long transaction would hold the Item Attributes that order syncs add values
	to, and an import that stops would keep nothing. The products are read WC_PAGE_LIMIT a request
	(read_products), the variations one by one. The server's form shows the progress.
	"""
	if skip_while_off("the product import"):
		return
	try:
		products = get_products_to_import(woocommerce_server)
	except Exception:
		frappe.log_error(
			"WooCommerce Product Import Error",
			f"{frappe.get_traceback()}\n\nWooCommerce Server: {woocommerce_server}",
		)
		publish_import_progress(woocommerce_server, 0, 0, finished=True, error=True)
		frappe.msgprint(
			_("The products of {0} couldn't be read, see the Error Log").format(woocommerce_server),
			title=_("Product Import"),
			indicator="red",
			realtime=True,
		)
		return

	total, imported, skipped, failed = len(products), 0, 0, set()
	# The products read with the ones after them, and every name asked for, so a product the read left out
	# is read on its own rather than with the next ones again
	read, asked = {}, set()
	for done, (name, parent_name) in enumerate(products, start=1):
		# Its variations would fail on it again
		if parent_name in failed:
			skipped += 1
			continue
		if not parent_name and name not in asked:
			names = get_next_products(products, done - 1)
			asked.update(names)
			read = read_products(woocommerce_server, names)
		frappe.clear_messages()
		try:
			if product := read.pop(name, None):
				run_item_sync(woocommerce_product=product)
			else:
				# A variation, or a product the shop no longer lists
				run_item_sync(woocommerce_product_name=name)
		except frappe.DoesNotExistError:
			# Deleted in the shop since the list was read
			frappe.db.rollback()
			skipped += 1
		except Exception:
			# Logged where it failed (the sync, or the request to the shop): the Error Log is kept through a
			# rollback
			frappe.db.rollback()
			failed.add(name)
		else:
			# A manual commit, as the docstring says why
			frappe.db.commit()  # nosemgrep
			imported += 1
		publish_import_progress(woocommerce_server, done, total)

	publish_import_progress(
		woocommerce_server,
		total,
		total,
		finished=True,
		imported=imported,
		skipped=skipped,
		failed=len(failed),
	)
	if not total:
		message = _("Every published product of {0} has an Item already").format(woocommerce_server)
	else:
		message = _("{0} products of {1} imported, {2} skipped, {3} failed").format(
			imported, woocommerce_server, skipped, len(failed)
		)
		if failed:
			message += ". " + _("The failures are in the Error Log")
	frappe.msgprint(
		message, title=_("Product Import"), indicator="orange" if failed else "green", realtime=True
	)


def get_next_products(products: list[tuple[str, str | None]], start: int) -> list[str]:
	"""
	The names of the next WC_PAGE_LIMIT products of an import from `start` on, without the variations
	"""
	names = []
	for index in range(start, len(products)):
		name, parent_name = products[index]
		if not parent_name:
			names.append(name)
			if len(names) == WC_PAGE_LIMIT:
				break
	return names


def read_products(woocommerce_server: str, names: list[str]) -> dict[str, WooCommerceProduct]:
	"""
	These products of a server with every field, and the meta the Item sync reads (get_product_meta_keys), by
	name, read WC_PAGE_LIMIT a request (load_records). Only
	products: a variation's record at its parent's endpoint isn't the one `products/{id}` gives, which the sync
	reads (it has no `type`, for one). A product the shop no longer lists is left out, and all of them when
	the shop can't be read, which is logged. The import reads those on their own.
	"""
	ids = [get_domain_and_id_from_woocommerce_record_name(name)[1] for name in names]
	try:
		products = WooCommerceProduct.load_records(
			woocommerce_server, ids, ["*"], meta_keys=get_product_meta_keys(woocommerce_server)
		)
	except Exception:
		frappe.log_error(
			"WooCommerce Product Import Error", f"{frappe.get_traceback()}\n\nProducts: {', '.join(names)}"
		)
		return {}
	return {product.name: product for product in products.values()}


def publish_import_progress(woocommerce_server: str, done: int, total: int, **result):
	"""
	Tell the server's form, wherever it is open, how far its product import is
	"""
	frappe.publish_realtime(
		PRODUCT_IMPORT_EVENT,
		{"woocommerce_server": woocommerce_server, "done": done, "total": total, **result},
		doctype="WooCommerce Server",
		docname=woocommerce_server,
	)


@frappe.whitelist(methods=["POST"])
def sync_woocommerce_product(woocommerce_product_name: str):
	"""
	Sync one WooCommerce Product with its ERPNext Item, from the WooCommerce Product form. A click is an
	explicit request, so an Item that is already linked is updated too.
	"""
	frappe.has_permission("Item", "write", throw=True)
	check_integrations_live()
	run_item_sync(woocommerce_product_name=woocommerce_product_name, force_update=True)


@frappe.whitelist(methods=["POST"])
def sync_item_from_woocommerce(item_code: str):
	"""
	Update one ERPNext Item from its WooCommerce Product(s), from the Item form
	"""
	frappe.has_permission("Item", "write", doc=item_code, throw=True)
	check_integrations_live()
	run_item_sync(item_code=item_code, force_update=True)


def load_wc_product(
	woocommerce_product_name: str, meta_keys: Collection[str] | None = None
) -> WooCommerceProduct:
	"""
	Load a WooCommerce Product with all its fields, and of its meta only `meta_keys` when given: a page builder
	keeps megabytes there (see WooCommerceDocument.get_wc_params). The Item sync reads the keys of
	get_product_meta_keys.
	"""
	wc_product: WooCommerceProduct = frappe.get_doc(
		{"doctype": "WooCommerce Product", "name": woocommerce_product_name}
	)  # type: ignore
	wc_product.load_from_db(meta_keys=meta_keys)
	return wc_product


def load_product_to_sync(woocommerce_product_name: str) -> WooCommerceProduct:
	"""
	A WooCommerce Product as the Item sync reads it: every field, and the meta its server's Item Field Map
	reads
	"""
	server = get_domain_and_id_from_woocommerce_record_name(woocommerce_product_name)[0]
	return load_wc_product(woocommerce_product_name, get_product_meta_keys(server))


def get_product_meta_keys(woocommerce_server: str) -> list[str] | None:
	"""
	The meta keys of a product that the server's Item Field Map reads (get_meta_keys): none when it reads
	none, None for all of them
	"""
	return get_meta_keys(frappe.get_cached_doc("WooCommerce Server", woocommerce_server).item_field_map)


def has_item_price(item_code: str, price_list: str, or_template: bool = False) -> bool:
	"""
	Whether the Item has a price in the Price List, whatever its dates, unit or customer. The sync takes a
	product's prices only into the price lists its Item has none in. With `or_template`, a variant's template
	having one counts too, as ERPNext charges a variant without a price its template's, and the price push
	sends it.
	"""
	if frappe.db.exists("Item Price", {"item_code": item_code, "price_list": price_list}):
		return True
	template = or_template and frappe.db.get_value("Item", item_code, "variant_of")
	return bool(
		template and frappe.db.exists("Item Price", {"item_code": template, "price_list": price_list})
	)


def add_product_prices(item_code: str, product: WooCommerceProduct, wc_server: WooCommerceServer) -> None:
	"""
	Give a linked Item the prices of its WooCommerce Product in the server's price lists it has none in, as
	when the product is linked to it (`SynchroniseItem.create_item_prices`). A price the Item has is kept, as
	ERPNext's prices go to the shop.
	"""
	item: SyncedItem = frappe.get_doc("Item", item_code)  # type: ignore
	row = next(
		(
			row
			for row in item.woocommerce_servers
			if row.woocommerce_server == wc_server.name
			and cstr(row.woocommerce_id) == cstr(product.woocommerce_id)
		),
		None,
	)
	if row:
		SynchroniseItem(
			item=ERPNextItemToSync(item=item, item_woocommerce_server_idx=row.idx),
			woocommerce_product=product,
		).create_item_prices(wc_server)


def run_item_sync(
	item_code: str | None = None,
	item: SyncedItem | None = None,
	woocommerce_product_name: str | None = None,
	woocommerce_product: WooCommerceProduct | None = None,
	enqueue: bool = False,
	force_update: bool = False,
) -> tuple[SyncedItem | None, WooCommerceProduct | None]:
	"""
	Synchronize an ERPNext Item with its corresponding WooCommerce Product.

	This function serves as a central dispatcher for item synchronization operations.
	It can be initiated from either the ERPNext side (using item_code/item) or
	the WooCommerce side (using woocommerce_product_name/woocommerce_product).

	A product is pulled once: a missing Item is created, an Item that is already linked is left alone
	unless force_update is set (a manual sync). After that only prices and stock change, and they go from
	ERPNext to WooCommerce.

	Parameters:
	    item_code: ERPNext Item Code to synchronize
	    item: ERPNext Item document to synchronize
	    woocommerce_product_name: Name of WooCommerce Product to synchronize
	    woocommerce_product: WooCommerce Product document to synchronize
	    enqueue: Whether to process synchronization in background
	    force_update: Update an Item that already exists from its WooCommerce Product

	Returns:
	    tuple: (ERPNext Item, WooCommerce Product) after synchronization

	Raises:
	    ValueError: If no valid input parameters are provided
	    ValidationError: If no WooCommerce Servers are defined for the item
	"""
	if not any([item_code, item, woocommerce_product_name, woocommerce_product]):
		raise ValueError(
			"At least one of item_code, item, woocommerce_product_name, or woocommerce_product parameters is required"
		)
	if enqueue:
		# Only pass names, documents (and the API clients they hold) don't belong in a job payload.
		# The job loads the product again, which also gives it every field and not just the list's.
		if woocommerce_product_name or woocommerce_product:
			kwargs = {"woocommerce_product_name": woocommerce_product_name or woocommerce_product.name}  # type: ignore
		else:
			kwargs = {"item_code": item_code or item.name}  # type: ignore
		frappe.enqueue(
			run_item_sync,
			queue="long",
			timeout=300,
			now=bool(frappe.in_test),
			force_update=force_update,
			**kwargs,
		)
		return None, None

	sync = None
	erpnext_item = item

	# Case 1: Sync initiated from WooCommerce side
	if woocommerce_product_name or woocommerce_product:
		wc_product = woocommerce_product
		if not wc_product:
			wc_product = load_product_to_sync(woocommerce_product_name)  # type: ignore

		sync = SynchroniseItem(woocommerce_product=wc_product, force_update=force_update)
		sync.run()

	# Case 2: Sync initiated from ERPNext side
	elif item_code or erpnext_item:
		if not erpnext_item:
			erpnext_item: SyncedItem = frappe.get_doc("Item", item_code)  # type: ignore

		if not erpnext_item.woocommerce_servers:
			frappe.throw(_("No WooCommerce Servers defined for Item {0}").format(erpnext_item.name))

		# Sync with each linked WooCommerce server. run() logs its own errors, so carry on with the other
		# servers and raise afterwards.
		errors = []
		for wc_server in erpnext_item.woocommerce_servers:
			if not wc_server.woocommerce_server:
				frappe.msgprint(
					_("WooCommerce Server not specified for entry #{0} in Item {1}").format(
						wc_server.idx, erpnext_item.name
					),
					indicator="red",
					alert=True,
				)
				continue

			sync = SynchroniseItem(
				item=ERPNextItemToSync(item=erpnext_item, item_woocommerce_server_idx=wc_server.idx),
				force_update=force_update,
			)
			try:
				sync.run()
			except Exception as err:
				errors.append(err)
		if errors:
			raise errors[0]

	# Return the synchronized item and product
	# If multiple servers were synced, returns the last one processed
	if sync:
		return (
			sync.item.item if sync.item else None,
			sync.woocommerce_product if sync.woocommerce_product else None,
		)
	else:
		return None, None


@dataclass
class ERPNextItemToSync:
	"""Class for keeping track of an ERPNext Item and the relevant WooCommerce Server to sync to"""

	item: SyncedItem
	item_woocommerce_server_idx: int

	@property
	def item_woocommerce_server(self):
		return self.item.woocommerce_servers[self.item_woocommerce_server_idx - 1]

	@property
	def is_primary(self) -> bool:
		primary = get_primary_connection(self.item)
		return bool(primary) and primary.idx == self.item_woocommerce_server_idx


class SynchroniseItem:
	"""
	Class for managing synchronisation of WooCommerce Product with ERPNext Item
	"""

	def __init__(
		self,
		item: ERPNextItemToSync | None = None,
		woocommerce_product: WooCommerceProduct | None = None,
		force_update: bool = False,
	) -> None:
		self.item = item
		self.woocommerce_product = woocommerce_product  # type: ignore
		self.force_update = force_update

	def run(self):
		"""
		Run synchronisation
		"""
		try:
			self.get_corresponding_item_or_product()
			self.sync_wc_product_with_erpnext_item()
		except Exception as err:
			try:
				woocommerce_product_dict = (
					self.woocommerce_product.as_dict()
					if isinstance(self.woocommerce_product, WooCommerceProduct)
					else self.woocommerce_product
				)
				item_dict = (
					(self.item.item.as_dict() if isinstance(self.item.item, SyncedItem) else self.item.item)
					if self.item
					else None
				)
			except ValidationError:
				woocommerce_product_dict = self.woocommerce_product
				item_dict = self.item.item if self.item else None
			error_message = f"{frappe.get_traceback()}\n\nItem Data: \n{str(item_dict) if self.item else ''}\n\nWC Product Data \n{str(woocommerce_product_dict) if self.woocommerce_product else ''})"
			frappe.log_error("WooCommerce Error", error_message)
			raise err

	def get_corresponding_item_or_product(self):
		"""
		If we have an ERPNext Item, get the corresponding WooCommerce Product
		If we have a WooCommerce Product, get the corresponding ERPNext Item
		"""
		if self.item and not self.woocommerce_product and self.item.item_woocommerce_server.woocommerce_id:
			# Validate that this Item's WooCommerce Server has sync enabled
			wc_server: WooCommerceServer = frappe.get_cached_doc(
				"WooCommerce Server", self.item.item_woocommerce_server.woocommerce_server
			)  # type: ignore
			if not wc_server.enabled:
				raise SyncDisabledError(wc_server)

			# The WooCommerce Server is named after its domain, as the WooCommerce Product names are
			self.woocommerce_product = load_product_to_sync(
				generate_woocommerce_record_name_from_domain_and_id(
					wc_server.name, self.item.item_woocommerce_server.woocommerce_id
				)
			)

		if self.woocommerce_product and not self.item:
			self.get_erpnext_item()

	def get_erpnext_item(self):
		"""
		Get erpnext item for a WooCommerce Product
		"""
		if not self.woocommerce_product:
			raise ValueError("woocommerce_product required")
		if not all([self.woocommerce_product.woocommerce_server, self.woocommerce_product.woocommerce_id]):
			raise ValueError("Both woocommerce_server and woocommerce_id required")

		iws = frappe.qb.DocType("Item WooCommerce Server")
		itm = frappe.qb.DocType("Item")

		and_conditions = [
			iws.woocommerce_server == self.woocommerce_product.woocommerce_server,
			# The id is text in the table. Compared as a number, MariaDB would read every row.
			iws.woocommerce_id == cstr(self.woocommerce_product.woocommerce_id),
		]

		item_codes = (  # pyright: ignore[reportCallIssue]
			frappe.qb.from_(iws)
			.join(itm)
			.on(iws.parent == itm.name)
			.where(Criterion.all(and_conditions))
			.select(iws.parent, iws.name)
			.limit(1)
		).run(as_dict=True)

		found_item: SyncedItem | None = frappe.get_doc("Item", item_codes[0].parent) if item_codes else None  # type: ignore
		if found_item:
			self.item = ERPNextItemToSync(
				item=found_item,
				item_woocommerce_server_idx=next(
					server.idx
					for server in found_item.woocommerce_servers
					if server.name == item_codes[0].name
				),
			)

	def sync_wc_product_with_erpnext_item(self):
		"""
		Synchronise an ERPNext Item from its WooCommerce Product
		"""
		if self.woocommerce_product and not self.item:
			# create missing item in ERPNext
			self.create_item()
		elif self.item and self.woocommerce_product and self.force_update:
			# A product is pulled once, when it is created. Later pulls (orders, the product list) leave a
			# linked Item alone; only a manual sync updates it.
			# Check the sync hash. It's a Datetime field, so it reads back as a datetime and WooCommerce's
			# date_modified is a string: compare them as datetimes.
			last_sync_hash = self.item.item_woocommerce_server.woocommerce_last_sync_hash
			if not last_sync_hash or get_datetime(last_sync_hash) != get_datetime(
				self.woocommerce_product.woocommerce_date_modified
			):
				# Only WooCommerce updates the Item. An Item is shared by every shop it is linked to, so
				# its fields are never written back; prices go to WooCommerce through the price sync.
				# A newer Item means it was edited in ERPNext since, which a pull must not undo.
				if self.get_wc_modified_in_system_timezone() > get_datetime(self.item.item.modified):
					self.update_item()

	def get_wc_modified_in_system_timezone(self) -> datetime:
		return get_modified_in_system_timezone(self.woocommerce_product)  # type: ignore

	def update_item(self):
		"""
		Update the ERPNext Item with fields from it's corresponding WooCommerce Product
		"""
		if not self.woocommerce_product or not self.item:
			return

		# Only the primary shop fills in the Item. The others keep their own name, description, etc.,
		# which would otherwise overwrite each other on the shared Item.
		if not self.item.is_primary:
			self.set_sync_hash()
			return

		item_dirty = False
		wc_item_name = to_item_name(self.woocommerce_product.woocommerce_name)
		if wc_item_name and self.item.item.item_name != wc_item_name:
			self.item.item.item_name = wc_item_name
			item_dirty = True

		fields_updated, self.item.item = self.set_item_fields(self.item.item)

		wc_server: WooCommerceServer = frappe.get_cached_doc(
			"WooCommerce Server", self.woocommerce_product.woocommerce_server
		)  # type: ignore

		if (
			wc_server.enable_image_sync
			and self.woocommerce_product.image
			and self.item.item.image != self.woocommerce_product.image
		):
			self.item.item.image = self.woocommerce_product.image
			item_dirty = True

		item_dirty |= self._set_item_tax_template(self.item.item, wc_server)

		if item_dirty or fields_updated:
			self.item.item.flags.created_by_sync = True
			self.item.item.save()

		self.set_sync_hash()

	def create_item(self):
		"""
		Create a new ERPNext Item from a WooCommerce Product, or link the product to the Item of its SKU when
		the server names Items by SKU.
		"""
		if not self.woocommerce_product:
			raise ValueError("WooCommerce product is required")

		# Get WooCommerce server config
		wc_server: WooCommerceServer = frappe.get_cached_doc(
			"WooCommerce Server", self.woocommerce_product.woocommerce_server
		)  # type: ignore

		# The Item of the SKU is this product, made by hand or for another shop. Looked for first, so nothing
		# is made for a variation (its parent, attributes) that is linked.
		if wc_server.name_by == "Product SKU" and (
			item_code := find_item_by_sku(
				wc_server.name,
				self.woocommerce_product.sku,
				has_variants=self.woocommerce_product.type == "variable",
			)
		):
			self.link_item(item_code, wc_server)
			return

		# Create new Item document
		item: SyncedItem = frappe.new_doc("Item")  # type: ignore

		# Set up Item based on product type
		self._handle_product_variants(item)

		# Set core item fields
		self._set_core_item_fields(item, wc_server)
		self._set_item_tax_template(item, wc_server)

		# Set mapped fields from WooCommerce
		_modified, item = self.set_item_fields(item=item)

		# Set item flags and insert
		item.flags.created_by_sync = True
		item.flags.ignore_mandatory = True
		item.insert()
		# Only after the insert, as ERPNext gives an Item without defaults those of its Item Group
		set_default_warehouse(item.name, wc_server.company)

		# Update self reference
		self.item = ERPNextItemToSync(
			item=item,
			item_woocommerce_server_idx=next(
				iws.idx
				for iws in item.woocommerce_servers
				if iws.woocommerce_server == self.woocommerce_product.woocommerce_server
			),
		)

		# Prices are pulled once, with the Item. From then on ERPNext owns them and the price sync pushes them.
		self.create_item_prices(wc_server)

		# Update sync hash
		self.set_sync_hash()

	def link_item(self, item_code: str, wc_server: WooCommerceServer):
		"""
		Link the WooCommerce Product to an Item that exists. The Item keeps its fields, as a person or another
		shop fills them in. It takes the product's prices for the price lists it has none in, as the price
		sync would otherwise end a sale that runs in the shop, and the default warehouse of the server's
		company when it has none for that company.
		"""
		item: SyncedItem = frappe.get_doc("Item", item_code)  # type: ignore
		row = item.append(
			"woocommerce_servers",
			{
				"woocommerce_server": wc_server.name,
				"woocommerce_id": self.woocommerce_product.woocommerce_id,  # type: ignore
				"enable_sync": 1,
			},
		)
		item.flags.created_by_sync = True
		item.save()
		# After the save, which gives an Item without defaults those of its Item Group
		set_default_warehouse(item_code, wc_server.company)

		self.item = ERPNextItemToSync(item=item, item_woocommerce_server_idx=row.idx)
		self.create_item_prices(wc_server)
		self.set_sync_hash()

	def create_item_prices(self, wc_server: WooCommerceServer):
		"""
		Create the Item Prices of an Item from its WooCommerce Product: the regular price in the server's Price
		List and a running or scheduled sale in its Sales Price List, each only where the Item has none. A new
		Item, one a product is linked to, and an order's Item without a price (`add_product_prices`) get them.
		"""
		product = self.woocommerce_product
		if not product or not self.item or product.type == "variable":
			# A variable product's prices live on its variations
			return

		if wc_server.price_list and (regular_price := flt(product.regular_price)) > 0:
			self._insert_item_price(wc_server.price_list, regular_price)

		if wc_server.sales_price_list and (sale_price := flt(product.sale_price)) > 0:
			self._insert_item_price(
				wc_server.sales_price_list,
				sale_price,
				valid_from=getdate(product.date_on_sale_from) if product.date_on_sale_from else None,
				valid_upto=getdate(product.date_on_sale_to) if product.date_on_sale_to else None,
			)

	def _insert_item_price(self, price_list: str, rate: float, valid_from=None, valid_upto=None):
		item_code = self.item.item.name  # type: ignore
		if has_item_price(item_code, price_list):
			return
		item_price = frappe.get_doc(
			{
				"doctype": "Item Price",
				"item_code": item_code,
				"price_list": price_list,
				"price_list_rate": rate,
				"valid_from": valid_from,
				"valid_upto": valid_upto,
			}
		)
		# The price came from WooCommerce, so don't push it straight back
		item_price.flags.created_by_sync = True
		item_price.insert()

	def _set_item_tax_template(self, item: SyncedItem, wc_server: WooCommerceServer) -> bool:
		"""
		Put the Item Tax Template of the product's tax class in the Item's tax row without a tax category.
		Rows with a tax category are left as they are. Returns whether the Item changed.
		"""
		if not (template := self.get_item_tax_template(item, wc_server)):
			return False
		row = next((row for row in item.get("taxes", []) if not row.tax_category), None)
		if row and row.item_tax_template == template:
			return False
		if not row:
			row = item.append("taxes")
		row.item_tax_template = template
		return True

	def get_item_tax_template(self, item: SyncedItem, wc_server: WooCommerceServer) -> str | None:
		product = self.woocommerce_product
		if not product:
			return None
		# A variation in its product's class has the template of the product's Item
		if product.tax_class == PARENT_TAX_CLASS and item.variant_of:
			parent = frappe.get_cached_doc("Item", item.variant_of)
			return next((row.item_tax_template for row in parent.taxes if not row.tax_category), None)
		return wc_server.get_item_tax_template(product.tax_class)

	def _handle_product_variants(self, item: SyncedItem):
		"""
		Handle variant-related setup for the item based on product type.

		Args:
			item: The ERPNext item being created
		"""
		if not self.woocommerce_product:
			return

		# Handle variants based on product type
		if self.woocommerce_product.type in ["variable", "variation"]:
			spellings = self.create_or_update_item_attributes()

			# Add attributes to item
			for wc_attribute in self.get_product_attributes():
				row = item.append("attributes")
				row.attribute = wc_attribute["name"]
				if self.woocommerce_product.type == "variation":
					# As the Item Attribute spells it: ERPNext refuses a variant value it doesn't have exactly
					option = wc_attribute["option"]
					row.attribute_value = spellings.get(wc_attribute["name"], {}).get(option.lower(), option)

		# Set up variant configuration
		if self.woocommerce_product.type == "variable":
			item.has_variants = 1
		elif self.woocommerce_product.type == "variation":
			# Without its parent the variation would become a standalone Item, which a later pull no longer
			# fixes, so fail instead
			parent_item = self._get_or_create_parent_item()
			if not parent_item:
				frappe.throw(
					_("Parent product {0} of WooCommerce variation {1} could not be synced").format(
						self.woocommerce_product.parent_id, self.woocommerce_product.name
					)
				)
			item.variant_of = parent_item.item_code

	def _get_or_create_parent_item(self):
		"""
		Get or create parent item for a variation product.

		Returns:
			The parent item or None
		"""
		if not self.woocommerce_product or not self.woocommerce_product.parent_id:
			return None

		server, parent_id = self.woocommerce_product.woocommerce_server, self.woocommerce_product.parent_id
		# A linked parent is left alone by its sync, which would only ask the shop for it again
		if item_code := get_linked_item_code(server, parent_id):
			return frappe.get_doc("Item", item_code)
		parent_item, _parent_wc_product = run_item_sync(
			woocommerce_product_name=generate_woocommerce_record_name_from_domain_and_id(server, parent_id)
		)
		return parent_item

	def _set_core_item_fields(self, item: SyncedItem, wc_server: WooCommerceServer):
		"""
		Set core fields on the item document.

		Args:
			item: The ERPNext item being created
			wc_server: The WooCommerce server configuration
		"""
		if not self.woocommerce_product:
			return

		# Set item code based on server configuration. A code that is taken gets a number: an id repeats
		# across shops, and an Item of the SKU that create_item didn't link to isn't this product's.
		code = str(self.woocommerce_product.woocommerce_id)
		if wc_server.name_by == "Product SKU" and (sku := cstr(self.woocommerce_product.sku).strip()):
			code = sku
		item.item_code = append_number_if_name_exists("Item", code)

		# Set basic item properties
		item.stock_uom = wc_server.uom or _("Nos")
		item.item_group = wc_server.item_group
		item.item_name = to_item_name(self.woocommerce_product.woocommerce_name)

		# Link to WooCommerce server
		row = item.append("woocommerce_servers")
		row.woocommerce_id = self.woocommerce_product.woocommerce_id
		row.woocommerce_server = wc_server.name
		row.enable_sync = 1

		# Set image if enabled
		if wc_server.enable_image_sync and self.woocommerce_product.image:
			item.image = self.woocommerce_product.image

	def get_product_attributes(self) -> list[dict]:
		"""
		The product's attributes, their options as plain text: WordPress keeps the term names of global
		attributes HTML-escaped. The names stay as they are, as WooCommerce keeps attribute labels unescaped.
		"""
		if not self.woocommerce_product or not self.woocommerce_product.get("attributes"):
			return []
		wc_attributes = json.loads(self.woocommerce_product.attributes)
		for wc_attribute in wc_attributes:
			if "option" in wc_attribute:
				wc_attribute["option"] = unescape_text(wc_attribute["option"])
			if "options" in wc_attribute:
				wc_attribute["options"] = [unescape_text(option) for option in wc_attribute["options"]]
		return wc_attributes

	def create_or_update_item_attributes(self) -> dict[str, dict[str, str]]:
		"""
		Create the product's Item Attributes, or add the values they lack.

		Returns:
			How each attribute spells each of its values, by the value in lower case
		"""
		spellings = {}
		for wc_attribute in self.get_product_attributes():
			attribute_name = wc_attribute["name"]
			item_attribute = self._get_or_create_attribute(attribute_name)

			# Get attribute options based on product type
			options = self._get_attribute_options(wc_attribute)

			# Item Attributes are shared between products, so only add the values that are missing
			added = self._add_missing_attribute_values(item_attribute, options)
			spellings[attribute_name] = {
				val.attribute_value.lower(): val.attribute_value
				for val in item_attribute.item_attribute_values
			}
			if not added and not item_attribute.is_new():
				continue

			item_attribute.flags.ignore_mandatory = True
			if item_attribute.is_new():
				item_attribute.insert()
			else:
				item_attribute.save()
		return spellings

	def _get_or_create_attribute(self, attribute_name):
		"""Helper method to get or create an attribute"""
		if frappe.db.exists("Item Attribute", attribute_name):
			return frappe.get_doc("Item Attribute", attribute_name)
		else:
			return frappe.get_doc({"doctype": "Item Attribute", "attribute_name": attribute_name})

	def _get_attribute_options(self, wc_attribute):
		"""Helper method to get attribute options"""
		if not self.woocommerce_product:
			return []
		return (
			wc_attribute["options"]
			if self.woocommerce_product.type == "variable"
			else [wc_attribute["option"]]
		)

	def _add_missing_attribute_values(self, item_attribute, options) -> bool:
		"""
		Add the options the attribute doesn't have yet, whatever their case: ERPNext refuses two values that
		differ only in case. Values other products use are kept.

		Returns:
			bool: whether any value was added
		"""
		existing_values = {val.attribute_value.lower() for val in item_attribute.item_attribute_values}
		existing_abbrs = {(val.abbr or "").lower() for val in item_attribute.item_attribute_values}
		added = False
		for option in options:
			if option.lower() in existing_values:
				continue
			# ERPNext requires a unique abbreviation per attribute
			abbr = base_abbr = option.replace(" ", "")
			suffix = 1
			while abbr.lower() in existing_abbrs:
				suffix += 1
				abbr = f"{base_abbr}{suffix}"
			row = item_attribute.append("item_attribute_values")
			row.attribute_value = option
			row.abbr = abbr
			existing_values.add(option.lower())
			existing_abbrs.add(abbr.lower())
			added = True
		return added

	def set_item_fields(self, item: SyncedItem) -> tuple[bool, SyncedItem]:
		"""
		Synchronize values from WooCommerce fields to ERPNext item fields
		based on field mappings configured in WooCommerce Server.

		Args:
			item: The ERPNext item to update

		Returns:
			tuple: (was_modified, updated_item)
		"""
		if not (item and self.woocommerce_product):
			return False, item

		# Get WooCommerce server config
		wc_server: WooCommerceServer = frappe.get_cached_doc(
			"WooCommerce Server", self.woocommerce_product.woocommerce_server
		)  # type: ignore

		# Exit early if no field mappings exist
		if not wc_server.item_field_map:
			return False, item

		# Only touch fields that differ, so an unchanged product doesn't save (and re-date) the Item
		changes = get_item_field_changes(item, self.woocommerce_product, wc_server.item_field_map, item.meta)
		for fieldname, value in changes.items():
			item.set(fieldname, value)
		return bool(changes), item

	def set_sync_hash(self):
		"""
		Set the last sync hash value using db.set_value, as it does not call the ORM triggers
		and it does not update the modified timestamp (by using the update_modified parameter)
		"""
		if not self.woocommerce_product or not self.item:
			return
		iws_name = self.item.item_woocommerce_server.name
		if not iws_name:
			return
		frappe.db.set_value(
			"Item WooCommerce Server",
			iws_name,
			"woocommerce_last_sync_hash",
			self.woocommerce_product.woocommerce_date_modified,
			update_modified=False,
		)


def get_modified_in_system_timezone(product: WooCommerceProduct) -> datetime:
	"""
	When the product last changed, in ERPNext's timezone. WooCommerce's date_modified is in the shop's
	timezone, and Item.modified in ERPNext's, so compare via date_modified_gmt when the product has it.
	"""
	if date_modified_gmt := product.get("date_modified_gmt"):
		return convert_utc_to_system_timezone(get_datetime(date_modified_gmt)).replace(tzinfo=None)
	return get_datetime(product.woocommerce_date_modified)


def get_item_field_changes(values, product: WooCommerceProduct, rows, meta) -> dict:
	"""
	The values the rows of an Item Field Map give an Item from its product, where they differ from the
	Item's `values` (the Item, or a dict of its fields), each as the Item's save would store it (as_saved)
	"""
	# The product as the doctype has it, its JSON fields decoded, for the paths to run on
	record = product.deserialize_attributes_of_type_dict_or_list(product.to_dict())
	changes = {}
	for fieldname, value in get_mapped_values(rows, record, meta, product.name).items():
		value = as_saved(meta.get_field(fieldname), value, values.get("item_name"))
		if not values_match(values.get(fieldname), value):
			changes[fieldname] = value
	return changes


# The fields Frappe doesn't sanitise on save (Document._sanitize_content), besides those that ignore the XSS filter
UNSANITISED_FIELDTYPES = ("Attach", "Attach Image", "Barcode", "Code", "JSON")


def as_saved(df, value, item_name: str | None = None):
	"""
	A mapped value as an Item's save stores it, so it is compared with what the Item keeps rather than taken for
	a change on every sync. The save first has ERPNext clean the description of the markup it doesn't keep when
	Stock Settings says so (Item.validate_description), then Frappe sanitise any text with markup, as
	Document._sanitize_content calls it.
	"""
	if not (df and isinstance(value, str)) or ("<" not in value and ">" not in value):
		return value
	if (
		df.fieldname == "description"
		and value != item_name
		and cint(frappe.db.get_single_value("Stock Settings", "clean_description_html"))
	):
		value = clean_html(value)
	if (
		df.get("ignore_xss_filter")
		or df.fieldtype in UNSANITISED_FIELDTYPES
		or (df.fieldtype in ("Data", "Small Text", "Text") and df.get("options") == "Email")
	):
		return value
	return sanitize_html(value, linkify=df.fieldtype == "Text Editor")


def to_item_name(wc_name: str | None) -> str | None:
	"""
	A WooCommerce product name as an Item name: plain text, as WordPress keeps the name HTML-escaped when the
	user who saved it can't post HTML, and capped in length, as the Item name is a Data field. Unescaped
	first, so an entity isn't cut in half.
	"""
	return unescape_text(wc_name)[:ITEM_NAME_LENGTH] if wc_name else wc_name


def values_match(erpnext_value, wc_value) -> bool:
	"""
	Compare an ERPNext and a WooCommerce value. WooCommerce sends numbers as strings ("10.00") and empty
	values as "", while ERPNext has 10.0 and None, which are the same value.
	"""
	if erpnext_value == wc_value or (erpnext_value in (None, "") and wc_value in (None, "")):
		return True
	if isinstance(erpnext_value, int | float) or isinstance(wc_value, int | float):
		try:
			return float(erpnext_value or 0) == float(wc_value or 0)
		except TypeError, ValueError:
			return False
	return False
