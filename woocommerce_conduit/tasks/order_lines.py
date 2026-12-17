import json
from typing import TYPE_CHECKING

import frappe
from erpnext.controllers.accounts_controller import update_child_qty_rate
from frappe import _
from frappe.utils import cstr, flt

from woocommerce_conduit.tasks.field_map import get_mapped_values, get_target_fieldname, sanitize_text
from woocommerce_conduit.tasks.sync import is_transient_error, unescape_text
from woocommerce_conduit.tasks.sync_items import (
	add_product_prices,
	has_item_price,
	load_wc_product,
	run_item_sync,
)
from woocommerce_conduit.tasks.taxes import get_vat_rates, prices_include_tax, split_vat_by_share, to_net
from woocommerce_conduit.woocommerce.woocommerce_api import (
	generate_woocommerce_record_name_from_domain_and_id,
)

if TYPE_CHECKING:
	from woocommerce_conduit.tasks.sync_sales_orders import SyncedOrder
	from woocommerce_conduit.woocommerce.doctype.woocommerce_order.woocommerce_order import WooCommerceOrder
	from woocommerce_conduit.woocommerce.doctype.woocommerce_server.woocommerce_server import (
		WooCommerceServer,
	)

# The Item that stands in for a line whose product was deleted in WooCommerce or can't be found here
PLACEHOLDER_ITEM = "DELETED_WOOCOMMERCE_PRODUCT"


def get_json_lines(wc_order, fieldname: str) -> list[dict]:
	return json.loads(wc_order.get(fieldname) or "[]")


def get_line_items(wc_order) -> list[dict]:
	return get_json_lines(wc_order, "line_items")


def get_product_id(line: dict) -> str:
	"""
	The id of the variation, or of the product when it has none. "0" when it was deleted in WooCommerce.
	"""
	return cstr(line.get("variation_id") or line.get("product_id") or 0)


def get_line_rate(line: dict, tax_inclusive: bool) -> float:
	"""
	The rate of a line after coupons: WooCommerce's `total` is what is left of the `subtotal` after the
	discounts. When the template's VAT is included in the rate, it is what the customer paid, so with any
	tax WooCommerce charged itself.
	"""
	qty = flt(line.get("quantity"))
	if not qty:
		return 0.0
	total = flt(line.get("total"))
	if tax_inclusive:
		total += flt(line.get("total_tax"))
	return total / qty


def rates_match(rate, other_rate) -> bool:
	# ERPNext keeps a rate to the cent, WooCommerce's total / qty can have more decimals
	return abs(flt(rate) - flt(other_rate)) < 0.005


def totals_differ(grand_total, wc_total) -> bool:
	"""
	Whether a Sales Order doesn't add up to its WooCommerce Order, to the cent. A rate rounded to the cent that
	leaves the Sales Order a grosz off the shop's total is a difference too: a payment processor's check books
	only the exact amount, so the person should know why it doesn't match.
	"""
	return flt(grand_total, 2) != flt(wc_total, 2)


def get_line_item_code(woocommerce_server: str, line: dict) -> str | None:
	"""
	The enabled Item linked to the line's product. None for a line with no product (deleted in WooCommerce, or
	made without one) or whose product has no enabled Item, which gets the placeholder Item.
	"""
	product_id = get_product_id(line)
	return find_item_code(woocommerce_server, product_id) if product_id != "0" else None


def get_line_name(line: dict) -> str | None:
	"""
	The name of the line's product as plain text. WordPress keeps the name HTML-escaped when the user who
	saved the product can't post HTML.
	"""
	return unescape_text(line.get("name"))


def build_item_row(line: dict, item_code: str, item_name: str | None, rate: float, warehouse, delivery_date):
	row = {
		"item_code": item_code,
		"item_name": item_name or get_line_name(line),
		# An HTML field, where the name as WooCommerce sends it reads right
		"description": item_name or line.get("name"),
		"qty": flt(line.get("quantity")),
		"rate": rate,
		"warehouse": warehouse,
		"woocommerce_id": get_product_id(line),
		"woocommerce_line_item_id": cstr(line.get("id")),
	}
	if delivery_date:
		row["delivery_date"] = delivery_date
	# ERPNext takes a rate of 0 for one that isn't set and puts the price list rate in its place. A line sold
	# for nothing (a 100% coupon, a free gift) keeps it as a full discount. Update Items works it out itself.
	if not flt(rate, 2):
		row["discount_percentage"] = 100
	return row


def actual_charge(amount, account: str | None, description: str) -> dict:
	return {
		"charge_type": "Actual",
		"account_head": account,
		"tax_amount": flt(amount),
		"description": description,
		# ERPNext takes the VAT rate of a line from the last row on each account. Without this the VAT on
		# shipping, on the template's VAT account, would set the rate of the lines to nothing.
		"set_by_item_tax_template": 1,
	}


def woocommerce_charged_tax(wc_order) -> bool:
	"""
	Whether WooCommerce worked out taxes for the order. An EU shop shows gross prices and leaves the VAT to
	ERPNext: its taxes are off and the order has no tax lines, or they are at 0% and its tax lines charge
	nothing.
	"""
	return any(
		flt(tax.get("rate_percent")) or flt(tax.get("tax_total")) or flt(tax.get("shipping_tax_total"))
		for tax in get_json_lines(wc_order, "tax_lines")
	)


def get_vat_shares(wc_server, rows, tax_inclusive: bool) -> list[tuple[float, list[tuple[str, float]]]]:
	"""
	The VAT rates the order's goods are taxed at, each with the net value of its goods, from each line's
	Item Tax Template. Shipping and fees charged to the buyer are part of what the goods cost, so they are
	taxed at the goods' rates, split by that value. Without goods worth anything, at the rates of the default
	Item Tax Template.
	"""
	rates_of_template: dict[str | None, list[tuple[str, float]]] = {}
	shares: dict[tuple[tuple[str, float], ...], float] = {}
	for row in rows:
		template = row.get("item_tax_template")
		if template not in rates_of_template:
			rates_of_template[template] = get_vat_rates(wc_server, template)
		vat_rates = rates_of_template[template]
		value = flt(row.get("rate")) * flt(row.get("qty"))
		if tax_inclusive:
			value = to_net(value, sum(rate for _account, rate in vat_rates))
		if value > 0:
			shares[tuple(vat_rates)] = shares.get(tuple(vat_rates), 0.0) + value
	if not shares:
		return [(1.0, get_vat_rates(wc_server, wc_server.default_item_tax_template))]
	return [(value, list(vat_rates)) for vat_rates, value in shares.items()]


def build_charges(
	wc_order,
	wc_server,
	with_shipping: bool,
	vat_shares: list[tuple[float, list[tuple[str, float]]]],
	tax_inclusive: bool,
) -> list[dict]:
	"""
	The rows of the Sales Taxes and Charges that WooCommerce charged on top of the lines: shipping and
	fees, and the VAT on them. The template taxes the lines, but not these. `vat_shares` are the VAT rates
	of the order's goods, each with its weight (`get_vat_shares`), each rate the account and rate of a VAT
	row of the template. Without `with_shipping` a Shipping Rule works the shipping out, and only its VAT is
	booked here, as ERPNext's rule charges none.

	When the template's VAT is included in the rate, so it is in shipping and fees, and it is taken out of
	them at the goods' rates, split by their weights: ERPNext can't include tax in an Actual charge. A
	charge that WooCommerce put no tax on, on an order it charged tax on, was left untaxed by the shop, and
	is booked whole. Otherwise they are net, and the VAT on them is what WooCommerce charged, on the
	template's first VAT row.
	"""
	freight_account = wc_server.freight_and_forwarding_account
	fee_account = wc_server.get("fee_account") or freight_account
	first_vat_account = next((vat_rates[0][0] for _weight, vat_rates in vat_shares if vat_rates), None)
	# An order WooCommerce charged no tax on has prices that include the VAT
	woocommerce_taxed = woocommerce_charged_tax(wc_order)

	amounts = [
		(wc_order.shipping_total, wc_order.shipping_tax, freight_account, _("Shipping"), with_shipping)
	]
	for fee in get_json_lines(wc_order, "fee_lines"):
		amounts.append(
			(fee.get("total"), fee.get("total_tax"), fee_account, fee.get("name") or _("Fee"), True)
		)

	charges = []
	vat = {}
	for amount, tax, account, description, charged in amounts:
		if tax_inclusive and (flt(tax) or not woocommerce_taxed):
			amount, tax_rows = split_vat_by_share(flt(amount) + flt(tax), vat_shares)
		elif tax_inclusive:
			tax_rows = []
		else:
			tax_rows = [(first_vat_account or freight_account, flt(tax))]
		if charged and flt(amount):
			charges.append(actual_charge(amount, account, description))
		for tax_account, tax_amount in tax_rows:
			vat[tax_account] = flt(vat.get(tax_account)) + flt(tax_amount)

	for tax_account, tax_amount in vat.items():
		if flt(tax_amount, 2):
			charges.append(actual_charge(flt(tax_amount, 2), tax_account, _("VAT on shipping and fees")))
	return charges


def find_item_code(woocommerce_server: str, product_id: str) -> str | None:
	"""
	The enabled Item linked to a WooCommerce product. An Item can be linked to several shops.
	"""
	iws = frappe.qb.DocType("Item WooCommerce Server")
	itm = frappe.qb.DocType("Item")
	rows = (  # pyright: ignore[reportCallIssue]
		frappe.qb.from_(iws)
		.join(itm)
		.on(iws.parent == itm.name)
		.where(
			(iws.woocommerce_id == product_id)
			& (iws.woocommerce_server == woocommerce_server)
			& (itm.disabled == 0)
		)
		.select(iws.parent)
		.limit(1)
	).run(as_dict=True)
	return rows[0].parent if rows else None


def get_sales_order_price_list(wc_server, currency: str | None, customer_address: str | None) -> str | None:
	"""
	The Price List of a new Sales Order: the server's, which the shop's regular prices are in, so a line's
	discount is the shop's sale or coupon against its regular price. None leaves the default that new_doc
	gave it (Selling Settings'): when the server has none, when ERPNext would refuse the server's on the Sales
	Order (disabled, not for selling, or not for the country of its billing Address), or when it is in
	another currency than the order, whose prices it would convert at ERPNext's rate rather than the shop's.
	"""
	name = wc_server.get("price_list")
	if not name:
		return None
	price_list = frappe.get_cached_doc("Price List", name)
	if not (price_list.enabled and price_list.selling) or price_list.currency != currency:
		return None
	# As ERPNext checks it (validate_price_list_country): the country of the billing Address, when the Sales
	# Order has one with a country
	if countries := {row.country for row in price_list.get("countries") or []}:
		country = frappe.db.get_value("Address", customer_address, "country") if customer_address else None
		if country and country not in countries:
			return None
	return name


def get_price_issues(rows, wc_server, price_list: str | None) -> list[str]:
	"""
	What to tell of the Items of these lines that have no price in the Sales Order's Price List, when that is
	the shop's: the sync took none from the shop (the product is gone, or has no regular price), and ERPNext
	adds none, as the sync holds its Item Price writes off. A person gives the Item its price.
	"""
	if not price_list or price_list != wc_server.get("price_list"):
		return []
	item_codes = dict.fromkeys(row["item_code"] for row in rows if row["item_code"] != PLACEHOLDER_ITEM)
	return [
		_("Item {0} has no price in Price List {1}").format(item_code, price_list)
		for item_code in item_codes
		if not has_item_price(item_code, price_list, or_template=True)
	]


def get_placeholder_item(wc_server) -> str:
	"""
	The Item for lines whose product is gone, made the first time it is needed
	"""
	if not frappe.db.exists("Item", PLACEHOLDER_ITEM):
		item = frappe.new_doc("Item")
		item.item_code = PLACEHOLDER_ITEM
		item.item_name = "Deleted WooCommerce Product"
		item.description = "Deleted WooCommerce Product"
		item.item_group = wc_server.item_group or "All Item Groups"
		item.stock_uom = wc_server.uom or "Nos"
		item.is_stock_item = 0
		item.is_fixed_asset = 0
		item.opening_stock = 0
		item.flags.created_by_sync = True
		item.insert()
	return PLACEHOLDER_ITEM


class SalesOrderLinesMixin:
	"""
	The lines and charges of the Sales Order of a WooCommerce Order
	"""

	sales_order: SyncedOrder
	woocommerce_order: WooCommerceOrder

	def get_wc_server(self) -> WooCommerceServer:
		return frappe.get_cached_doc("WooCommerce Server", self.woocommerce_order.woocommerce_server)  # type: ignore

	def create_missing_items(self):
		"""
		Pull the products of the lines that aren't linked to an Item yet. A product the shop no longer has
		gets the placeholder Item instead, in build_item_rows.
		"""
		server = self.woocommerce_order.woocommerce_server
		for line in get_line_items(self.woocommerce_order):
			product_id = get_product_id(line)
			# Deleted products have "0"
			if product_id == "0" or find_item_code(server, product_id):
				continue
			try:
				run_item_sync(
					woocommerce_product_name=generate_woocommerce_record_name_from_domain_and_id(
						server, product_id
					)
				)
			except frappe.DoesNotExistError:
				continue

	def get_lines_without_item(self) -> list[dict]:
		"""
		The lines that would get the placeholder Item, once create_missing_items has pulled the products the
		shop still has
		"""
		server = self.woocommerce_order.woocommerce_server
		return [
			line for line in get_line_items(self.woocommerce_order) if not get_line_item_code(server, line)
		]

	def add_missing_prices(self) -> None:
		"""
		Give the Items of the lines their price before the Sales Order is made. ERPNext would otherwise take
		the rate of a line whose Item has no price in the Sales Order's Price List as that price, and the rate
		is what the customer paid. An Item without one in the server's Price List takes its product's prices
		from the shop, as a new Item does (`add_product_prices`). A price an Item has is never changed, as
		ERPNext's prices go to the shop. One the shop has none for, or a product it no longer has, leaves the
		Item without one, which `get_price_issues` tells of. A read that fails is logged, and the order goes on.
		"""
		wc_server = self.get_wc_server()
		if not wc_server.price_list:
			return
		for line in get_line_items(self.woocommerce_order):
			product_id = get_product_id(line)
			# Deleted products have "0", and the placeholder Item stands in for a line without an Item
			item_code = find_item_code(wc_server.name, product_id) if product_id != "0" else None
			# A variant priced on its template takes the template's price, so the shop's isn't pinned on it
			if not item_code or has_item_price(item_code, wc_server.price_list, or_template=True):
				continue
			product_name = generate_woocommerce_record_name_from_domain_and_id(wc_server.name, product_id)
			savepoint = "woocommerce_item_price"
			frappe.db.savepoint(savepoint)
			try:
				# Without its meta, which the prices don't need
				add_product_prices(item_code, load_wc_product(product_name, meta_keys=()), wc_server)
			except frappe.DoesNotExistError:
				# The shop no longer has the product
				frappe.db.rollback(save_point=savepoint)
			except Exception as error:
				# An import's job out of time stops, and a deadlock fails the job
				if is_transient_error(error):
					raise
				frappe.db.rollback(save_point=savepoint)
				frappe.log_error(
					"WooCommerce Error",
					f"{frappe.get_traceback()}\n\nThe prices of Item {item_code} from {product_name}",
				)

	def build_item_rows(self, wc_server, delivery_date) -> tuple[list[dict], list[str]]:
		"""
		A row for every line of the order, and what to flag about them. A line is never left out, as the
		Sales Order would not add up: one whose product is gone gets the placeholder Item.
		"""
		tax_inclusive = prices_include_tax(wc_server)
		field_map = wc_server.get("order_item_field_map") or []
		rows, issues = [], []
		for line in get_line_items(self.woocommerce_order):
			item_code = get_line_item_code(wc_server.name, line)
			item_name = frappe.get_cached_value("Item", item_code, "item_name") if item_code else None
			if not item_code:
				item_code = get_placeholder_item(wc_server)
				issues.append(
					_("Line {0} has no Item, it is on the Sales Order as {1}").format(
						get_line_name(line), item_code
					)
				)
			row = build_item_row(
				line,
				item_code,
				item_name,
				get_line_rate(line, tax_inclusive),
				wc_server.warehouse,
				delivery_date,
			)
			# What the Order Line Fields map takes from the line, which may only write fields the sync doesn't
			row.update(
				get_mapped_values(
					field_map,
					line,
					frappe.get_meta("Sales Order Item"),
					f"{self.woocommerce_order.name}, line {line.get('id')}",
				)
			)
			rows.append(row)
		return rows, issues

	def set_items_in_sales_order(self, new_sales_order: SyncedOrder):
		"""
		The price list, lines, taxes and charges of a new Sales Order
		"""
		wc_server = self.get_wc_server()
		if not wc_server.warehouse:
			frappe.throw(_("Please set Warehouse in WooCommerce Server"))
		if not get_line_items(self.woocommerce_order):
			frappe.throw(_("WooCommerce Order {0} has no lines").format(self.woocommerce_order.name))

		# The prices are WooCommerce's, ERPNext's pricing rules must not change them
		new_sales_order.ignore_pricing_rule = 1
		# Against the shop's regular prices. Set before ERPNext first looks the lines up (set_line_tax_templates),
		# which gives each its Price List Rate for good.
		if price_list := get_sales_order_price_list(
			wc_server, new_sales_order.currency, new_sales_order.customer_address
		):
			new_sales_order.selling_price_list = price_list
		rows, issues = self.build_item_rows(wc_server, new_sales_order.delivery_date)
		for row in rows:
			new_sales_order.append("items", row)
		self.price_issues = get_price_issues(rows, wc_server, new_sales_order.selling_price_list)

		# Adds the rows of the template, which it only does while there are no taxes
		new_sales_order.taxes_and_charges = wc_server.sales_taxes_and_charges_template
		new_sales_order.set_missing_lead_customer_details()
		self.set_line_tax_templates(new_sales_order)

		# Shipping and fees charged to the buyer are part of what the goods cost, so they are taxed at the
		# goods' rates, split by their value, unless the shop left them untaxed. A Shipping Rule charges the
		# shipping itself, without VAT, so only its VAT is booked here.
		tax_inclusive = prices_include_tax(wc_server)
		for charge in build_charges(
			self.woocommerce_order,
			wc_server,
			with_shipping=not new_sales_order.shipping_rule,
			vat_shares=get_vat_shares(wc_server, new_sales_order.items, tax_inclusive),
			tax_inclusive=tax_inclusive,
		):
			new_sales_order.append("taxes", charge)

		self.line_issues = issues

	def set_line_tax_templates(self, sales_order: SyncedOrder) -> None:
		"""
		Give each line the Item Tax Template ERPNext gives it, from its Item or Item Group and the Sales Order's
		tax category, so shipping and fees can be taxed at the rates of the goods. It is the pass ERPNext's
		validate runs (`set_price_list_and_item_details`), which only fills a template a line doesn't have. The
		exchange rates come first, as there: ERPNext refuses to look a line up in another currency than the
		company's while the order has no rate.
		"""
		sales_order.set_price_list_and_item_details(for_validate=True)

	def check_totals(self, sales_order: SyncedOrder) -> str | None:
		"""
		What to flag when the Sales Order doesn't add up to the WooCommerce Order
		"""
		if totals_differ(sales_order.grand_total, self.woocommerce_order.total):
			return _("The Sales Order totals {0} while WooCommerce has {1}").format(
				flt(sales_order.grand_total), flt(self.woocommerce_order.total)
			)
		return None

	def update_sales_order_items(self) -> None:
		"""
		Bring the lines of the Sales Order in line with WooCommerce. As long as nothing was delivered or
		invoiced the Sales Order is changed, like Update Items does. After that the lines are left to a
		person, as the Delivery Note or Sales Invoice would have to change too. A draft invoice a person has
		started counts, though ERPNext's per_billed doesn't, as it would keep the old lines.
		"""
		sales_order = self.sales_order
		wc_server = self.get_wc_server()
		self.create_missing_items()
		wanted, issues = self.build_item_rows(wc_server, sales_order.delivery_date)
		if self.lines_match(wanted):
			return

		keyed = all(row.get("woocommerce_line_item_id") for row in sales_order.items)
		if (
			sales_order.docstatus != 1
			or not keyed
			or flt(sales_order.per_delivered) > 0
			or flt(sales_order.per_billed) > 0
			or self.get_invoices()
		):
			self.flag_sync_issue(
				_(
					"The lines changed in WooCommerce after the order was delivered or invoiced. Update them by hand."
				),
				finance=True,
			)
			return

		# Only now, so an order whose lines didn't change doesn't read the shop again
		self.add_missing_prices()
		existing = {cstr(row.woocommerce_line_item_id): row for row in sales_order.items}
		trans_items = []
		for row in wanted:
			current = existing.get(row["woocommerce_line_item_id"])
			item = {
				"item_code": row["item_code"],
				"qty": row["qty"],
				"rate": row["rate"],
				"delivery_date": row.get("delivery_date") or sales_order.delivery_date,
				"warehouse": row["warehouse"],
				# Update Items takes a missing description for a change, and empties the row's
				"description": row["description"],
			}
			# A line that now has another product is a new row, the old one is removed
			if current and current.item_code == row["item_code"]:
				item.update(
					docname=current.name,
					uom=current.uom,
					conversion_factor=current.conversion_factor,
					description=current.description,
				)
			trans_items.append(item)

		update_child_qty_rate("Sales Order", json.dumps(trans_items, default=str), sales_order.name)
		sales_order.reload()
		self.link_new_rows(wanted)

		# A line without an Item, or totals that differ, may make the invoice wrong. An Item without a price
		# doesn't, as the line has the rate the shop charged.
		price_issues = get_price_issues(wanted, wc_server, sales_order.selling_price_list)
		if issues:
			self.flag_sync_issue("; ".join(issues + price_issues), finance=True)
		elif issue := self.check_totals(sales_order):
			self.flag_sync_issue("; ".join([*price_issues, issue]), finance=True)
		elif price_issues:
			self.flag_sync_issue("; ".join(price_issues), finance=False)

	def lines_match(self, wanted: list[dict]) -> bool:
		rows = {cstr(row.get("woocommerce_line_item_id")): row for row in self.sales_order.items}
		if set(rows) != {row["woocommerce_line_item_id"] for row in wanted}:
			return False
		return all(
			rows[row["woocommerce_line_item_id"]].item_code == row["item_code"]
			and flt(rows[row["woocommerce_line_item_id"]].qty) == flt(row["qty"])
			and rates_match(rows[row["woocommerce_line_item_id"]].rate, row["rate"])
			for row in wanted
		)

	def link_new_rows(self, wanted: list[dict]) -> None:
		"""
		Update Items doesn't take custom fields, so the rows it added are linked to their line here, and get what
		the Order Line Fields map takes from it. They are written without a save, so sanitised as a save would.
		"""
		mapped_fields = {
			get_target_fieldname(row) for row in self.get_wc_server().get("order_item_field_map") or []
		}
		linked = {cstr(row.woocommerce_line_item_id) for row in self.sales_order.items}
		unlinked = [row for row in self.sales_order.items if not row.woocommerce_line_item_id]
		for line in wanted:
			if line["woocommerce_line_item_id"] in linked:
				continue
			row = next((row for row in unlinked if row.item_code == line["item_code"]), None)
			if not row:
				continue
			unlinked.remove(row)
			values = {
				"woocommerce_id": line["woocommerce_id"],
				"woocommerce_line_item_id": line["woocommerce_line_item_id"],
				**{field: sanitize_text(line[field]) for field in mapped_fields if field in line},
			}
			frappe.db.set_value("Sales Order Item", row.name, values, update_modified=False)
			row.update(values)
