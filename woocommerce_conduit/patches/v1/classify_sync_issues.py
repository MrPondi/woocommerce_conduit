import frappe
from frappe.custom.doctype.custom_field.custom_field import create_custom_fields

from woocommerce_conduit.custom_fields import get_custom_fields


def execute():
	"""
	Read every Sales Order flagged before the flags had a kind, and not marked dealt with, as holding its invoice
	(woocommerce_finance_issue), as every flag did then. Their text isn't parsed: a person who marks the flag
	dealt with lets the invoice go. One marked dealt with already holds nothing.
	"""
	# The custom fields are brought up to date after the patches
	create_custom_fields(get_custom_fields())

	frappe.db.set_value(
		"Sales Order",
		{
			"woocommerce_sync_issue": ["is", "set"],
			"woocommerce_sync_issue_checked_on": ["is", "not set"],
		},
		"woocommerce_finance_issue",
		1,
		update_modified=False,
	)
