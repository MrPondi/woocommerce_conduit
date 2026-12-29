"""
Making a Customer a company. A company has a tax ID, and saving a Customer in the desk as one with shop orders
moves them with it, once the person confirms (public/js/customer.js):

- Nothing of the Customer's has progressed (get_history): the Customer itself becomes the company, and its
  Sales Orders of shop orders take its name, tax ID, billing address and territory.
- Something has: the Customer stays as it was, and a new company Customer takes the Sales Orders nothing was
  made of or pays. The submitted ones are cancelled and amended (amend_for_customer).

A new company Customer goes the same way, with no orders.
"""

from contextlib import ExitStack

import frappe
from frappe import _
from frappe.contacts.doctype.address.address import get_address_display, get_default_address
from frappe.utils import cstr
from frappe.utils.synchronization import filelock

from woocommerce_conduit.company_registry import EU_TERRITORY, FOUND, addresses_match, look_up_company
from woocommerce_conduit.tasks.customer_tax_id import (
	amend_for_customer,
	get_followed_key,
	get_shop_sales_orders,
	get_unmovable_reason,
	name_sales_orders,
)
from woocommerce_conduit.tasks.order_customer import (
	EU_VAT_NUMBERS,
	SHOP_ROWS_FIELD,
	TAX_ID_PREFIX,
	clean_tax_id,
	get_buyer_lock_name,
	get_territory,
	normalise_tax_id,
)
from woocommerce_conduit.tasks.sync_sales_orders import SynchroniseSalesOrder, commit_order_sync

# A person waits for the request, so it gives up on a lock sooner than a sync's job does
LOCK_TIMEOUT = 30


def is_company(customer_type: str | None) -> bool:
	return customer_type in ("Company", "Partnership")


def becomes_company(doc) -> bool:
	"""
	Whether this save makes the Customer a company, or gives a company its first tax ID
	"""
	if not is_company(doc.customer_type):
		return False
	if doc.is_new():
		return True
	before = doc.get_doc_before_save()
	if not before:
		return False
	return not is_company(before.customer_type) or bool(doc.tax_id and not before.tax_id)


def is_outside_eu(customer: str | None) -> bool:
	"""
	Whether the Customer's billing Address is in a country outside the EU
	"""
	if not customer:
		return False
	address = get_default_address("Customer", customer)
	country = address and frappe.db.get_value("Address", address, "country")
	code = cstr(country and frappe.db.get_value("Country", country, "code")).upper()
	# VIES writes Greece as EL
	return bool(code) and code not in (*EU_VAT_NUMBERS, "PL", "GR")


def get_company_tax_id(doc) -> str:
	"""
	The tax ID of a company as it is kept: a NIP or EU VAT number cleaned (clean_tax_id), and, for a Customer
	billed outside the EU, whatever number it has, as typed. Throws when it has none, or one that is neither.
	"""
	typed = cstr(doc.tax_id).strip()
	if not typed:
		frappe.throw(_("A company needs a Tax ID. Without one, it is an Individual."), title=_("Tax ID"))
	if tax_id := clean_tax_id(typed):
		return tax_id
	if not is_outside_eu(None if doc.is_new() else doc.name):
		frappe.throw(
			_(
				"{0} isn't a valid NIP or EU VAT number. Only a company billed outside the EU keeps another kind of"
				" number, so add its billing Address first."
			).format(typed),
			title=_("Tax ID"),
		)
	return typed


def get_history(customer: str) -> bool:
	"""
	Whether anything of the Customer's has progressed, which stays with it as it is: an invoice, a delivery or a
	payment (drafts included), or a shop order's Sales Order that can't be moved
	"""
	not_cancelled = ["<", 2]
	if any(
		frappe.db.exists(doctype, {"customer": customer, "docstatus": not_cancelled})
		for doctype in ("Sales Invoice", "Delivery Note")
	):
		return True
	if frappe.db.exists(
		"Payment Entry", {"party_type": "Customer", "party": customer, "docstatus": not_cancelled}
	):
		return True
	return any(
		get_unmovable_reason(frappe.get_doc("Sales Order", row.name))
		for row in get_shop_sales_orders([customer])
	)


def plan_conversion(doc) -> dict | None:
	"""
	What making this Customer, as the form has it, a company would do, or None when its save makes it none
	"""
	before = None if doc.is_new() else frappe.get_doc("Customer", doc.name)
	doc._doc_before_save = before
	if not becomes_company(doc):
		return None
	tax_id = get_company_tax_id(doc)

	key = normalise_tax_id(tax_id)
	others = [
		row.name
		for row in frappe.get_all("Customer", filters={"tax_id": ["is", "set"]}, fields=["name", "tax_id"])
		if row.name != doc.name and normalise_tax_id(row.tax_id) == key
	]
	if others:
		frappe.throw(
			_("Customer {0} has tax ID {1} already: its orders go to that Customer.").format(
				", ".join(others), tax_id
			),
			title=_("Tax ID"),
		)

	company = look_up_company(tax_id) if clean_tax_id(tax_id) else None
	found = company if company and company["status"] == FOUND else {}
	split = bool(before) and get_history(doc.name)
	move, stay = [], []
	for row in get_shop_sales_orders([doc.name]) if before else []:
		(stay if get_unmovable_reason(frappe.get_doc("Sales Order", row.name)) else move).append(row.name)

	return {
		"tax_id": tax_id,
		"company": company,
		"company_name": found.get("name") or doc.customer_name,
		"territory": get_territory(found.get("territory"))
		or (get_territory(EU_TERRITORY) if not tax_id.isdigit() and clean_tax_id(tax_id) else None)
		or doc.territory,
		"split": split,
		"move": move,
		# Converted in place, there are none: nothing has progressed
		"stay": stay,
	}


def add_billing_address(customer: str, company: dict | None, country_code: str) -> str | None:
	"""
	The Customer's Address of the registry's, as its primary billing one: one it has already, else a new one.
	None when the registry gave no street or city.
	"""
	if not company or company.get("status") != FOUND:
		return None
	if not (company.get("address_line1") and company.get("city")):
		return None
	links = {"link_doctype": "Customer", "link_name": customer, "parenttype": "Address"}
	for name in frappe.get_all("Dynamic Link", filters=links, pluck="parent"):
		address = frappe.get_doc("Address", name)
		if (
			not address.disabled
			and address.pincode
			and addresses_match(company, address.address_line1, address.pincode)
		):
			address.is_primary_address = 1
			address.save()
			return name
	address = frappe.new_doc("Address")
	address.update(
		{
			"address_title": company.get("name"),
			"address_type": "Billing",
			"address_line1": company["address_line1"],
			"pincode": company.get("pincode"),
			"city": company["city"],
			"country": frappe.db.get_value("Country", {"code": country_code.lower()}),
			"is_primary_address": 1,
		}
	)
	address.append("links", {"link_doctype": "Customer", "link_name": customer})
	address.flags.ignore_mandatory = True
	address.insert()
	return address.name


def link_to_customer(doctype: str, name: str | None, customer: str) -> None:
	"""
	Link an Address or Contact to the Customer too: ERPNext refuses a Sales Order with one of another Customer's
	"""
	if not name:
		return
	doc = frappe.get_doc(doctype, name)
	if not doc.has_link("Customer", customer):
		doc.append("links", {"link_doctype": "Customer", "link_name": customer})
		doc.flags.ignore_mandatory = True
		doc.save()


def new_company_customer(customer, plan: dict, company_name: str):
	"""
	The company Customer of a split, known in the shops of the moved Sales Orders by its tax ID
	"""
	company = frappe.new_doc("Customer")
	company.update(
		{
			"customer_name": company_name,
			"customer_type": "Company",
			"tax_id": plan["tax_id"],
			"territory": plan["territory"],
			"customer_group": customer.customer_group,
		}
	)
	servers = frappe.get_all(
		"Sales Order", filters={"name": ["in", plan["move"]]}, pluck="woocommerce_server", distinct=True
	)
	for server in servers:
		company.append(
			SHOP_ROWS_FIELD,
			{
				"woocommerce_server": server,
				"woocommerce_identifier": TAX_ID_PREFIX + normalise_tax_id(plan["tax_id"]),
			},
		)
	company.flags.ignore_mandatory = True
	company.insert()
	return company


def get_order_values(company, address: str | None) -> dict:
	values = {"woocommerce_tax_id": company.tax_id}
	if company.territory:
		values["territory"] = company.territory
	if address:
		values["customer_address"] = address
		values["address_display"] = get_address_display(address)
	return values


def take_over_order(name: str, company, address: str | None) -> None:
	"""
	Put a Sales Order of the Customer, converted in place, on the company's details. Its order in the shop keeps
	the tax ID it had, which a pull then leaves alone (FOLLOWED_FIELD), set before the Sales Order's changes.
	"""
	sales_order = frappe.get_doc("Sales Order", name)
	values = get_order_values(company, address)
	values["woocommerce_tax_id_followed"] = get_followed_key(sales_order)
	values["customer_name"] = company.customer_name
	values["tax_id"] = company.tax_id
	if sales_order.get("title") == sales_order.customer_name:
		values["title"] = company.customer_name
	sales_order.db_set(values)


def move_order(name: str, company, old_customer: str, address: str | None) -> str:
	sales_order = frappe.get_doc("Sales Order", name)
	for doctype, linked in (
		("Address", address or sales_order.customer_address),
		("Address", sales_order.shipping_address_name),
		("Contact", sales_order.contact_person),
		("Contact", sales_order.get("woocommerce_recipient_contact")),
	):
		link_to_customer(doctype, linked, company.name)
	followed = get_followed_key(sales_order)
	contact = sales_order.contact_person

	def put_on_company(doc):
		doc.customer = company.name
		doc.update(get_order_values(company, address))
		doc.woocommerce_tax_id_followed = followed
		doc.title = company.customer_name
		if contact:
			doc.contact_person = contact
			doc.update(
				frappe.db.get_value(
					"Contact",
					contact,
					[
						"full_name as contact_display",
						"email_id as contact_email",
						"mobile_no as contact_mobile",
						"phone as contact_phone",
					],
					as_dict=True,
				)
			)

	comment = _("Moved from Customer {0} to the company {1}, by cancelling {2}.").format(
		old_customer, company.name, name
	)
	if sales_order.docstatus == 1:
		return amend_for_customer(sales_order, put_on_company, comment)
	put_on_company(sales_order)
	sales_order.flags.created_by_sync = True
	sales_order.save()
	sales_order.add_comment("Comment", comment)
	return name


def get_conversion_locks(doc, orders: list[str]) -> list[str]:
	"""
	The locks a conversion holds: those of the orders it moves, so no sync changes one meanwhile, then the tax
	ID's buyer lock, so an order with it doesn't make a second company Customer. In this order, as a sync takes
	its order's lock before its buyer's.
	"""
	locks = sorted(SynchroniseSalesOrder(sales_order_name=name).get_lock_name() for name in set(orders))
	return [*locks, get_buyer_lock_name("", get_company_tax_id(doc), None, None)]


def convert(doc, company_name: str, orders: list[str], commit: bool = False) -> str:
	"""
	Make the Customer, as the form has it, a company, as plan_conversion says. `orders` are the Sales Orders
	the person was shown to move, so one made or invoiced meanwhile asks them again. Returns the company
	Customer.

	`commit` is for a caller with nothing of its own to commit, the form, as for run_locked: once it holds the
	locks, it commits, to read what a sync that held them committed, and commits the conversion before it lets
	them go, so a sync that waits for it sees the company.
	"""
	with ExitStack() as held_locks:
		for lock_name in get_conversion_locks(doc, orders):
			held_locks.enter_context(filelock(lock_name, timeout=LOCK_TIMEOUT))
		if commit:
			commit_order_sync()
		company = convert_locked(doc, company_name, orders)
		if commit:
			commit_order_sync()
	return company


def convert_locked(doc, company_name: str, orders: list[str]) -> str:
	plan = plan_conversion(doc)
	if not plan:
		frappe.throw(_("This Customer doesn't become a company"))
	if sorted(plan["move"]) != sorted(orders):
		frappe.throw(_("The Customer's orders changed meanwhile. Save again to see them."))

	company_name = cstr(company_name).strip() or plan["company_name"]
	country = "PL" if plan["tax_id"].isdigit() else plan["tax_id"][:2].replace("EL", "GR")
	if plan["split"]:
		company = new_company_customer(frappe.get_doc("Customer", doc.name), plan, company_name)
		address = add_billing_address(company.name, plan["company"], country)
		for name in plan["move"]:
			move_order(name, company, doc.name, address)
		comment = _("Made Customer {0} a company, which took these Sales Orders: {1}.").format(
			company.name, name_sales_orders(plan["move"]) or _("none")
		)
		frappe.get_doc("Customer", doc.name).add_comment("Comment", comment)
		return company.name

	doc._doc_before_save = None
	doc.update({"customer_name": company_name, "tax_id": plan["tax_id"], "territory": plan["territory"]})
	doc.flags.woocommerce_company_conversion = True
	doc.save()
	address = add_billing_address(doc.name, plan["company"], country)
	for name in plan["move"]:
		take_over_order(name, doc, address)
	return doc.name


def get_form_doc(doc: str):
	"""
	The Customer as the form sends it, which the person may save
	"""
	values = frappe.parse_json(doc)
	if values.get("doctype") != "Customer":
		frappe.throw(_("Not a Customer"))
	customer = frappe.get_doc(values)
	if values.get("__islocal"):
		customer.set("__islocal", 1)
		customer.check_permission("create")
	else:
		customer.check_permission("write")
	return customer


@frappe.whitelist(methods=["POST"])
def get_company_conversion(doc: str) -> dict | None:
	return plan_conversion(get_form_doc(doc))


@frappe.whitelist(methods=["POST"])
def convert_to_company(doc: str, company_name: str, orders: str) -> str:
	return convert(get_form_doc(doc), company_name, frappe.parse_json(orders), commit=True)
