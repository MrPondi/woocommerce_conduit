"""
The Customer of a new Sales Order, with the Address and Contact of its order. An order goes to the Customer
with its tax ID, else to a registered customer's by their account, else, for a guest, an account no Customer is
known by yet, or an order the shop's staff placed for someone, to the one with its email. The tax ID and the
email find any Customer, of another shop or made by hand, those of the order's shop first. Only when there is
none is a Customer made for it.

A Customer with a tax ID is a company's, and only an order that carries that tax ID goes to it: the account
and the email never find it. So an order without a tax ID never goes to a company, which would put the
company's tax ID on the invoice of a private purchase, and a person who also buys for their firm has two
Customers. An order with a tax ID goes to the Customer with it, else to a new one, never to the Customer of its
account or email, which an order never gives a tax ID: that Customer's earlier orders were placed without one.
A company's Customer is known in the shop by its tax ID (TAX_ID_PREFIX), never by the account. A tax ID is one
when it is a Polish NIP (its check digit right) or another EU state's VAT number (clean_tax_id): anything else
the buyer typed in its field is no tax ID, and flagged.

A Customer's rows (Customer WooCommerce Server) are the shops it buys in, each with how the shop knows it: an
account's username, which finds it for the account's orders, or how the shop's first order found it. A Customer
an order surely belongs to gets the row it lacks, and a merge moves the merged Customer's rows to the kept one.

An order never renames the Customer it finds or rewrites its Addresses: ERPNext puts the Customer's name and
tax ID on every Sales Order, invoice and delivery of it, and renders their addresses from the linked Address
whenever they are saved. The order adds the Address and Contact the Customer lacks, its Sales Order links
them, and it is flagged when the Customer bears another name than the order. An order shipped to someone else,
a gift say, also gives its recipient a Contact at the shipping Address, which its Sales Order names, for the
parcel's label.
"""

import hashlib
import re
import unicodedata
from collections.abc import Callable
from typing import TYPE_CHECKING, Literal

import frappe
import phonenumbers
from erpnext.selling.doctype.customer.customer import Customer
from frappe import _
from frappe.contacts.doctype.address.address import Address
from frappe.contacts.doctype.contact.contact import Contact
from frappe.query_builder.functions import Coalesce
from frappe.utils import cint, cstr, validate_phone_number

from woocommerce_conduit.company_registry import get_registry_issues, look_up_company
from woocommerce_conduit.tasks.field_map import get_mapped_values, get_target_fieldname
from woocommerce_conduit.tasks.sync import is_transient_error
from woocommerce_conduit.woocommerce.doctype.woocommerce_order.woocommerce_order import (
	WooCommerceOrder,
	get_address_data,
)
from woocommerce_conduit.woocommerce.woocommerce_api import log_and_raise_error

if TYPE_CHECKING:
	from woocommerce_conduit.tasks.sync_sales_orders import SyncedOrder
	from woocommerce_conduit.woocommerce.doctype.customer_woocommerce_server.customer_woocommerce_server import (
		CustomerWooCommerceServer,
	)
	from woocommerce_conduit.woocommerce.doctype.woocommerce_server.woocommerce_server import (
		WooCommerceServer,
	)

# The rows of the shops a Customer buys in, each with how the shop knows it
SHOP_ROW_DOCTYPE = "Customer WooCommerce Server"
SHOP_ROWS_FIELD = "woocommerce_servers"
# The WordPress roles of a shop's staff, who place orders for other people
STAFF_ROLES = ("administrator", "shop_manager")
# The identifier of a guest's Customer, before the id of the order it was made for
GUEST_PREFIX = "Guest-"
# The identifier of a company's Customer in a shop, made for an order with its tax ID or found by it. The
# account's username, or a guest's order, names the person's Customer, as the account and the email never find
# a Customer with a tax ID.
TAX_ID_PREFIX = "TaxID-"
# The lock of a buyer's find-or-create (get_buyer_lock_name)
BUYER_LOCK_PREFIX = "woocommerce_buyer_"
# The fields an address of the order is compared with the Customer's Addresses by
ADDRESS_KEY_FIELDS = ("address_line1", "address_line2", "city", "state", "pincode", "country", "phone")
# What Frappe refuses in a phone field: all but digits, spaces and `+-_,.*#()` (PHONE_NUMBER_PATTERN)
REFUSED_PHONE_CHARACTERS = re.compile(r"[^0-9 +_\-,.*#()]")
# What a cleaned phone number doesn't start or end with
PHONE_NUMBER_ENDS = " .,-_"
# What a tax ID is written with besides its letters and digits, left out
TAX_ID_SEPARATORS = re.compile(r"[\s\-./:,]")
# The weights of a NIP's first nine digits, whose sum modulo 11 is its tenth
NIP_WEIGHTS = (6, 5, 7, 2, 3, 4, 5, 6, 7)
# The VAT numbers of the other EU states, by the code they are written with, as VIES takes them: the pattern of
# what follows the code. Greece's is EL, though GR is typed too, and XI is Northern Ireland's.
EU_VAT_NUMBERS = {
	"AT": r"U\d{8}",
	"BE": r"[01]\d{9}",
	"BG": r"\d{9,10}",
	"CY": r"\d{8}[A-Z]",
	"CZ": r"\d{8,10}",
	"DE": r"\d{9}",
	"DK": r"\d{8}",
	"EE": r"\d{9}",
	"EL": r"\d{9}",
	"GR": r"\d{9}",
	"ES": r"[A-Z0-9]\d{7}[A-Z0-9]",
	"FI": r"\d{8}",
	"FR": r"[A-HJ-NP-Z0-9]{2}\d{9}",
	"HR": r"\d{11}",
	"HU": r"\d{8}",
	"IE": r"\d{7}[A-W][A-I]?|\d[A-Z+*]\d{5}[A-W]",
	"IT": r"\d{11}",
	"LT": r"\d{9}|\d{12}",
	"LU": r"\d{8}",
	"LV": r"\d{11}",
	"MT": r"\d{8}",
	"NL": r"\d{9}B\d{2}",
	"PT": r"\d{9}",
	"RO": r"\d{2,10}",
	"SE": r"\d{12}",
	"SI": r"\d{8}",
	"SK": r"\d{10}",
	"XI": r"\d{9}|\d{12}|GD\d{3}|HA\d{3}",
}


class WooCustomer(Customer):
	woocommerce_servers: list["CustomerWooCommerceServer"]


def normalise_text(value) -> str:
	"""
	Text as it is compared: regardless of case, and of the spaces around and between its words
	"""
	return " ".join(cstr(value).split()).casefold()


def same_name(name, other_name) -> bool:
	return normalise_text(name) == normalise_text(other_name)


def normalise_tax_id(tax_id) -> str:
	"""
	A tax ID as it is compared: its letters and digits in capitals, without a `NIP` before it or a country
	prefix. So `PL 679-100-38-01`, `NIP: 679-100-38-01` and `6791003801` are the same.
	"""
	key = re.sub(r"[^0-9A-Z]", "", cstr(tax_id).upper()).removeprefix("NIP")
	return re.sub(r"^[A-Z]{2}(?=\d)", "", key)


# The order's tax ID a pull of the Sales Order last followed or flagged, or that a person's amendment for another
# Customer decided about (tax_id_key), so a pull acts on a change of the order's tax ID once
# (customer_tax_id.follow_tax_id_change). Set on create, as the order's tax ID then.
FOLLOWED_FIELD = "woocommerce_tax_id_followed"
# What tax_id_key gives for no tax ID, as an empty field says nothing was recorded
NO_TAX_ID_KEY = "-"


def tax_id_key(tax_id) -> str:
	"""
	A tax ID as the order tax ID a pull dealt with is kept and compared (FOLLOWED_FIELD): normalised, as a valid
	one (clean_tax_id), else NO_TAX_ID_KEY. A Sales Order's woocommerce_tax_id may hold a number as it was
	typed, that of a company outside the EU (company_customer.get_company_tax_id).
	"""
	return normalise_tax_id(clean_tax_id(tax_id)) or NO_TAX_ID_KEY


def is_valid_nip(digits: str) -> bool:
	"""
	Whether ten digits are a Polish NIP: the first isn't 0 (a tax office's code), and the last is the check
	digit of the others
	"""
	if not re.fullmatch(r"[1-9]\d{9}", digits):
		return False
	check = sum(int(digit) * weight for digit, weight in zip(digits, NIP_WEIGHTS, strict=False)) % 11
	return check == int(digits[9])


def clean_tax_id(tax_id) -> str:
	"""
	A tax ID an order gave, as it is kept: a Polish NIP as its ten digits, as KSeF writes it, however it was
	typed (`PL 679-100-38-01`, `NIP: 6791003801`), and another EU state's VAT number with its country code,
	without spaces or dashes (`DE123456789`). Empty when it is neither: a NIP with a wrong check digit, a
	`brak` ("none"), a `-`, or a number without its country code that isn't a NIP.
	"""
	text = TAX_ID_SEPARATORS.sub("", cstr(tax_id).upper()).removeprefix("NIP")
	if is_valid_nip(text):
		return text
	if text.startswith("PL"):
		return text[2:] if is_valid_nip(text[2:]) else ""
	pattern = EU_VAT_NUMBERS.get(text[:2])
	return text if pattern and re.fullmatch(pattern, text[2:]) else ""


def is_refused_tax_id(tax_id) -> bool:
	"""
	Whether the buyer typed something in the tax ID's field that isn't a tax ID (clean_tax_id) but may have been
	meant for one: it has a digit. A `brak` ("none") or a `-` says there is none.
	"""
	return bool(re.search(r"\d", cstr(tax_id))) and not clean_tax_id(tax_id)


def get_tax_id_issue(tax_id) -> str:
	"""
	What a Sales Order is flagged with when the buyer typed something in the tax ID's field that isn't one
	"""
	return _(
		"The buyer gave {0} as the tax ID, which isn't a valid NIP or EU VAT number, so the order was taken as a"
		" private purchase: check it before invoicing"
	).format(cstr(tax_id).strip())


def normalise_phone(phone) -> str:
	"""
	A phone number as it is compared: its last 9 digits, so `+48 500 100 200` and `500100200` are the same. A
	number of fewer digits isn't compared.
	"""
	digits = re.sub(r"\D", "", cstr(phone))
	return digits[-9:] if len(digits) >= 9 else ""


def clean_phone(phone) -> str:
	"""
	A phone number of the order as Frappe takes it in a phone field (validate_phone_number: digits, spaces and
	`+-_,.*#()`, at most 20 characters), before international_phone gives it its country code. One Frappe takes
	is kept as it is. Otherwise its dashes become hyphens, its digits and spaces plain ones, and the other
	characters Frappe refuses are dropped, a `tel.` say. Empty when that still isn't a number Frappe takes, say
	one of more than 20 characters.
	"""
	phone = cstr(phone).strip()
	if not phone or validate_phone_number(phone):
		return phone
	# NFKC: full-width plus signs and parentheses, and no-break spaces, as their plain forms
	text = "".join(clean_phone_character(char) for char in unicodedata.normalize("NFKC", phone))
	text = " ".join(REFUSED_PHONE_CHARACTERS.sub(" ", text).split()).strip(PHONE_NUMBER_ENDS)
	return text if validate_phone_number(text) else ""


def clean_phone_character(char: str) -> str:
	if char.isdecimal():
		# A digit of any script
		return str(unicodedata.decimal(char))
	# Unicode's dashes, and the minus sign, which it counts among the maths symbols
	if unicodedata.category(char) == "Pd" or char == "\u2212":
		return "-"
	return " " if char.isspace() else char


def is_refused_phone(phone) -> bool:
	"""
	Whether the order gave a phone number that ERPNext can't take even cleaned (clean_phone). A text without a
	digit, a `brak` ("none") say, is no number to tell a person of.
	"""
	phone = cstr(phone).strip()
	return bool(re.search(r"\d", phone)) and not clean_phone(phone)


def international_phone(phone, region: str | None) -> str:
	"""
	A phone number of the order with its country code, as E.164 writes it (`+48500100200`): read as a number of
	`region`, the ISO code of its address's country, unless it gives a code of its own. One the numbering plan
	doesn't know as valid is kept as clean_phone leaves it, as writing it otherwise could change the number, and
	so is one with an extension (`#12`), which E.164 has no place for.
	"""
	phone = clean_phone(phone)
	if not phone:
		return phone
	try:
		number = phonenumbers.parse(phone, region)
	except phonenumbers.NumberParseException:
		return phone
	if number.extension or not phonenumbers.is_valid_number(number):
		return phone
	return phonenumbers.format_number(number, phonenumbers.PhoneNumberFormat.E164)


def get_phone_key(phone, region: str | None) -> str:
	"""
	A phone number as it is compared: the digits of its international form (international_phone), so
	`500 100 200` and `+48500100200` are the same in Poland, however a number was stored before
	"""
	return re.sub(r"\D", "", international_phone(phone, region))


def get_country_code(country: str | None) -> str | None:
	"""
	The ISO code of a Country, as phonenumbers names the region a number is read in
	"""
	code = frappe.get_cached_value("Country", country, "code") if country else None
	return cstr(code).upper() or None


def get_territory(name: str | None) -> str | None:
	"""
	The Territory a registry names, when the site has it
	"""
	return name if name and frappe.db.exists("Territory", name) else None


def get_shop_first(names: list[str], woocommerce_server: str) -> str | None:
	"""
	The first of `names`, Customers the oldest first, that has a row of the shop, else the first of them: a
	Customer of the order's shop goes before those of other shops and those made by hand
	"""
	if not names:
		return None
	in_shop = set(
		frappe.get_all(
			SHOP_ROW_DOCTYPE,
			filters={
				"parenttype": "Customer",
				"parent": ["in", names],
				"woocommerce_server": woocommerce_server,
			},
			pluck="parent",
		)
	)
	return next((name for name in names if name in in_shop), names[0])


def find_customer_by_account(woocommerce_server: str, identifier: str) -> str | None:
	"""
	The enabled Customer without a tax ID whose row names the account in the shop: its username, or its email
	when the shop no longer has the account. A disabled one is passed over, as ERPNext refuses a Sales Order for
	it: the order then goes to the Customer of its email, or a new one. A merge moves the merged Customer's rows
	to the one it keeps, so the account's orders go there rather than to a new one. A Customer with a tax ID is
	a company's, which only the tax ID finds, though it may have the account's row, by a merge say.
	"""
	row = frappe.qb.DocType(SHOP_ROW_DOCTYPE)
	customer = frappe.qb.DocType("Customer")
	names = (
		frappe.qb.from_(row)
		.join(customer)
		.on(customer.name == row.parent)
		.select(customer.name)
		.where(row.parenttype == "Customer")
		.where(row.woocommerce_server == woocommerce_server)
		.where(row.woocommerce_identifier == identifier)
		.where(customer.disabled == 0)
		.where(Coalesce(customer.tax_id, "") == "")
		.orderby(row.creation)
		.limit(1)
	).run(pluck=True)
	return next(iter(names), None)


def get_buyer(billing: dict, tax_id=None, region: str | None = None) -> frappe._dict:
	"""
	Who placed the order, as its billing address says. `name` is what a Customer made for the order is called:
	the company, else the person, else their email. `region` is the country their phone is read in
	(international_phone).
	"""
	first_name = cstr(billing.get("first_name")).strip()
	last_name = cstr(billing.get("last_name")).strip()
	company = cstr(billing.get("company")).strip()
	email = cstr(billing.get("email")).strip()
	return frappe._dict(
		first_name=first_name,
		last_name=last_name,
		company=company,
		name=company or f"{first_name} {last_name}".strip() or email,
		email=email,
		phone=international_phone(billing.get("phone"), region),
		phone_region=region,
		tax_id=cstr(tax_id).strip(),
	)


def set_contact_phone(contact_name: str, phone: str | None) -> None:
	"""
	Give a Contact this one phone, or none, as a recipient's taken again has this order's shipping phone. Saved
	only when it differs.
	"""
	contact: Contact = frappe.get_doc("Contact", contact_name)  # type: ignore
	if [row.phone for row in contact.phone_nos] == ([phone] if phone else []):
		return
	contact.phone_nos = []
	if phone:
		contact.add_phone(phone, is_primary_mobile_no=1, is_primary_phone=1)
	contact.flags.ignore_mandatory = True
	contact.save()


def get_recipient(shipping: dict, region: str | None = None) -> frappe._dict:
	"""
	Who the order is shipped to, as its shipping address says, as get_buyer gives the buyer: their name, company
	and phone, read in `region`, the country of the shipping address. An address has no email.
	"""
	return frappe._dict(
		first_name=cstr(shipping.get("first_name")).strip(),
		last_name=cstr(shipping.get("last_name")).strip(),
		company=cstr(shipping.get("company")).strip(),
		email="",
		phone=international_phone(shipping.get("phone"), region),
	)


def get_account_identifier(account: dict | None, buyer) -> str | None:
	"""
	What identifies a registered customer's Customer: their username, or their email when the shop no longer
	has the account (with the company, as one email can buy for several). None without either.
	"""
	if username := cstr((account or {}).get("username")).strip():
		return username
	email = cstr((account or {}).get("email")).strip() or buyer.email
	if not email:
		return None
	return f"{email}-{buyer.company}" if buyer.company else email


def get_buyer_lock_name(woocommerce_server: str, tax_id, account: str | None, email) -> str | None:
	"""
	The lock of a buyer's Customer, which the sync holds while it finds or makes it: by the normalised tax ID,
	else by the account in its shop, as usernames repeat across shops, else by the lower-cased email. Hashed,
	so the lock file's name holds no personal data. None when the order has none of them.
	"""
	if tax_id:
		key = "tax_id:" + normalise_tax_id(tax_id)
	elif account:
		key = f"account:{woocommerce_server}:{account}"
	elif email := cstr(email).strip().lower():
		key = "email:" + email
	else:
		return None
	return BUYER_LOCK_PREFIX + hashlib.sha256(key.encode()).hexdigest()[:32]


def get_order_data(order) -> dict:
	"""
	The order as the WooCommerce Order doctype has it, its JSON fields decoded, for the paths of the Customer
	Field Map to run on: `$.meta_data[?key=='…'].value`
	"""
	data = {df.fieldname: order.get(df.fieldname) for df in frappe.get_meta("WooCommerce Order").fields}
	data["name"] = order.get("name")
	return WooCommerceOrder.deserialize_attributes_of_type_dict_or_list(data)


def get_customers_with_tax_id(tax_id: str | None, **filters) -> list[str]:
	"""
	The Customers with this tax ID, however either of them is written, the oldest first
	"""
	key = normalise_tax_id(tax_id)
	customers = frappe.get_all(
		"Customer",
		filters={"tax_id": ["is", "set"], **filters},
		fields=["name", "tax_id"],
		order_by="creation asc",
	)
	return [row.name for row in customers if normalise_tax_id(row.tax_id) == key]


def reads_tax_id(wc_server) -> bool:
	"""
	Whether the server's Customer Field Map reads a tax ID, without which the sync never knows one
	"""
	return any(get_target_fieldname(row) == "tax_id" for row in wc_server.get("customer_field_map") or [])


def find_customer_by_tax_id(woocommerce_server: str, tax_id: str | None) -> str | None:
	"""
	The oldest enabled Customer with this tax ID, however either of them is written, one of the order's shop
	first: a tax ID names one company, in every shop and offline
	"""
	if not normalise_tax_id(tax_id):
		return None
	return get_shop_first(get_customers_with_tax_id(tax_id, disabled=0), woocommerce_server)


def find_customer_by_email(woocommerce_server: str, email: str | None) -> str | None:
	"""
	The oldest enabled Customer without a tax ID with a Contact that has this email, one of the order's shop
	first: a guest's who ordered before, in this shop or another, say, or one made by hand. A Customer with a tax
	ID is a company's, which only the tax ID finds, though its Contact has the email of the person who orders
	for it, privately too. A parcel's recipient isn't the Customer, should a person have given their Contact an
	email.
	"""
	if not email:
		return None
	contact_email = frappe.qb.DocType("Contact Email")
	contact = frappe.qb.DocType("Contact")
	link = frappe.qb.DocType("Dynamic Link")
	customer = frappe.qb.DocType("Customer")
	names = (
		frappe.qb.from_(contact_email)
		.join(contact)
		.on(contact.name == contact_email.parent)
		.join(link)
		.on((link.parenttype == "Contact") & (link.parent == contact_email.parent))
		.join(customer)
		.on((link.link_doctype == "Customer") & (customer.name == link.link_name))
		.select(customer.name)
		.where(contact_email.parenttype == "Contact")
		.where(contact_email.email_id == email)
		.where(contact.woocommerce_recipient == 0)
		.where(customer.disabled == 0)
		.where(Coalesce(customer.tax_id, "") == "")
		.orderby(customer.creation)
	).run(pluck=True)
	# A Customer with two Contacts of the email comes twice
	return get_shop_first(list(dict.fromkeys(names)), woocommerce_server)


def has_address(data: dict) -> bool:
	"""
	Whether an address of the order says where, rather than being left empty
	"""
	return any(cstr(data.get(key)).strip() for key in ("address_1", "address_2", "city", "postcode"))


def get_address_title(data: dict) -> str:
	"""
	The name an address of the order gives: its company, else its person
	"""
	person = f"{cstr(data.get('first_name')).strip()} {cstr(data.get('last_name')).strip()}".strip()
	return cstr(data.get("company")).strip() or person


def get_address_key(values) -> tuple[str, ...]:
	"""
	What an address is compared by: its lines, city, state, postcode and country regardless of case and spaces,
	and its phone however it is written (get_phone_key), read in the address's own country
	"""
	region = get_country_code(values.get("country"))
	return tuple(
		get_phone_key(values.get(fieldname), region)
		if fieldname == "phone"
		else normalise_text(values.get(fieldname))
		for fieldname in ADDRESS_KEY_FIELDS
	)


def find_address(addresses: list, values: dict) -> str | None:
	"""
	The Address among `addresses` that is the same as `values`
	"""
	key = get_address_key(values)
	return next((address.name for address in addresses if get_address_key(address) == key), None)


def get_addresses_linking_to(doctype, docname, fields=None):
	"""Return a list of Addresses containing a link to the given document."""
	return frappe.get_all(
		"Address",
		fields=fields,
		filters=[
			["Dynamic Link", "link_doctype", "=", doctype],
			["Dynamic Link", "link_name", "=", docname],
		],
	)


def get_contact_of_customer(customer_name: str, buyer) -> str | None:
	"""
	The Customer's Contact with the order's email and name, or with its phone and name when there is no email.
	A phone is compared however either was written (get_phone_key), as a Contact keeps the number it was made
	with. A parcel's recipient is never the buyer, though they may share a name and the buyer's phone.
	"""
	filters = [
		["Dynamic Link", "link_doctype", "=", "Customer"],
		["Dynamic Link", "link_name", "=", customer_name],
		["Contact", "woocommerce_recipient", "=", 0],
	]
	if buyer.email:
		filters.append(["Contact Email", "email_id", "=", buyer.email])
	person = f"{buyer.first_name} {buyer.last_name}"
	contacts = [
		row.name
		for row in frappe.get_all("Contact", filters=filters, fields=["name", "first_name", "last_name"])
		if same_name(f"{row.first_name or ''} {row.last_name or ''}", person)
	]
	if not buyer.email:
		with_phone = get_contacts_with_phone(contacts, buyer.phone, buyer.phone_region)
		contacts = [name for name in contacts if name in with_phone]
	return next(iter(contacts), None)


def get_contacts_with_phone(contacts: list[str], phone, region: str | None) -> set[str]:
	"""
	Those of `contacts` that have this phone number, however either was written (get_phone_key)
	"""
	key = get_phone_key(phone, region)
	if not (key and contacts):
		return set()
	rows = frappe.get_all(
		"Contact Phone",
		filters={"parenttype": "Contact", "parent": ["in", contacts]},
		fields=["parent", "phone"],
	)
	return {row.parent for row in rows if get_phone_key(row.phone, region) == key}


def get_recipient_contact(customer_name: str, recipient, address: str) -> str | None:
	"""
	The Customer's Contact of a parcel's recipient with their name at the Address, made for an earlier order
	shipped to them there. The Address is the same one when its lines and phone are.
	"""
	person = f"{recipient.first_name} {recipient.last_name}"
	contacts = frappe.get_all(
		"Contact",
		filters=[
			["Dynamic Link", "link_doctype", "=", "Customer"],
			["Dynamic Link", "link_name", "=", customer_name],
			["Contact", "woocommerce_recipient", "=", 1],
			["Contact", "address", "=", address],
		],
		fields=["name", "first_name", "last_name"],
		order_by="creation asc",
	)
	return next(
		(row.name for row in contacts if same_name(f"{row.first_name or ''} {row.last_name or ''}", person)),
		None,
	)


def create_contact(person, address: str, customer: Customer, is_primary_contact=False, **values) -> str:
	"""
	A Contact of the Customer for a person of the order, the buyer or a parcel's recipient, at their Address,
	with `values` of the Contact's fields
	"""
	contact: Contact = frappe.new_doc("Contact")  # type: ignore
	contact.first_name = person.first_name
	contact.last_name = person.last_name
	# Frappe takes a primary Contact's mark from the Customer's others
	contact.is_primary_contact = cint(is_primary_contact)
	contact.address = address
	contact.update(values)

	if person.phone:
		contact.add_phone(person.phone, is_primary_mobile_no=1, is_primary_phone=1)

	if person.email:
		contact.add_email(person.email, is_primary=1)

	contact.append("links", {"link_doctype": "Customer", "link_name": customer.name})

	contact.flags.ignore_mandatory = True
	contact.insert()
	return contact.name


def get_contact_fields(contact: str) -> dict:
	"""
	A Contact on a Sales Order, as ERPNext fills it in
	"""
	return (
		frappe.db.get_value(
			"Contact",
			contact,
			[
				"name as contact_person",
				"full_name as contact_display",
				"email_id as contact_email",
				"mobile_no as contact_mobile",
				"phone as contact_phone",
			],
			as_dict=True,
		)
		or {}
	)


class SalesOrderCustomerMixin:
	"""
	The Customer of a new Sales Order, and the Address and Contact of its order, which the Sales Order links
	"""

	woocommerce_order: WooCommerceOrder
	customer: WooCustomer
	# What a person should check about the Customer the order went to, flagged on its Sales Order
	customer_issues: list[str]
	# The phone numbers of the order that ERPNext can't take, which its Address and Contact are made without
	phone_issues: list[str]
	# The tax ID the order was placed with, which its Sales Order keeps (woocommerce_tax_id)
	order_tax_id: str
	billing_address: str | None
	shipping_address: str | None
	contact: str | None
	# The Contact of the person the order is shipped to, when that isn't the buyer
	recipient_contact: str | None
	# Takes a lock until the sync of the order is done (SynchroniseSalesOrder.hold_lock)
	hold_lock: Callable[[str], None]
	get_wc_server: Callable[[], WooCommerceServer]

	def create_or_link_customer_and_address(self) -> str | None:
		"""
		Find or make the Customer of the order, and its Address and Contact, which set_customer_in_sales_order
		puts on the Sales Order:
		- the one with the order's tax ID, which says which company it is
		- else a registered customer's, by the row of their account in the order's shop, as usernames repeat
		  across shops; or, for an account no row names, a guest's order or one the shop's staff placed for
		  someone, the one with the order's email
		- else a new one
		The tax ID and the email find any Customer, of another shop or made by hand, those of the order's shop
		first. The account and the email never find a Customer with a tax ID, which is a company's, so an order
		without one never goes to a company. An order with a tax ID is never put on the Customer of its account or
		email, which would take the tax ID along with the orders placed without it before: without the Customer of
		its tax ID it gets a new one, known in the shop by its tax ID, so the account's later orders without one
		still go to the person's Customer. What the buyer typed in the tax ID's field that isn't a tax ID
		(clean_tax_id) makes the order a private purchase, flagged.
		A Customer that is found keeps its name and details, its tax ID always, and only gets what it lacks, the
		row of the shop or the account among them. Its Sales Order is flagged when it bears another name than the
		order, as the order may be someone else's, and it then gets nothing.
		"""
		self.customer_issues = []
		self.phone_issues = []
		self.recipient_contact = None
		self.order_tax_id = ""
		if not self.woocommerce_order:
			return None

		order = self.woocommerce_order
		billing = get_address_data(order, "billing")
		shipping = get_address_data(order, "shipping")
		values, typed_tax_id = self.get_customer_values()
		buyer = get_buyer(billing, values.get("tax_id"), self.get_phone_region(billing.get("country")))
		self.order_tax_id = buyer.tax_id
		if is_refused_tax_id(typed_tax_id):
			self.customer_issues.append(get_tax_id_issue(typed_tax_id))

		identifier, avatar_url = None, None
		if cint(order.customer_id) > 0:
			# None when the shop no longer has the account
			account = self.get_customer_account()
			# The shop's staff place orders for other people, so such an order is the buyer's, as a guest's is
			if not (account and account.get("role") in STAFF_ROLES):
				identifier = get_account_identifier(account, buyer)
				if not identifier:
					frappe.log_error(
						"WooCommerce Error",
						f"Email is required to create or link a customer. \n\nCustomer Data: {account or billing}",
					)
					return None
				avatar_url = (account or {}).get("avatar_url")

		server = order.woocommerce_server
		# Two orders of a new buyer synced at once would each find no Customer and make one
		if lock_name := get_buyer_lock_name(server, buyer.tax_id, identifier, buyer.email):
			self.hold_lock(lock_name)

		# An account no row names, whose Customer is found by email and then gets the account's row
		account_by_email = False
		if buyer.tax_id:
			# An order with a tax ID is a company's, and goes to the Customer with it or to a new one. Never to
			# the Customer of its account or email, though it may bear the company's name (a sole trader's, or a
			# company's that ordered without its tax ID before): its orders without a tax ID would be the
			# company's. The company's Customer is known in the shop by its tax ID, never by the account, whose
			# identifier and picture are the person's: the account's orders without one go to the person's.
			name = find_customer_by_tax_id(server, buyer.tax_id)
			identifier, avatar_url = TAX_ID_PREFIX + normalise_tax_id(buyer.tax_id), None
		else:
			name = find_customer_by_account(server, identifier) if identifier else None
			if not name:
				# An account no row names takes the email's lock too, as a guest's order of the email, or an
				# account's of another shop, may make the Customer meanwhile. Always after the account's, so the
				# locks are taken in one order.
				if identifier and (email_lock := get_buyer_lock_name(server, "", None, buyer.email)):
					self.hold_lock(email_lock)
				name = find_customer_by_email(server, buyer.email)
				account_by_email = bool(name and identifier)
		found_by_tax_id = bool(name and buyer.tax_id)

		updates, rows = {}, []
		if name:
			self.customer = frappe.get_doc("Customer", name)  # type: ignore
			# The tax ID says which company it is, there is nothing to check
			if not found_by_tax_id and not same_name(self.customer.customer_name, buyer.name):
				self.customer_issues.append(
					_("Placed as {0}, but its Customer is {1}: check who bought it before invoicing").format(
						buyer.name, self.customer.customer_name
					)
				)
			# What the Customer lacks, from an order that is surely its own
			else:
				# Never a tax ID: the Customer found by its tax ID has it, and one found otherwise is a person's,
				# whose orders were placed without one
				updates = {
					fieldname: value
					for fieldname, value in values.items()
					if fieldname != "tax_id" and value not in (None, "") and not self.customer.get(fieldname)
				}
				rows = self.get_missing_rows(buyer, identifier if account_by_email else None)
		else:
			self.customer = self.create_customer(
				buyer, values, identifier or f"{GUEST_PREFIX}{order.woocommerce_id}", avatar_url
			)

		self.note_refused_phones(billing, shipping)
		self.set_order_addresses(billing, shipping)
		self.set_order_contact(buyer)
		self.set_recipient_contact(buyer, shipping)
		if not self.customer.customer_primary_address:
			updates["customer_primary_address"] = self.billing_address
		if self.contact and not self.customer.customer_primary_contact:
			updates["customer_primary_contact"] = self.contact
		if updates or rows:
			self.update_customer(updates, rows)
		if buyer.tax_id:
			self.customer_issues += self.check_registry(buyer, billing)

		return self.customer.name

	def check_registry(self, buyer, billing: dict) -> list[str]:
		"""
		What to flag on the Sales Order of a company's order, by the registries (get_registry_issues)
		"""
		return get_registry_issues(buyer.tax_id, buyer, billing)

	def get_missing_rows(self, buyer, account: str | None) -> list[dict]:
		"""
		The row a Customer the order found lacks, from an order that is surely its own: the account's, when an
		order without a tax ID found it by email for an account no row names, so the account's next order finds
		it by the row. Else the shop's, for a Customer of other shops or made by hand, after how the shop's order
		found it: by its tax ID, or by email, as a guest's. A company's Customer, which an order with a tax ID
		finds or gives the tax ID to, never gets the account's row: a person who also buys for their firm would
		have their own orders go to the firm.
		"""
		order = self.woocommerce_order
		server = order.woocommerce_server
		if account:
			identifier = account
		elif any(row.woocommerce_server == server for row in self.customer.get(SHOP_ROWS_FIELD) or []):
			return []
		elif buyer.tax_id:
			identifier = TAX_ID_PREFIX + normalise_tax_id(buyer.tax_id)
		else:
			identifier = f"{GUEST_PREFIX}{order.woocommerce_id}"
		return [{"woocommerce_server": server, "woocommerce_identifier": identifier}]

	def get_customer_values(self) -> tuple[dict, str]:
		"""
		What the Customer Field Map takes from the order (get_customer_field_values), with its tax ID as it is
		kept (clean_tax_id), or without one when the buyer typed something else in its field, and the tax ID as
		the buyer typed it
		"""
		values = self.get_customer_field_values()
		typed = cstr(values.pop("tax_id", None)).strip()
		if tax_id := clean_tax_id(typed):
			values["tax_id"] = tax_id
		return values, typed

	def get_tax_id_change(self, sales_order) -> str | None:
		"""
		What to flag on the Sales Order of an order seen before, when the tax ID the order gives now isn't the one
		its Sales Order was made with (woocommerce_tax_id), unless the pull can follow the change
		(customer_tax_id.follow_tax_id_change). None when it is the same, or when the server's Customer Field Map
		reads no tax ID, as then the sync never knew it. A tax ID the buyer typed that isn't one (clean_tax_id) is
		flagged as when the Sales Order was made.
		"""
		if not reads_tax_id(self.get_wc_server()):
			return None
		values, typed = self.get_customer_values()
		tax_id = cstr(values.get("tax_id"))
		made_with = cstr(sales_order.get("woocommerce_tax_id")).strip()
		# As it was typed for a company outside the EU, which no order's valid one matches (tax_id_key)
		if normalise_tax_id(tax_id) != normalise_tax_id(clean_tax_id(made_with)):
			return _(
				"The order's tax ID is now {0}, but the Sales Order was made with {1} for Customer {2}: check who"
				" to invoice, and make the Sales Order again for the right Customer if need be"
			).format(tax_id or typed or _("none"), made_with or _("none"), sales_order.customer)
		if is_refused_tax_id(typed):
			return get_tax_id_issue(typed)
		return None

	def get_customer_field_values(self) -> dict:
		"""
		What the server's Customer Field Map takes from the order, by Customer field: a tax ID that a plugin
		keeps in the order's meta data, say
		"""
		order = self.woocommerce_order
		field_map = self.get_wc_server().get("customer_field_map") or []
		if not field_map:
			return {}
		return get_mapped_values(field_map, get_order_data(order), frappe.get_meta("Customer"), order.name)

	def get_customer_account(self) -> dict | None:
		"""
		The account of the order's customer in the shop. Its username identifies their Customer, and its role
		tells the shop's staff, who order for other people. None when the shop no longer has it.
		"""
		order = self.woocommerce_order
		endpoint = f"customers/{cint(order.customer_id)}"
		response = order.current_wc_api.get(endpoint, params={"_fields": "email,username,avatar_url,role"})
		if response.status_code == 404:
			return None
		if response.status_code != 200:
			log_and_raise_error(error_text=f"Could not read {endpoint}", response=response)
		return response.json()

	def create_customer(self, buyer, values: dict, identifier: str, avatar_url: str | None) -> WooCustomer:
		"""
		A Customer for the order, named and typed as the order gives the buyer, with what the Customer Field Map
		takes from it, and the row of its shop and identifier
		"""
		customer: WooCustomer = frappe.new_doc("Customer")  # type: ignore
		customer.update(values)
		customer.append(
			SHOP_ROWS_FIELD,
			{
				"woocommerce_server": self.woocommerce_order.woocommerce_server,
				"woocommerce_identifier": identifier,
			},
		)
		customer.customer_name = buyer.name
		# A company has a tax ID: a company name alone makes none
		customer.customer_type = "Company" if buyer.tax_id else "Individual"
		if buyer.tax_id:
			company = look_up_company(buyer.tax_id) or {}
			if territory := get_territory(company.get("territory")):
				customer.territory = territory
		if avatar_url:
			customer.image = avatar_url
		customer.flags.ignore_mandatory = True
		customer.insert()
		return customer

	def update_customer(self, updates: dict, rows: list[dict]) -> None:
		"""
		Give the Customer what it lacks: values of its fields, and rows of its shops. The rows go through its save,
		which changes its `modified`, so a form opened before can't save over them. One that can't be saved is
		logged and left as it was, as the order is still worth its Sales Order.
		"""
		customer = self.customer
		# The Addresses and Contact made for it may have changed it in the database
		customer.reload()
		customer.update(updates)
		for row in rows:
			customer.append(SHOP_ROWS_FIELD, row)
		customer.flags.ignore_mandatory = True
		savepoint = "woocommerce_customer"
		frappe.db.savepoint(savepoint)
		try:
			customer.save()
		except Exception as error:
			if is_transient_error(error):
				raise
			frappe.db.rollback(save_point=savepoint)
			error_message = f"{frappe.get_traceback()}\n\nCustomer Data{customer.as_dict()!s}"
			frappe.log_error("WooCommerce Error", error_message)

	def set_order_addresses(self, billing: dict, shipping: dict) -> None:
		"""
		The Customer's Addresses of the order's billing and shipping address: one it has with the same lines,
		city, state, postcode, country and phone, else a new one. The sync never changes an Address again, so
		the documents of the Customer's other orders keep the address they were made with. A shipping address
		the order leaves empty is the billing one, and one without a phone has the billing phone. A Customer's
		first Addresses are its primary ones.
		"""
		addresses = [
			address
			for address in get_addresses_linking_to(
				"Customer",
				self.customer.name,
				fields=["name", "disabled", "is_primary_address", "is_shipping_address", *ADDRESS_KEY_FIELDS],
			)
			if not address.disabled
		]
		needs_primary = not any(address.is_primary_address for address in addresses)
		needs_shipping = not any(address.is_shipping_address for address in addresses)

		billing_values = self.get_address_values(billing)
		shipping_values = billing_values
		if has_address(shipping):
			shipping_values = self.get_address_values(shipping)
			# Without a phone of its own, it is reached at the billing one's
			shipping_values["phone"] = shipping_values["phone"] or billing_values["phone"]
		same = get_address_key(shipping_values) == get_address_key(billing_values)

		self.billing_address = find_address(addresses, billing_values) or self.create_address(
			billing_values,
			"Billing",
			is_primary_address=needs_primary,
			is_shipping_address=needs_shipping and same,
		)
		if same:
			self.shipping_address = self.billing_address
		else:
			self.shipping_address = find_address(addresses, shipping_values) or self.create_address(
				shipping_values, "Shipping", is_shipping_address=needs_shipping
			)

	def note_refused_phones(self, billing: dict, shipping: dict) -> None:
		"""
		Note the phone numbers that ERPNext can't take even cleaned (clean_phone), which the Address and Contact
		are made without, as they were typed, so a person can add them. A shipping address the order leaves empty
		has no phone of its own to note.
		"""
		if is_refused_phone(billing.get("phone")):
			self.phone_issues.append(
				_(
					"The billing phone {0} isn't a number ERPNext takes, so it was left out of the Address and Contact"
				).format(cstr(billing.get("phone")).strip())
			)
		if has_address(shipping) and is_refused_phone(shipping.get("phone")):
			self.phone_issues.append(
				_(
					"The shipping phone {0} isn't a number ERPNext takes, so it was left out of the shipping Address"
				).format(cstr(shipping.get("phone")).strip())
			)

	def get_address_values(self, data: dict) -> dict:
		"""
		An address of the order as the fields of an Address, titled with the name it gives. Its phone has its
		country code, read in the address's country (international_phone), and is left out when ERPNext can't take
		it.
		"""
		country = self.get_country(data.get("country"))
		return {
			"address_title": get_address_title(data) or self.customer.customer_name,
			"address_line1": data.get("address_1"),
			"address_line2": data.get("address_2"),
			"city": data.get("city"),
			"state": data.get("state"),
			"pincode": data.get("postcode"),
			"country": country,
			"phone": international_phone(data.get("phone"), get_country_code(country)),
		}

	def create_address(
		self,
		values: dict,
		address_type: Literal["Billing", "Shipping"],
		is_primary_address=False,
		is_shipping_address=False,
	) -> str:
		address: Address = frappe.new_doc("Address")  # type: ignore
		address.update(values)
		address.address_type = address_type
		address.is_primary_address = cint(is_primary_address)
		address.is_shipping_address = cint(is_shipping_address)
		address.append("links", {"link_doctype": "Customer", "link_name": self.customer.name})
		address.flags.ignore_mandatory = True
		address.insert()
		return address.name

	def get_country(self, code: str | None) -> str | None:
		"""
		The Country of a WooCommerce country code, else the country of the server's company
		"""
		if code and (country := frappe.db.get_value("Country", {"code": code.lower()})):
			return country  # type: ignore
		company = frappe.get_cached_value(
			"WooCommerce Server", self.woocommerce_order.woocommerce_server, "company"
		)
		return frappe.get_cached_value("Company", company, "country") if company else None

	def get_phone_region(self, code: str | None) -> str | None:
		"""
		The country a phone number of an address of the order is read in, as phonenumbers names it: the
		address's, else that of the server's company, as get_country falls back
		"""
		return get_country_code(self.get_country(code))

	def set_order_contact(self, buyer) -> None:
		"""
		The Customer's Contact with the order's email and name (its phone and name, without an email), else a
		new one. An order with neither email nor phone has none.
		"""
		self.contact = None
		if not (buyer.email or buyer.phone):
			return
		self.contact = get_contact_of_customer(self.customer.name, buyer) or create_contact(
			buyer,
			self.billing_address,
			self.customer,
			is_primary_contact=not self.customer.customer_primary_contact,
		)

	def set_recipient_contact(self, buyer, shipping: dict) -> None:
		"""
		A Contact for the person the order is shipped to, when its shipping address names someone other than
		the buyer, a gift's recipient say, at another Address than the billing one: flagged Parcel Recipient
		(`woocommerce_recipient`), at the shipping Address (`Contact.address`), with the shipping first and last
		name and company, and this order's shipping phone, none when the shop has none. It has no email, as
		WooCommerce's shipping address has none, so the carrier's notices go to the buyer. The Sales Order names
		it (`woocommerce_recipient_contact`), and ERPNext's mapper carries it to the Delivery Note, which a
		shipping service reads for the parcel's label, falling back to the buyer's phone itself. Nothing looks a
		recipient up by Address, so a later order to the Address without a recipient names none.

		The Customer's Contact of the recipient at that Address is taken again, with its phone set to this
		order's (or none), else one is made. It is never the primary Contact. A recipient at the billing Address
		(same lines and phone, only the name differs) gets none, as a Contact there would read as the buyer's.
		The Sales Order keeps the buyer's Contact, as it is the buyer's.
		"""
		self.recipient_contact = None
		if not has_address(shipping) or self.shipping_address == self.billing_address:
			return
		recipient = get_recipient(shipping, self.get_phone_region(shipping.get("country")))
		person = f"{recipient.first_name} {recipient.last_name}"
		if not person.strip() or same_name(person, f"{buyer.first_name} {buyer.last_name}"):
			return
		if existing := get_recipient_contact(self.customer.name, recipient, self.shipping_address):
			set_contact_phone(existing, recipient.phone)
			self.recipient_contact = existing
			return
		self.recipient_contact = create_contact(
			recipient,
			self.shipping_address,
			self.customer,
			company_name=recipient.company or None,
			woocommerce_recipient=1,
		)

	def set_customer_in_sales_order(self, sales_order: SyncedOrder) -> None:
		"""
		The Customer of a new Sales Order, with the Address and Contact of its order. ERPNext would otherwise
		give it the Customer's defaults, which can be another order's.
		"""
		sales_order.customer = self.customer.name
		# Empty when the order has none: then its Customer has none either
		sales_order.woocommerce_tax_id = self.order_tax_id
		# What a pull of a later change of the order's tax ID compares with
		sales_order.woocommerce_tax_id_followed = tax_id_key(self.order_tax_id)
		sales_order.customer_address = self.billing_address
		sales_order.shipping_address_name = self.shipping_address
		sales_order.woocommerce_recipient_contact = self.recipient_contact
		if self.contact:
			sales_order.update(get_contact_fields(self.contact))
