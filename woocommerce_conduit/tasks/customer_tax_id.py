"""
A shop order's Sales Order sits on a Customer with the tax ID the order was placed with (woocommerce_tax_id),
or on one without a tax ID when it had none. The sync never puts it elsewhere (order_customer.py), and these
Customer hooks keep a person from doing it by the Customer: a tax ID given, changed or taken away, or a merge,
that would leave a Sales Order of the Customer on another tax ID than its order's. An order without a tax ID on
a company's Customer would be invoiced to the company, and a company's order on a person's to a consumer.

A Sales Order nobody made from the shop is a person's to decide about, and so is a cancelled one.
"""

import frappe
from frappe import _
from frappe.utils import cstr

from woocommerce_conduit.tasks.order_customer import (
	clean_tax_id,
	find_customer_by_tax_id,
	get_buyer_lock_name,
	get_tax_id_issue,
	is_refused_tax_id,
	normalise_tax_id,
)
from woocommerce_conduit.tasks.order_status import get_order_invoices
from woocommerce_conduit.tasks.sync import without_item_price_writes
from woocommerce_conduit.woocommerce.doctype.woocommerce_order.woocommerce_order import get_address_data

# How many Sales Orders a refusal names
MAX_NAMED = 10


def get_shop_sales_orders(customers: list[str]) -> list:
	"""
	The Sales Orders of shop orders of the Customers, not cancelled, with the tax ID their order was placed with
	"""
	return frappe.get_all(
		"Sales Order",
		filters={
			"customer": ["in", customers],
			"docstatus": ["<", 2],
			"woocommerce_server": ["is", "set"],
			"woocommerce_id": ["is", "set"],
		},
		fields=["name", "customer", "woocommerce_tax_id"],
		order_by="creation asc",
	)


def get_moved_off_tax_id(sales_orders: list, before, after) -> list[str]:
	"""
	Those of the Sales Orders whose order's tax ID is their Customer's `before`, and wouldn't be `after`: the
	ones a change of the Customer would put on another tax ID than their order's. One on another tax ID already
	is left out, as the change doesn't make it so.
	"""
	before, after = normalise_tax_id(before), normalise_tax_id(after)
	if before == after:
		return []
	return [
		row.name
		for row in sales_orders
		if normalise_tax_id(row.woocommerce_tax_id) == before
		and normalise_tax_id(row.woocommerce_tax_id) != after
	]


def name_sales_orders(names: list[str]) -> str:
	named = ", ".join(names[:MAX_NAMED])
	if len(names) > MAX_NAMED:
		named += " " + _("and {0} more").format(len(names) - MAX_NAMED)
	return named


def validate_tax_id_change(doc, method=None) -> None:
	"""
	Customer validate: refuse a tax ID given, changed or taken away while the Customer has Sales Orders of shop
	orders placed with the one it had. A person who also buys for their firm has two Customers, and a company's
	orders go to the Customer of its tax ID, so a company is given a Customer of its own instead.
	"""
	if doc.is_new() or not doc.has_value_changed("tax_id"):
		return
	before = (doc.get_doc_before_save() or frappe._dict()).get("tax_id")
	names = get_moved_off_tax_id(get_shop_sales_orders([doc.name]), before, doc.tax_id)
	if not names:
		return
	frappe.throw(
		_(
			"Customer {0} has Sales Orders of shop orders placed with tax ID {1}: {2}. They would be invoiced as"
			" placed with {3}. Give the company a Customer of its own, with its tax ID, whose orders go to it."
		).format(
			doc.name,
			cstr(before) or _("none"),
			name_sales_orders(names),
			cstr(doc.tax_id) or _("none"),
		),
		title=_("Tax ID of the shop's orders"),
	)


def validate_merge(doc, method=None, old=None, new=None, merge=False) -> None:
	"""
	Customer before_rename: refuse a merge that would put Sales Orders of shop orders on another tax ID than
	their order's. The kept Customer keeps its tax ID, or takes the merged one's when it has none
	(record_merge), and gets the merged one's Sales Orders. So a person's Customer and a company's aren't merged,
	nor two companies'.
	"""
	if not merge or not frappe.db.exists("Customer", new):
		return
	tax_ids = {
		row.name: row.tax_id
		for row in frappe.get_all("Customer", filters={"name": ["in", [old, new]]}, fields=["name", "tax_id"])
	}
	kept_tax_id = tax_ids.get(new) or tax_ids.get(old)
	sales_orders = get_shop_sales_orders([old, new])
	names = []
	for customer in (old, new):
		names += get_moved_off_tax_id(
			[row for row in sales_orders if row.customer == customer], tax_ids.get(customer), kept_tax_id
		)
	if not names:
		return
	frappe.throw(
		_(
			"Customers {0} and {1} can't be merged: the Sales Orders {2} of shop orders would be on the tax ID {3},"
			" which their orders weren't placed with, and be invoiced so."
		).format(old, new, name_sales_orders(names), cstr(kept_tax_id) or _("none")),
		title=_("Tax ID of the shop's orders"),
	)


# What links to a Sales Order, as (doctype, link field, parent doctype or None for the doctype itself): it would
# be left on the cancelled Sales Order, and its Customer, if the Sales Order were moved. Drafts count too.
LINKED_DOCUMENTS = (
	("Sales Invoice Item", "sales_order", "Sales Invoice"),
	("Delivery Note Item", "against_sales_order", "Delivery Note"),
	("Pick List Item", "sales_order", "Pick List"),
	("Material Request Item", "sales_order", "Material Request"),
	("Purchase Order Item", "sales_order", "Purchase Order"),
	("Work Order", "sales_order", None),
)
# What links to a Sales Order by a reference, as (child doctype, doctype field, name field, parent doctype)
REFERENCING_DOCUMENTS = (
	("Payment Entry Reference", "reference_doctype", "reference_name", "Payment Entry"),
	("Journal Entry Account", "reference_type", "reference_name", "Journal Entry"),
)
# How the Sales Order is cancelled and amended, moving it to its order's Customer
MOVE_SAVEPOINT = "woocommerce_move_sales_order"


def get_linked_documents(
	sales_order: str, submitted_only: bool = False, leave_out: tuple[str, ...] = ()
) -> list[str]:
	"""
	The documents, not cancelled, that a Sales Order was made into or that pay it, as `Doctype name`: a Sales
	Order with any can't be moved to another Customer, as they would stay with the one it has. Only those
	submitted with `submitted_only`, which Frappe won't cancel the Sales Order with (get_made_from), and not of
	the doctypes in `leave_out`.
	"""
	docstatus = 1 if submitted_only else ["<", 2]
	linked = []
	for doctype, fieldname, parent_doctype in LINKED_DOCUMENTS:
		if (parent_doctype or doctype) in leave_out:
			continue
		names = frappe.get_all(
			doctype,
			# A child row has its parent's docstatus
			filters={fieldname: sales_order, "docstatus": docstatus},
			pluck="parent" if parent_doctype else "name",
			distinct=True,
		)
		linked += [f"{parent_doctype or doctype} {name}" for name in names]
	for doctype, type_field, name_field, parent_doctype in REFERENCING_DOCUMENTS:
		if parent_doctype in leave_out:
			continue
		names = frappe.get_all(
			doctype,
			filters={type_field: "Sales Order", name_field: sales_order, "docstatus": docstatus},
			pluck="parent",
			distinct=True,
		)
		linked += [f"{parent_doctype} {name}" for name in names]
	if "Payment Request" not in leave_out:
		linked += [
			f"Payment Request {name}"
			for name in frappe.get_all(
				"Payment Request",
				filters={
					"reference_doctype": "Sales Order",
					"reference_name": sales_order,
					"docstatus": docstatus,
				},
				pluck="name",
			)
		]
	return linked


def get_unmovable_reason(sales_order) -> str | None:
	"""
	Why a Sales Order can't be moved to another Customer, if it can't: anything was made of it or pays it, or it
	is closed, which ERPNext doesn't cancel
	"""
	if linked := get_linked_documents(sales_order.name):
		return _("{0} link to it").format(", ".join(linked))
	if sales_order.get("per_billed") or sales_order.get("per_delivered") or sales_order.get("advance_paid"):
		return _("it is billed, delivered or paid in part")
	if sales_order.status == "Closed":
		return _("it is closed")
	return None


def move_sales_order(sales_order, sync) -> str:
	"""
	Put a submitted Sales Order on the Customer of its order, which `sync`, a SynchroniseSalesOrder with the
	order loaded whole, finds or makes as for a new order: the Customer of the order's tax ID, else the person's.
	Returns the amendment.

	ERPNext doesn't change the Customer of a submitted Sales Order, so it is cancelled and amended, as the form's
	Cancel and Amend do and as the sync amends one whose order came back: ERPNext validates the amendment for its
	Customer (its name, tax ID, addresses and Contact fetched and rendered again), the cancelled one keeps who
	it was on, and its Stock Reservation Entries are cancelled and made again for the amendment. Only for a
	Sales Order nothing was made of or pays (get_unmovable_reason), which a cancel would leave behind.
	"""
	old_customer = sales_order.customer
	customer = sync.create_or_link_customer_and_address()
	if not customer or customer == old_customer:
		frappe.throw(_("No other Customer was found or made for its order"))

	with without_item_price_writes():
		on_hold = sales_order.status == "On Hold"
		# Nothing of the move is pushed to the shop
		sales_order.flags.created_by_sync = True
		sales_order.cancel()

		amendment = frappe.copy_doc(sales_order)
		amendment.amended_from = sales_order.name
		amendment.docstatus = 0
		# ERPNext fills them in again for the new Customer
		for fieldname in (
			"customer_name",
			"tax_id",
			"customer_group",
			"territory",
			"address_display",
			"shipping_address",
			"contact_person",
			"contact_display",
			"contact_email",
			"contact_mobile",
			"contact_phone",
		):
			amendment.set(fieldname, None)
		sync.set_customer_in_sales_order(amendment)
		issues = [cstr(sales_order.woocommerce_sync_issue), *sync.customer_issues]
		amendment.woocommerce_sync_issue = "; ".join(issue for issue in issues if issue) or None
		# Whether the buyer is the Customer's may make the invoice wrong, and is new to whoever dealt with the flag
		if sync.customer_issues:
			amendment.woocommerce_finance_issue = 1
			amendment.woocommerce_sync_issue_checked_by = None
			amendment.woocommerce_sync_issue_checked_on = None
		amendment.flags.ignore_mandatory = True
		amendment.flags.created_by_sync = True
		amendment.insert()
		amendment.submit()
		amendment.reload()
		amendment.flags.created_by_sync = True
		if on_hold:
			amendment.update_status("On Hold")
		amendment.add_comment(
			"Comment",
			_(
				"Moved from Customer {0} by cancelling {1}: its order was placed with tax ID {2}, which {0} doesn't"
				" have."
			).format(old_customer, sales_order.name, sync.order_tax_id or _("none")),
		)
	return amendment.name


def follow_tax_id_change(sync) -> None:
	"""
	A pull of an order seen before, whose tax ID isn't the one its Sales Order was made with (get_tax_id_change):
	the buyer asked for a company's invoice after placing it, say, and the shop's staff added its tax ID. `sync`
	is the SynchroniseSalesOrder of the pull, with its Sales Order and order loaded.
	- The Sales Order's Customer has the order's tax ID, or has none when the order has none: a person moved it
	  there (Cancel, Amend for that Customer). It takes the tax ID, and nothing is flagged.
	- A tax ID taken away, or one that isn't valid: flagged, as whose order it is is for a person to say.
	- A submitted Sales Invoice bills it: flagged, as the invoice was issued to the Customer it has.
	- Its Customer has no other Sales Order of a shop order placed with the tax ID it has (none, for a person's),
	  and no other Customer has the new one: the Customer is given the tax ID, and the order's company name when
	  it has one, which makes it the company's (give_customer_tax_id). Noted, without holding the invoice.
	- Else it is moved to the Customer the order gets now, that of its tax ID or a new one (move_sales_order),
	  unless something was made of it or pays it (get_unmovable_reason): then flagged.
	"""
	sales_order = sync.sales_order
	issue = sync.get_tax_id_change(sales_order)
	if not issue:
		return
	values, typed = sync.get_customer_values()
	tax_id = cstr(values.get("tax_id"))
	# Kept as it was typed before the sync took only a valid one
	if normalise_tax_id(tax_id) == normalise_tax_id(clean_tax_id(sales_order.get("woocommerce_tax_id"))):
		# The same tax ID, and what the buyer typed isn't one
		sync.flag_sync_issue(issue, finance=True)
		return

	customer_tax_id = frappe.db.get_value("Customer", sales_order.customer, "tax_id")
	if normalise_tax_id(customer_tax_id) == normalise_tax_id(tax_id):
		sales_order.db_set("woocommerce_tax_id", tax_id, update_modified=False)
		if is_refused_tax_id(typed):
			sync.flag_sync_issue(get_tax_id_issue(typed), finance=True)
		return
	if not tax_id or sales_order.docstatus != 1:
		sync.flag_sync_issue(issue, finance=True)
		return
	if any(invoice.docstatus == 1 for invoice in get_order_invoices(sales_order.name)):
		sync.flag_sync_issue(issue, finance=True)
		return

	server = sales_order.woocommerce_server
	# Another order's sync may give a Customer the tax ID, or make one with it, meanwhile
	if lock_name := get_buyer_lock_name(server, tax_id, None, None):
		sync.hold_lock(lock_name)
	others = [row for row in get_shop_sales_orders([sales_order.customer]) if row.name != sales_order.name]
	if not get_moved_off_tax_id(others, customer_tax_id, tax_id) and not find_customer_by_tax_id(
		server, tax_id
	):
		step = lambda: give_customer_tax_id(sync, tax_id, customer_tax_id)  # noqa: E731
		failure = _("its Customer could not be given it: {0}")
	elif reason := get_unmovable_reason(sales_order):
		sync.flag_sync_issue(
			_("{0}. It wasn't moved to the order's Customer, as {1}").format(issue, reason), finance=True
		)
		return
	else:
		step = lambda: move_to_order_customer(sync)  # noqa: E731
		failure = _("it could not be moved to the order's Customer: {0}")
	# The issue is formatted already, and may hold braces of its own
	escaped = issue.replace("{", "{{").replace("}", "}}")
	if not sync.run_flagged(step, escaped + ". " + failure, finance=True):
		# Rolled back, as the database has it
		sync.sales_order.reload()


def give_customer_tax_id(sync, tax_id: str, before) -> None:
	"""
	Give the Customer of the Sales Order the tax ID its order has now, and the order's company name with the type
	Company when the order has one: it has no other Sales Order of a shop order placed with the tax ID it had
	(follow_tax_id_change), so it is the company's now. The Sales Order takes the tax ID, and the Customer's
	name and tax ID that ERPNext fetches onto it, and is noted, without holding the invoice. Its rows of the
	shops stay, which the account's lookup doesn't find it by any more, as it has a tax ID.
	"""
	sales_order = sync.sales_order
	company = cstr(get_address_data(sync.woocommerce_order, "billing").get("company")).strip()
	# First, so the Customer's guard (validate_tax_id_change) finds it placed with the tax ID the Customer gets
	sales_order.db_set("woocommerce_tax_id", tax_id, update_modified=False)
	customer = frappe.get_doc("Customer", sales_order.customer)
	customer.tax_id = tax_id
	if company:
		customer.customer_name = company
		customer.customer_type = "Company"
	customer.flags.ignore_mandatory = True
	customer.save()
	fetched = {"customer_name": customer.customer_name, "tax_id": customer.tax_id}
	# Its title is the Customer's name when it was made
	if sales_order.get("title") == sales_order.customer_name:
		fetched["title"] = customer.customer_name
	sales_order.db_set(fetched, update_modified=False)
	placed = _("with {0}").format(before) if before else _("without a tax ID")
	customer.add_comment(
		"Comment",
		_(
			"Given tax ID {0}, as the shop's order of Sales Order {1} has it now, and none of its other Sales"
			" Orders of shop orders was placed {2}."
		).format(tax_id, sales_order.name, placed),
	)
	if company:
		note = _(
			"The order's tax ID is now {0}: its Customer {1} has it too, and the company's name, {2}, as no other"
			" order of theirs was placed {3}"
		).format(tax_id, customer.name, company, placed)
	else:
		note = _(
			"The order's tax ID is now {0}: its Customer {1} has it too, as no other order of theirs was placed {2}"
		).format(tax_id, customer.name, placed)
	sync.flag_sync_issue(note, finance=False)


def move_to_order_customer(sync) -> None:
	"""
	Move the Sales Order of the pull to the Customer its order gets now (move_sales_order), and carry on with the
	amendment
	"""
	amendment = move_sales_order(sync.sales_order, sync)
	sync.sales_order = frappe.get_doc("Sales Order", amendment)
	sync.sales_order.flags.created_by_sync = True


def take_customer_tax_id(doc, method=None) -> None:
	"""
	Sales Order validate: a person's amendment of a shop order's Sales Order for another Customer, made as its
	order's tax ID changed, is placed with the tax ID of the Customer they picked rather than the one it copied,
	and with the copied one again when they pick the amended Sales Order's Customer back. The next pull flags it
	if the order doesn't have that tax ID (follow_tax_id_change).
	"""
	if doc.flags.created_by_sync or not doc.amended_from or doc.docstatus == 2:
		return
	if not (doc.get("woocommerce_server") and doc.get("woocommerce_id")):
		return
	amended = frappe.db.get_value(
		"Sales Order", doc.amended_from, ["customer", "woocommerce_tax_id"], as_dict=True
	)
	if not amended:
		return
	if amended.customer == doc.customer:
		doc.woocommerce_tax_id = amended.woocommerce_tax_id
	else:
		doc.woocommerce_tax_id = clean_tax_id(frappe.db.get_value("Customer", doc.customer, "tax_id"))
