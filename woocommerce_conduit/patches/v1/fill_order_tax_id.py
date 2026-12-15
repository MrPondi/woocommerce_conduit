import frappe
from frappe.custom.doctype.custom_field.custom_field import create_custom_fields
from frappe.utils import cstr

from woocommerce_conduit.custom_fields import get_custom_fields
from woocommerce_conduit.tasks.customer_tax_id import (
	MOVE_SAVEPOINT,
	get_unmovable_reason,
	move_sales_order,
)
from woocommerce_conduit.tasks.field_map import (
	get_first_field_names,
	get_mapped_values,
	get_meta_keys,
	get_target_fieldname,
)
from woocommerce_conduit.tasks.order_customer import clean_tax_id, get_order_data, normalise_tax_id

# What a Sales Order on a Customer with a tax ID is flagged with when its order's tax ID can't be read, for good:
# whether the order was placed with it is for a person to say
UNREAD_TAX_ID_ISSUE = (
	"The tax ID its order was placed with couldn't be read, as {0}, but its Customer {1} has one: check who"
	" bought it before invoicing"
)
# What one is flagged with when its order was placed with another tax ID, or none, and it can't be moved
UNMOVED_ISSUE = (
	"Placed with tax ID {0}, but its Customer {1} has {2}, and it wasn't moved to the order's Customer, as {3}:"
	" check who bought it before invoicing"
)


def execute():
	"""
	Put every Sales Order of a shop order, not cancelled, on a Customer with the tax ID its order was placed with
	(woocommerce_tax_id), or on one without a tax ID when it had none. Before the sync kept them apart, an
	account's or email's order without a tax ID could go to a company's Customer, and a company's order give its
	tax ID to a Customer that had orders without it, which would be invoiced to the company.

	The Sales Orders on a Customer with a tax ID whose order's tax ID isn't known get it as the server's Customer
	Field Map reads it, 100 orders a request. One whose order was placed with that tax ID keeps its Customer. One
	whose order had none, or another, or something that isn't a tax ID (clean_tax_id), is moved to the
	Customer the order would get now (move_sales_order: cancelled and amended), when nothing was made of it or
	pays it, and flagged otherwise.

	A shop that can't be read raises, so the migrate fails and is run again. What can't be read for good, an
	order the shop has deleted, a disabled shop, or one whose map reads no tax ID, is flagged on the Sales Order.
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
			sales_order.woocommerce_tax_id,
			customer.tax_id.as_("customer_tax_id"),
		)
		.where(sales_order.docstatus < 2)
		.where(sales_order.woocommerce_server.isnotnull() & (sales_order.woocommerce_server != ""))
		.where(sales_order.woocommerce_id.isnotnull() & (sales_order.woocommerce_id != ""))
		.where(customer.tax_id.isnotnull() & (customer.tax_id != ""))
		.orderby(sales_order.creation)
	).run(as_dict=True)

	by_server: dict[str, list] = {}
	for row in sales_orders:
		by_server.setdefault(row.woocommerce_server, []).append(row)
	for server, rows in by_server.items():
		fill_server(server, rows)


def fill_server(server: str, sales_orders: list) -> None:
	"""
	The Sales Orders of a shop on a Customer with a tax ID: each gets its order's tax ID, and is moved to the
	order's Customer when that isn't its own
	"""
	unknown = [row for row in sales_orders if not cstr(row.woocommerce_tax_id).strip()]
	reason = get_unreadable_reason(server) if unknown else None
	if reason:
		for row in unknown:
			flag(row.name, UNREAD_TAX_ID_ISSUE.format(reason, row.customer))
	elif unknown:
		read_tax_ids(server, unknown)

	for row in sales_orders:
		# Flagged above, or the order is gone
		if row.get("order_tax_id") is None and not cstr(row.woocommerce_tax_id).strip():
			continue
		tax_id = row.order_tax_id if row.get("order_tax_id") is not None else row.woocommerce_tax_id
		tax_id = clean_tax_id(tax_id)
		if tax_id and normalise_tax_id(tax_id) == normalise_tax_id(row.customer_tax_id):
			if not cstr(row.woocommerce_tax_id).strip():
				frappe.db.set_value(
					"Sales Order", row.name, "woocommerce_tax_id", tax_id, update_modified=False
				)
			continue
		move_or_flag(server, row, tax_id)


def get_unreadable_reason(server: str) -> str | None:
	"""
	Why the tax IDs of a shop's orders can't be read for good, if they can't
	"""
	if not frappe.db.get_value("WooCommerce Server", server, "enabled"):
		return "its WooCommerce Server is disabled"
	if not get_tax_id_rows(server):
		# Without one the sync never read a tax ID of the shop's orders, so which had one isn't known
		return "its WooCommerce Server's Customer Field Map reads no tax ID"
	return None


def get_tax_id_rows(server: str) -> list:
	return [
		row
		for row in frappe.get_cached_doc("WooCommerce Server", server).get("customer_field_map") or []
		if get_target_fieldname(row) == "tax_id"
	]


def read_tax_ids(server: str, sales_orders: list) -> None:
	"""
	Give each of the Sales Orders `order_tax_id`, the tax ID its order gives ("" when none), read 100 orders a
	request. One whose order the shop deleted is flagged. Raises when the shop can't be read.
	"""
	from woocommerce_conduit.tasks.sync_sales_orders import load_wc_order
	from woocommerce_conduit.woocommerce.doctype.woocommerce_order.woocommerce_order import (
		WooCommerceOrder,
	)
	from woocommerce_conduit.woocommerce.woocommerce_api import (
		generate_woocommerce_record_name_from_domain_and_id,
	)

	map_rows = get_tax_id_rows(server)
	fields = set()
	for row in map_rows:
		first = get_first_field_names(cstr(row.woocommerce_field_name))
		if first is None:
			fields = {df.fieldname for df in frappe.get_meta("WooCommerce Order").fields}
			break
		fields.update(first)
	orders = WooCommerceOrder.load_records(
		server,
		{row.woocommerce_id for row in sales_orders},
		fields=sorted(fields),
		meta_keys=get_meta_keys(map_rows),
	)

	customer_meta = frappe.get_meta("Customer")
	for sales_order in sales_orders:
		order = orders.get(cstr(sales_order.woocommerce_id))
		if not order:
			# The list leaves out the orders in the trash, which can be read one by one
			try:
				order = load_wc_order(
					generate_woocommerce_record_name_from_domain_and_id(server, sales_order.woocommerce_id)
				)
			except frappe.DoesNotExistError:
				flag(
					sales_order.name,
					UNREAD_TAX_ID_ISSUE.format("the shop has deleted the order", sales_order.customer),
				)
				continue
		values = get_mapped_values(map_rows, get_order_data(order), customer_meta, order.name)
		sales_order.order_tax_id = cstr(values.get("tax_id")).strip()


def move_or_flag(server: str, row, tax_id: str) -> None:
	"""
	Move a Sales Order whose order was placed with another tax ID than its Customer's, or none, to the order's
	Customer, or flag it when it can't be moved
	"""
	from woocommerce_conduit.tasks.sync_sales_orders import SynchroniseSalesOrder, load_wc_order
	from woocommerce_conduit.woocommerce.woocommerce_api import (
		generate_woocommerce_record_name_from_domain_and_id,
	)

	frappe.db.set_value("Sales Order", row.name, "woocommerce_tax_id", tax_id, update_modified=False)
	sales_order = frappe.get_doc("Sales Order", row.name)
	placed_with = tax_id or "none"
	if reason := get_unmovable_reason(sales_order):
		flag(row.name, UNMOVED_ISSUE.format(placed_with, row.customer, row.customer_tax_id, reason))
		return
	if reason := get_unreadable_reason(server):
		flag(row.name, UNMOVED_ISSUE.format(placed_with, row.customer, row.customer_tax_id, reason))
		return

	name = generate_woocommerce_record_name_from_domain_and_id(server, row.woocommerce_id)
	sync = SynchroniseSalesOrder(woocommerce_order_name=name)
	try:
		# Whole, as the order's Customer, Address and Contact are found or made from it
		sync.woocommerce_order = load_wc_order(name)
	except frappe.DoesNotExistError:
		flag(
			row.name,
			UNMOVED_ISSUE.format(
				placed_with, row.customer, row.customer_tax_id, "the shop has deleted the order"
			),
		)
		return

	frappe.db.savepoint(MOVE_SAVEPOINT)
	try:
		move_sales_order(sales_order, sync)
	except Exception as error:
		frappe.db.rollback(save_point=MOVE_SAVEPOINT)
		frappe.log_error("WooCommerce Error", f"{frappe.get_traceback()}\n\nSales Order: {row.name}")
		flag(row.name, UNMOVED_ISSUE.format(placed_with, row.customer, row.customer_tax_id, error))


def flag(sales_order: str, message: str) -> None:
	"""
	Add an issue to those flagged on the Sales Order. A new one clears the mark of a person who dealt with the
	flag, as flag_sync_issue does.
	"""
	flagged = cstr(frappe.db.get_value("Sales Order", sales_order, "woocommerce_sync_issue"))
	if message in flagged:
		return
	frappe.db.set_value(
		"Sales Order",
		sales_order,
		{
			"woocommerce_sync_issue": f"{flagged}; {message}" if flagged else message,
			"woocommerce_sync_issue_checked_by": None,
			"woocommerce_sync_issue_checked_on": None,
		},
		update_modified=False,
	)
