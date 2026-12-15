import frappe
from frappe.custom.doctype.custom_field.custom_field import create_custom_fields
from frappe.utils import cstr

from woocommerce_conduit.custom_fields import get_custom_fields
from woocommerce_conduit.tasks.field_map import (
	get_first_field_names,
	get_mapped_values,
	get_meta_keys,
	get_target_fieldname,
)
from woocommerce_conduit.tasks.order_customer import get_order_data

# What a Sales Order of an order without a tax ID on a company's Customer is flagged with
NO_TAX_ID_ISSUE = (
	"Placed without a tax ID, but its Customer {0} has one: check who bought it before invoicing"
)


def execute():
	"""
	Give the Sales Orders not yet invoiced of the Customers with a tax ID the tax ID their order was placed with
	(woocommerce_tax_id), as the server's Customer Field Map reads it, 100 orders a request, and flag those whose
	order had none. Before the sync kept them apart, an account's or email's order without a tax ID could go to
	a company's Customer, and be invoiced to the company. The Customers aren't changed: whose an order was is
	for a person to say. A shop that can't be read, or has no tax ID in its map, is logged or left as it is.
	"""
	# The custom fields are brought up to date after the patches
	create_custom_fields(get_custom_fields())

	sales_order = frappe.qb.DocType("Sales Order")
	customer = frappe.qb.DocType("Customer")
	sales_orders = (
		frappe.qb.from_(sales_order)
		.join(customer)
		.on(customer.name == sales_order.customer)
		.select(
			sales_order.name,
			sales_order.customer,
			sales_order.woocommerce_server,
			sales_order.woocommerce_id,
			sales_order.woocommerce_sync_issue,
		)
		.where(sales_order.docstatus < 2)
		.where(sales_order.per_billed < 100)
		.where(sales_order.woocommerce_server.isnotnull() & (sales_order.woocommerce_server != ""))
		.where(sales_order.woocommerce_id.isnotnull() & (sales_order.woocommerce_id != ""))
		.where(sales_order.woocommerce_tax_id.isnull() | (sales_order.woocommerce_tax_id == ""))
		.where(customer.tax_id.isnotnull() & (customer.tax_id != ""))
	).run(as_dict=True)

	by_server: dict[str, list] = {}
	for row in sales_orders:
		by_server.setdefault(row.woocommerce_server, []).append(row)
	for server, rows in by_server.items():
		fill_server(server, rows)


def fill_server(server: str, sales_orders: list) -> None:
	from woocommerce_conduit.woocommerce.doctype.woocommerce_order.woocommerce_order import (
		WooCommerceOrder,
	)

	if not frappe.db.get_value("WooCommerce Server", server, "enabled"):
		return
	map_rows = [
		row
		for row in frappe.get_doc("WooCommerce Server", server).get("customer_field_map") or []
		if get_target_fieldname(row) == "tax_id"
	]
	# Without one the sync never read a tax ID of the shop's orders, so which had one isn't known
	if not map_rows:
		return

	fields = set()
	for row in map_rows:
		first = get_first_field_names(cstr(row.woocommerce_field_name))
		if first is None:
			fields = {df.fieldname for df in frappe.get_meta("WooCommerce Order").fields}
			break
		fields.update(first)
	try:
		orders = WooCommerceOrder.load_records(
			server,
			{row.woocommerce_id for row in sales_orders},
			fields=sorted(fields),
			meta_keys=get_meta_keys(map_rows),
		)
	except Exception:
		frappe.log_error(
			"WooCommerce Error",
			f"{frappe.get_traceback()}\n\nThe tax IDs of the orders of the Sales Orders of {server}",
		)
		return

	customer_meta = frappe.get_meta("Customer")
	for sales_order in sales_orders:
		order = orders.get(cstr(sales_order.woocommerce_id))
		# Trashed or deleted: nothing says whether it had one
		if not order:
			continue
		tax_id = get_mapped_values(map_rows, get_order_data(order), customer_meta, order.name).get("tax_id")
		if tax_id:
			frappe.db.set_value(
				"Sales Order", sales_order.name, "woocommerce_tax_id", tax_id, update_modified=False
			)
			continue
		message = NO_TAX_ID_ISSUE.format(sales_order.customer)
		flagged = cstr(sales_order.woocommerce_sync_issue)
		if message in flagged:
			continue
		# A new issue clears the mark of a person who dealt with the flag, as flag_sync_issue does
		frappe.db.set_value(
			"Sales Order",
			sales_order.name,
			{
				"woocommerce_sync_issue": f"{flagged}; {message}" if flagged else message,
				"woocommerce_sync_issue_checked_by": None,
				"woocommerce_sync_issue_checked_on": None,
			},
			update_modified=False,
		)
