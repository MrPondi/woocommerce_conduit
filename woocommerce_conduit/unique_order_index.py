"""
One Sales Order per WooCommerce order, kept by the database: no two Sales Orders that aren't cancelled have the
same WooCommerce Server and order id. The sync commits inside the order's lock (`run_locked`), so a second job
sees the Sales Order the first made, and this refuses one that would get past it all the same.

A cancelled Sales Order doesn't count, so an amendment, which ERPNext makes after it cancels the Sales Order it
amends, replaces it, as `amend_sales_order` and the form's Amend do. MariaDB has no partial index, so a
generated column (`woocommerce_order_key`) holds `{server}~{id}` for a Sales Order of an order that isn't
cancelled, and NULL for a cancelled one or one of no order, and a unique index is on it: NULLs never clash. The
column isn't a field of the doctype, so Frappe never writes it, and the database keeps it whatever writes the
Sales Order.

A person who amends a cancelled Sales Order, or makes one with the order's fields, while the order has another
gets a message naming it (`validate_one_sales_order_per_order`, a Sales Order validate hook), rather than the
database's refusal, which Frappe words as a field that must be unique.

It is made on install and by the `unique_sales_order_per_order` patch, which stops the migrate with the
duplicates it finds rather than leave them, and checked after every migrate.
"""

import frappe
from frappe import _
from frappe.utils import cstr, get_link_to_form

TABLE = "tabSales Order"
COLUMN = "woocommerce_order_key"
INDEX = "unique_woocommerce_order"
# The key of a Sales Order that isn't cancelled, of a WooCommerce order. A comparison with NULL is NULL, so a
# Sales Order without a server or an id has none.
KEY_EXPRESSION = (
	"if(`docstatus` < 2 and `woocommerce_server` <> '' and `woocommerce_id` <> '',"
	" concat(`woocommerce_server`, '~', `woocommerce_id`), null)"
)
# How many duplicates the message names
MAX_DUPLICATES_NAMED = 20


def validate_one_sales_order_per_order(doc, method=None) -> None:
	"""
	Sales Order validate: refuse a second Sales Order of a WooCommerce order that isn't cancelled, naming the one
	it has

	Raises:
		frappe.UniqueValidationError: the order has another Sales Order
	"""
	if doc.docstatus == 2 or not (doc.get("woocommerce_server") and doc.get("woocommerce_id")):
		return
	existing = frappe.db.get_value(
		"Sales Order",
		{
			"woocommerce_server": doc.woocommerce_server,
			"woocommerce_id": cstr(doc.woocommerce_id),
			"docstatus": ["<", 2],
			"name": ["!=", cstr(doc.name)],
		},
	)
	if existing:
		frappe.throw(
			_(
				"WooCommerce order {0} of {1} has Sales Order {2} already, and an order has one Sales Order that"
				" isn't cancelled. Cancel {2} first to amend another, or work on {2}."
			).format(doc.woocommerce_id, doc.woocommerce_server, get_link_to_form("Sales Order", existing)),
			frappe.UniqueValidationError,
			title=_("The Order Has a Sales Order"),
		)


def ensure_unique_order_index() -> None:
	"""
	Make the column and its unique index, unless they are there. Raises, naming them, when Sales Orders that
	aren't cancelled share an order, for a person to cancel or delete the extra ones first.
	"""
	if has_index():
		return
	if duplicates := find_duplicates():
		frappe.throw(get_duplicates_message(duplicates), title=_("Duplicate Sales Orders"))
	if not frappe.db.has_column("Sales Order", COLUMN):
		# PERSISTENT: stored, so the index is a plain one
		frappe.db.sql_ddl(
			f"alter table `{TABLE}` add column `{COLUMN}` varchar(281) as ({KEY_EXPRESSION}) persistent"
		)
	frappe.db.sql_ddl(f"alter table `{TABLE}` add unique index `{INDEX}` (`{COLUMN}`)")


def has_index() -> bool:
	return bool(frappe.db.sql("show index from `tabSales Order` where Key_name = %s", INDEX))


def find_duplicates() -> list[dict]:
	"""
	The WooCommerce orders that more than one Sales Order that isn't cancelled is of, with those Sales Orders
	"""
	return frappe.db.sql(
		"""
		select woocommerce_server, woocommerce_id, group_concat(name order by creation separator ', ') as sales_orders
		from `tabSales Order`
		where docstatus < 2 and ifnull(woocommerce_server, '') <> '' and ifnull(woocommerce_id, '') <> ''
		group by woocommerce_server, woocommerce_id
		having count(*) > 1
		order by woocommerce_server, woocommerce_id
		""",
		as_dict=True,
	)


def get_duplicates_message(duplicates: list[dict]) -> str:
	named = "; ".join(
		_("order {0} of {1}: {2}").format(row.woocommerce_id, row.woocommerce_server, row.sales_orders)
		for row in duplicates[:MAX_DUPLICATES_NAMED]
	)
	if len(duplicates) > MAX_DUPLICATES_NAMED:
		named += "; " + _("and {0} more").format(len(duplicates) - MAX_DUPLICATES_NAMED)
	return _(
		"A WooCommerce order may have one Sales Order that isn't cancelled, but these have more: {0}. Cancel or"
		" delete the extra ones, keeping the one the order's invoices, payments and deliveries were made from,"
		" then migrate again."
	).format(named)
