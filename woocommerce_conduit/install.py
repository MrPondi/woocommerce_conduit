import frappe
from frappe.custom.doctype.custom_field.custom_field import create_custom_fields
from frappe.custom.doctype.property_setter.property_setter import make_property_setter

from woocommerce_conduit.company_registry import EU_TERRITORY
from woocommerce_conduit.custom_fields import get_custom_fields
from woocommerce_conduit.unique_order_index import ensure_unique_order_index

SETTINGS = "WooCommerce Settings"


def set_up():
	"""
	What the app adds to a site, on install and brought up to date after every migrate
	"""
	# Only the fields that differ are saved
	create_custom_fields(get_custom_fields())
	set_settings_defaults()
	set_up_companies()
	# On the Sales Order's custom fields, so after them
	ensure_unique_order_index()


def set_up_companies() -> None:
	"""
	A new Customer is an Individual: ERPNext makes it a Company, which needs a tax ID (company_customer.py), so
	the form asks for it, Quick Entry too. And the Territory of the companies of the other EU states.
	"""
	make_property_setter(
		"Customer", "customer_type", "default", "Individual", "Data", validate_fields_for_doctype=False
	)
	# Frappe checks it in the form only, not on the server
	for prop, value, property_type in (
		("mandatory_depends_on", "eval:doc.customer_type != 'Individual'", "Data"),
		("allow_in_quick_entry", "1", "Check"),
	):
		make_property_setter(
			"Customer", "tax_id", prop, value, property_type, validate_fields_for_doctype=False
		)
	root = frappe.db.get_value("Territory", {"is_group": 1, "parent_territory": ["is", "not set"]})
	if root and not frappe.db.exists("Territory", EU_TERRITORY):
		frappe.get_doc(
			{"doctype": "Territory", "territory_name": EU_TERRITORY, "parent_territory": root}
		).insert(ignore_permissions=True)


def set_settings_defaults() -> None:
	"""
	Store the default of each field of WooCommerce Settings that has nothing stored. Frappe gives a Single its
	defaults only while nothing of it is stored (`Document.load_from_db`), and the hourly order sync stores its
	cursor before anyone saves the Settings. That also gives a field added later its default.

	A field a person emptied keeps its empty value: the Settings' save stores every field, empty ones included,
	so it isn't filled in again.
	"""
	stored = frappe.db.get_singles_dict(SETTINGS)
	defaults = {
		df.fieldname: df.default
		for df in frappe.get_meta(SETTINGS).fields
		if df.default and not df.is_virtual and df.fieldname not in stored
	}
	if defaults:
		frappe.db.set_single_value(SETTINGS, defaults, update_modified=False)
