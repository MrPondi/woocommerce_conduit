import json
from collections import defaultdict
from datetime import date, datetime, time
from urllib.parse import quote

import frappe
from erpnext.stock.get_item_details import get_item_prices_for_stock_uom, get_price_list_rate_for
from frappe import _, _dict, qb
from frappe.desk.doctype.notification_log.notification_log import enqueue_create_notification
from frappe.query_builder import Criterion
from frappe.query_builder.functions import IfNull
from frappe.utils import create_batch, escape_html, flt, get_datetime, getdate, today

from woocommerce_conduit.integrations import check_integrations_live, skip_while_off
from woocommerce_conduit.tasks.product_push import PushResult, push_to_products, throw_unpushed
from woocommerce_conduit.tasks.sync import (
	NOTIFICATION_TYPE,
	enqueue_after_commit_unless_queued,
	enqueue_unless_queued,
	get_notified_users,
	get_sales_units,
)
from woocommerce_conduit.woocommerce.doctype.woocommerce_server.woocommerce_server import (
	WooCommerceServer,
)

# The Items one job of the daily push takes: as many as one WooCommerce batch request takes
ITEMS_PER_JOB = 100
# The Items a notice of Items without a price names, the rest are counted
MAX_ITEMS_NAMED = 20
# The most Items the notice's link lists by name, beyond which it lists the shop's linked Items
MAX_ITEMS_LINKED = 100


def _format_sale_date(date_value, end_of_day: bool = False) -> str | None:
	"""
	Convert an ERPNext Date value (string or date object) to the ISO 8601 datetime string the
	WooCommerce REST API expects, or None to clear the field. The REST API stores the moment as sent, and
	WooCommerce ends a sale at its end date, so a sale's last day (`end_of_day`, ERPNext's Valid Upto, which
	includes that day) is sent as its last second, as wp-admin saves it.
	"""
	if not date_value or not (value := get_datetime(date_value)):
		return None
	if end_of_day:
		value = datetime.combine(value.date(), time(23, 59, 59))
	return value.strftime("%Y-%m-%dT%H:%M:%S")


def pick_sale(rows: list, on_date: date):
	"""
	The sale of a product to show in the shop, of those that haven't ended: the running one that ERPNext
	would charge (the one that started last), else the next one to start, which WooCommerce schedules
	"""
	running = [row for row in rows if not row.valid_from or getdate(row.valid_from) <= on_date]
	if running:
		return max(running, key=lambda row: getdate(row.valid_from or "2000-01-01"))
	return min(rows, key=lambda row: getdate(row.valid_from))


def item_wide_price_conditions(ip) -> list:
	"""
	Conditions restricting an Item Price query to rows that apply to the whole item.
	"""
	return [
		IfNull(ip.batch_no, "") == "",
		IfNull(ip.customer, "") == "",
		IfNull(ip.supplier, "") == "",
	]


def get_templates(connections: list) -> dict[str, str]:
	"""
	The templates of the variants among these Items, by the variant's code
	"""
	return {
		connection.item_code: connection.variant_of
		for connection in connections
		if connection.get("variant_of")
	}


def price_sync_is_enabled() -> bool:
	"""
	Whether any WooCommerce Server has its price sync switched on
	"""
	return bool(frappe.db.exists("WooCommerce Server", {"enabled": 1, "enable_price_list_sync": 1}))


def get_price_sync_servers() -> list[WooCommerceServer]:
	"""
	The enabled WooCommerce Servers that have their price sync switched on
	"""
	return [
		frappe.get_cached_doc("WooCommerce Server", name)  # type: ignore
		for name in frappe.get_all(
			"WooCommerce Server", filters={"enabled": 1, "enable_price_list_sync": 1}, pluck="name"
		)
	]


def update_item_price_for_woocommerce_item_from_hook(doc, method=None):
	"""
	Intended to be triggered by the on_update and on_trash of an Item Price. Pushes the Item's prices once
	the change is committed, so a deleted Item Price is gone by then.
	"""
	if frappe.in_test or doc.flags.created_by_sync or not price_sync_is_enabled():
		return
	if skip_while_off("the price push"):
		return
	# Only the name goes in the job. It runs after the commit, so it reads the saved price.
	enqueue_after_commit_unless_queued(
		"woocommerce_conduit.tasks.sync_item_prices.run_item_price_sync",
		job_id=get_price_sync_job_id(doc.item_code),
		item_code=doc.item_code,
	)


def run_item_price_sync_in_background():
	"""
	Push the prices of every Item linked to a WooCommerce Product, ITEMS_PER_JOB Items a job
	"""
	if not price_sync_is_enabled() or skip_while_off("the daily price push"):
		return

	# Once a day, here rather than in each job, which only sees its own Items
	for server in get_price_sync_servers():
		try:
			notify_items_without_price(server)
		except Exception:
			frappe.log_error("WooCommerce Error: Price List Sync", frappe.get_traceback())

	# Not those whose only links are to products the shop no longer has (mark_missing_products)
	item_codes = sorted(
		set(
			frappe.get_all(
				"Item WooCommerce Server",
				filters={"parenttype": "Item", "enable_sync": 1, "woocommerce_missing": 0},
				pluck="parent",
			)
		)
	)
	for item_codes_of_job in create_batch(item_codes, ITEMS_PER_JOB):
		frappe.enqueue(run_item_price_sync, queue="long", timeout=1800, item_codes=list(item_codes_of_job))


# How many variants a template's push from the Item form pushes in the request, past which it is a job
MAX_VARIANTS_PUSHED_IN_REQUEST = 10


@frappe.whitelist(methods=["POST"])
def sync_item_price_to_woocommerce(item_code: str) -> dict | None:
	"""
	Push one Item's prices to WooCommerce, from the Item form. A template's goes with its variants
	(run_item_price_sync), in a job of the Item Price hook's when it has more than MAX_VARIANTS_PUSHED_IN_REQUEST,
	which the form is told of: `{"queued": True, "variants": n}`.
	"""
	frappe.has_permission("Item", "write", doc=item_code, throw=True)
	if not price_sync_is_enabled():
		frappe.throw(_("Price sync is not enabled on any WooCommerce Server"))
	check_integrations_live()
	variants = frappe.db.count("Item", {"variant_of": item_code})
	if variants > MAX_VARIANTS_PUSHED_IN_REQUEST:
		# A person's push tries the products the shop had no more, too
		enqueue_unless_queued(
			"woocommerce_conduit.tasks.sync_item_prices.run_item_price_sync",
			get_price_sync_job_id(item_code),
			item_code=item_code,
			include_missing=True,
		)
		return {"queued": True, "variants": variants}
	result = run_item_price_sync(item_code=item_code, include_missing=True)
	throw_unpushed(
		item_code, result, _("The prices of {0} could not be pushed to {1}. The Error Log says why.")
	)
	return None


def get_price_sync_job_id(item_code: str) -> str:
	"""
	The id of the job that pushes an Item's prices, of the hook and the Item form alike
	"""
	return f"woocommerce_price_sync::{item_code}"


def run_item_price_sync(
	item_code: str | None = None, item_codes: list[str] | None = None, include_missing: bool = False
) -> PushResult:
	"""
	Push the prices of one Item (the Item Price hook, the Item form), with its variants when it is a template,
	whose price they take when they have none, or of a list of them (a job of the daily push), their products
	read and written in batches. A product that fails is logged, and the others go on. The links to products
	the shop no longer has are left out (mark_missing_products), unless `include_missing`.
	"""
	# A job queued before the switch went off. The Item form checked it already.
	if skip_while_off("the price push"):
		return PushResult()
	if item_code:
		# A template's price is that of its variants without one of their own
		item_codes = [item_code, *frappe.get_all("Item", filters={"variant_of": item_code}, pluck="name")]
	sync = SynchroniseItemPrice(item_codes=item_codes, include_missing=include_missing)
	sync.run()
	return sync.result


def notify_items_without_price(server: WooCommerceServer) -> None:
	"""
	Tell the System Managers of the Items linked to the shop that the price push leaves out, having no price
	in the server's Price List today (deleted, past its Valid Upto, never set, or of 0): the shop goes on selling
	them at the last price ERPNext sent, and nothing else says so. The push leaves them out rather than
	clearing the price, as WooCommerce takes a product with no regular price off sale.
	"""
	sync = SynchroniseItemPrice(servers=[server])
	sync.wc_server = server
	sync.get_erpnext_item_prices()
	if sync.items_without_price:
		send_items_without_price_notification(server, sync.items_without_price)


def send_items_without_price_notification(server: WooCommerceServer | _dict, item_codes: list[str]) -> None:
	"""
	A notification in the desk's bell, without an email, that leads to the Items
	"""
	named = ", ".join(escape_html(item_code) for item_code in item_codes[:MAX_ITEMS_NAMED])
	if len(item_codes) > MAX_ITEMS_NAMED:
		named += " " + _("and {0} more").format(len(item_codes) - MAX_ITEMS_NAMED)
	if len(item_codes) <= MAX_ITEMS_LINKED:
		link = "/app/item?name=" + quote(json.dumps(["in", item_codes], separators=(",", ":")))
	else:
		link = f"/app/item?woocommerce_server={quote(server.name)}"
	enqueue_create_notification(
		get_notified_users(),
		{
			"type": NOTIFICATION_TYPE,
			"document_type": "WooCommerce Server",
			"document_name": server.name,
			"link": link,
			"subject": _("Items of {0} without a price in {1}, left out of the price push: {2}").format(
				escape_html(server.name), escape_html(server.price_list), named
			),
			"email_content": _(
				"The shop goes on selling them at the last price ERPNext sent. Give them an Item Price above 0"
				" valid today, or untick Sync Prices and Stock on their WooCommerce connection."
			),
		},
	)


class SynchroniseItemPrice:
	"""
	Class for managing synchronisation of ERPNext Items with WooCommerce Products
	"""

	item_codes: list[str] | None
	item_price_list: list
	sale_price_map: dict

	def __init__(
		self,
		servers: list[WooCommerceServer | _dict] | None = None,
		item_codes: list[str] | None = None,
		include_missing: bool = False,
	) -> None:
		self.servers = servers or get_price_sync_servers()
		# All the Items when there are none
		self.item_codes = item_codes
		# Whether the links to products the shop no longer has are pushed too (a person's push)
		self.include_missing = include_missing
		# What the pushes wrote, and the products that failed
		self.result = PushResult()
		self.wc_server = None
		self.item_price_list = []
		self.sale_price_map = {}
		# The Items whose prices go in their Sales UOM, see get_sales_units
		self.sales_units = {}
		# The Items linked to products of the server that have no price to push, templates left out
		self.items_without_price = []

	def run(self) -> None:
		"""
		Run synchronisation
		"""
		for server in self.servers:
			self.wc_server = server
			self.get_erpnext_item_prices()
			self.get_erpnext_sale_prices()
			self.sync_items_with_woocommerce_products()

	def get_erpnext_item_prices(self) -> None:
		"""
		The Items linked to products of the server, each with its price in the server's Price List: the Item
		Price that ERPNext would charge today (valid today, for anyone, the newest), which is its template's
		for a variant without one of its own. In the stock UOM, or in the Item's Sales UOM when the server
		syncs in it, as a Sales Order line in that UOM would be priced: a price of another unit goes times the
		conversion factor, unless the Price List is "Price Not UOM Dependent". A price of 0 or less counts as
		none, and its Item is one without a price.
		"""
		self.item_price_list = []
		self.sales_units = {}
		self.items_without_price = []
		server = self.wc_server
		if not (server and server.enabled and server.enable_price_list_sync and server.price_list):
			return

		connections = self.get_connections()
		item_codes = list(dict.fromkeys(connection.item_code for connection in connections))
		if server.get("sync_in_sales_uom"):
			self.sales_units = get_sales_units(item_codes)

		templates = get_templates(connections)
		pctx = {"price_list": server.price_list, "transaction_date": today()}
		in_stock_uom = [item_code for item_code in item_codes if item_code not in self.sales_units]
		prices = get_item_prices_for_stock_uom(pctx, in_stock_uom)
		rates = {item_code: price.price_list_rate for item_code, price in prices.items()}
		# A variant without a price of its own is charged its template's, as ERPNext prices a line
		# (get_price_list_rate)
		if without := [
			item_code for item_code in in_stock_uom if item_code not in rates and item_code in templates
		]:
			template_prices = get_item_prices_for_stock_uom(
				pctx, list(dict.fromkeys(templates[item_code] for item_code in without))
			)
			for item_code in without:
				if price := template_prices.get(templates[item_code]):
					rates[item_code] = price.price_list_rate

		uom_dependant = frappe.get_cached_value("Price List", server.price_list, "price_not_uom_dependent")
		for item_code, unit in self.sales_units.items():
			ctx = {
				**pctx,
				"uom": unit.uom,
				"stock_uom": unit.stock_uom,
				"conversion_factor": unit.factor,
				"qty": 1,
				# ERPNext's name for a Price List's "Price Not UOM Dependent" (get_price_list_rate)
				"price_list_uom_dependant": uom_dependant,
			}
			rate = get_price_list_rate_for(ctx, item_code)
			if rate is None and (template := templates.get(item_code)):
				rate = get_price_list_rate_for(ctx, template)
			if rate is not None:
				rates[item_code] = rate
		# A price of 0 or less is none: WooCommerce would take the product off sale
		rates = {item_code: rate for item_code, rate in rates.items() if flt(rate) > 0}

		self.item_price_list = [
			_dict(connection, price_list_rate=rates[connection.item_code])
			for connection in connections
			if connection.item_code in rates
		]
		# A variable product takes its prices from its variations, so its template needs none
		self.items_without_price = sorted(
			{
				connection.item_code
				for connection in connections
				if connection.item_code not in rates and not connection.get("has_variants")
			}
		)

	def get_connections(self) -> list:
		"""
		The Items whose prices go to products of the server, with the ids of the products
		"""
		iwc = qb.DocType("Item WooCommerce Server")
		item = qb.DocType("Item")
		conditions = [
			iwc.parenttype == "Item",
			iwc.woocommerce_server == self.wc_server.name,
			iwc.enable_sync == 1,
			iwc.woocommerce_id.isnotnull(),
		]
		if not self.include_missing:
			conditions.append(iwc.woocommerce_missing == 0)
		# Both price queries have to agree on this. A disabled Item that got a regular price but no sale
		# would have its sale cleared as though the sale had been withdrawn.
		if not self.wc_server.sync_prices_for_disabled_items:
			conditions.append(item.disabled == 0)
		if self.item_codes:
			conditions.append(iwc.parent.isin(self.item_codes))

		return (  # pyright: ignore[reportCallIssue]
			qb.from_(iwc)
			.inner_join(item)
			.on(item.name == iwc.parent)
			.select(
				iwc.parent.as_("item_code"),
				iwc.woocommerce_server,
				iwc.woocommerce_id,
				item.has_variants,
				item.variant_of,
			)
			.where(Criterion.all(conditions))
			.run(as_dict=True)
		)

	def get_erpnext_sale_prices(self) -> None:
		"""
		Build a lookup map of woocommerce_id -> the sale (Item Price) of the server's Sales Price List to show,
		see pick_sale. A variant without a sale of its own takes its template's, as it does its regular price.
		"""
		self.sale_price_map = {}
		server = self.wc_server
		if not (
			server
			and server.enabled
			and server.enable_price_list_sync
			and server.enable_sales_price_list_sync
			and server.sales_price_list
		):
			return

		# The Items the regular prices go to, so both price queries agree on which (get_connections). A
		# disabled Item that got a regular price but no sale would have its sale cleared as though the sale
		# had been withdrawn.
		connections = self.get_connections()
		templates = get_templates(connections)
		item_codes = {connection.item_code for connection in connections} | set(templates.values())
		if not item_codes:
			return

		ip = qb.DocType("Item Price")
		item = qb.DocType("Item")
		on_date = getdate(today())

		# In the stock UOM, like the regular price, or in the Sales UOM when the server syncs in it
		in_unit = (IfNull(ip.uom, "") == "") | (ip.uom == item.stock_uom)
		if server.get("sync_in_sales_uom"):
			in_unit |= ip.uom == item.sales_uom

		results = (  # pyright: ignore[reportCallIssue]
			qb.from_(ip)
			.inner_join(item)
			.on(item.name == ip.item_code)
			.select(
				ip.name,
				ip.item_code,
				ip.uom,
				ip.price_list_rate,
				ip.valid_from,
				ip.valid_upto,
			)
			.where(
				Criterion.all(
					[
						ip.price_list == server.sales_price_list,
						ip.item_code.isin(list(item_codes)),
						*item_wide_price_conditions(ip),
						in_unit,
						# A sale that has ended doesn't count
						IfNull(ip.valid_upto, "2500-12-31") >= on_date,
					]
				)
			)
			.run(as_dict=True)
		)

		sales = defaultdict(list)
		for row in results:
			sales[row.item_code].append(row)
		for connection in connections:
			rows = sales.get(connection.item_code) or sales.get(templates.get(connection.item_code))
			if rows:
				self.sale_price_map[connection.woocommerce_id] = pick_sale(rows, on_date)

	def sync_items_with_woocommerce_products(self) -> None:
		"""
		Write the prices to the WooCommerce Products whose prices differ, read and written in batches
		(push_to_products). Only what differs is written, as WooCommerce dates every save as a change.
		"""
		if not self.wc_server:
			return
		values = {row.woocommerce_id: self.get_price_values(row) for row in self.item_price_list}
		self.result.add(push_to_products(self.wc_server.name, values, "WooCommerce Error: Price List Sync"))

	def get_price_values(self, item_price) -> dict:
		"""
		The price fields of the WooCommerce Product of an Item Price: its regular price, and the sale of the
		server's Sales Price List when the server syncs it (none clears the sale in WooCommerce)
		"""
		values = {"regular_price": item_price.price_list_rate}
		if self.wc_server and self.wc_server.enable_sales_price_list_sync and self.wc_server.sales_price_list:
			sale = self.sale_price_map.get(item_price.woocommerce_id)
			values.update(
				sale_price=self.get_sale_rate(item_price.item_code, sale) if sale else 0,
				date_on_sale_from=_format_sale_date(sale.valid_from) if sale else None,
				date_on_sale_to=_format_sale_date(sale.valid_upto, end_of_day=True) if sale else None,
			)
		return values

	def get_sale_rate(self, item_code: str, sale) -> float:
		"""
		The rate of a sale in the unit the product is sold in: a price of the stock UOM goes times the
		factor when the Item sells in its Sales UOM, as ERPNext prices a Sales Order line in that UOM
		"""
		rate = frappe.utils.flt(sale.price_list_rate)
		if (unit := self.sales_units.get(item_code)) and sale.get("uom") != unit.uom:
			rate *= unit.factor
		return rate
