from collections import defaultdict

import frappe
from frappe.query_builder.functions import IfNull, Max, Min

# The Customer's old fields: its identifier and its shop, with the column break between them. Frappe keeps the
# columns of deleted fields, so they can be read here. The fieldnames are written out, so the patch stays as it
# is when the doctypes change.
OLD_FIELDS = ("woocommerce_identifier", "woocommerce_column_break", "woocommerce_server")
ROW_DOCTYPE = "Customer WooCommerce Server"
DECISION_DOCTYPE = "WooCommerce Customer Decision"


def execute():
	"""
	A Customer's shops are rows of its WooCommerce table now, each with how the shop knows it, so one Customer
	can buy in several shops and keep the account of each. Each Customer the sync made gets the row of its shop
	and identifier. A Customer merged into another left its identifier on the Merged decision, which the order
	sync found the kept one by, and it becomes a row of the kept one. The old fields go.
	"""
	move_rows(read_old_customers(), read_old_decisions())
	for fieldname in OLD_FIELDS:
		frappe.delete_doc("Custom Field", f"Customer-{fieldname}", ignore_missing=True, force=True)


def read_old_customers() -> list[dict]:
	"""
	The Customers the sync made, with their identifier, and their shop on a site that had the field: before it,
	the sync looked a Customer up by its identifier alone
	"""
	if not frappe.db.has_column("Customer", "woocommerce_identifier"):
		return []
	customer = frappe.qb.DocType("Customer")
	fields = [customer.name, customer.woocommerce_identifier]
	if frappe.db.has_column("Customer", "woocommerce_server"):
		fields.append(customer.woocommerce_server)
	return (
		frappe.qb.from_(customer)
		.select(*fields)
		.where(IfNull(customer.woocommerce_identifier, "") != "")
		.orderby(customer.creation)
	).run(as_dict=True)


def read_old_decisions() -> list[dict]:
	"""
	The Merged decisions, each with the shop and identifier of the Customer that was merged into `customer`
	"""
	if not frappe.db.has_column(DECISION_DOCTYPE, "woocommerce_identifier"):
		return []
	decision = frappe.qb.DocType(DECISION_DOCTYPE)
	return (
		frappe.qb.from_(decision)
		.select(decision.customer, decision.woocommerce_server, decision.woocommerce_identifier)
		.where(decision.decision == "Merged")
		.where(IfNull(decision.woocommerce_server, "") != "")
		.where(IfNull(decision.woocommerce_identifier, "") != "")
		.orderby(decision.creation)
	).run(as_dict=True)


def move_rows(customers: list[dict], decisions: list[dict]) -> list[tuple[str, str, str]]:
	"""
	Give each of `customers` the row of its shop and identifier, and each Customer of `decisions` the row of the
	Customer merged into it, after the rows it has. A Customer without a shop gets the shop of its oldest Sales
	Order, else the shop of a site that has one; one with neither gets no row, and is looked up like a Customer
	made by hand. A row some Customer has already isn't made again. Returns the rows made, as (Customer, shop,
	identifier).
	"""
	shops = get_shops_of_customers([row["name"] for row in customers if not row.get("woocommerce_server")])
	servers = frappe.get_all("WooCommerce Server", pluck="name")
	only_server = servers[0] if len(servers) == 1 else None

	wanted = []
	for row in customers:
		server = row.get("woocommerce_server") or next(iter(shops.get(row["name"], ())), only_server)
		if server:
			wanted.append((row["name"], server, row["woocommerce_identifier"]))
	for row in decisions:
		if frappe.db.exists("Customer", row["customer"]):
			wanted.append((row["customer"], row["woocommerce_server"], row["woocommerce_identifier"]))

	existing = frappe.qb.DocType(ROW_DOCTYPE)
	taken = {
		(server, identifier)
		for server, identifier in (
			frappe.qb.from_(existing)
			.select(existing.woocommerce_server, existing.woocommerce_identifier)
			.where(existing.parenttype == "Customer")
		).run()
	}
	last_idx = dict(
		(
			frappe.qb.from_(existing)
			.select(existing.parent, Max(existing.idx))
			.where(existing.parenttype == "Customer")
			.groupby(existing.parent)
		).run()
	)

	made = []
	for customer, server, identifier in wanted:
		if (server, identifier) in taken:
			continue
		taken.add((server, identifier))
		last_idx[customer] = (last_idx.get(customer) or 0) + 1
		frappe.get_doc(
			{
				"doctype": ROW_DOCTYPE,
				"parent": customer,
				"parenttype": "Customer",
				"parentfield": "woocommerce_servers",
				"idx": last_idx[customer],
				"woocommerce_server": server,
				"woocommerce_identifier": identifier,
			}
		).db_insert()
		made.append((customer, server, identifier))

	if mixed := sorted(name for name, servers in shops.items() if len(servers) > 1):
		print(
			"These Customers have Sales Orders of more than one WooCommerce shop. They get the row of the shop of "
			f"their first order, and the orders of the other shops are best moved by hand: {', '.join(mixed)}"
		)
	return made


def get_shops_of_customers(names: list[str]) -> dict[str, list[str]]:
	"""
	The shops of the Sales Orders of each of these Customers, the shop of its oldest Sales Order first
	"""
	if not names:
		return {}
	sales_order = frappe.qb.DocType("Sales Order")
	first_order = Min(sales_order.creation)
	rows = (
		frappe.qb.from_(sales_order)
		.where(sales_order.customer.isin(names))
		.where(IfNull(sales_order.woocommerce_server, "") != "")
		.groupby(sales_order.customer, sales_order.woocommerce_server)
		.select(sales_order.customer, sales_order.woocommerce_server, first_order)
		.orderby(first_order)
	).run()

	shops = defaultdict(list)
	for name, server, _first_order in rows:
		shops[name].append(server)
	return shops
