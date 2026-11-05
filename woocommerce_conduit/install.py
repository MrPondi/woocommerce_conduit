import frappe
from frappe.custom.doctype.custom_field.custom_field import create_custom_fields

from woocommerce_conduit.custom_fields import get_custom_fields

SETTINGS = "WooCommerce Settings"


def after_install():
	create_custom_fields(get_custom_fields())
	set_settings_defaults()


def after_migrate():
	# A field changed in custom_fields.py is updated on every site. Only the fields that differ are saved.
	create_custom_fields(get_custom_fields())
	set_settings_defaults()


def set_settings_defaults() -> None:
	"""
	Store the default of each field of WooCommerce Settings that has nothing stored. Frappe gives a Single its
	defaults only while nothing of it is stored (`Document.load_from_db`), and the hourly order sync stores its
	cursor before anyone saves the Settings. That also gives a field added later its default, without a patch.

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
