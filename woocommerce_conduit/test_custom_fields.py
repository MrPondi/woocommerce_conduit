from unittest.mock import MagicMock, patch

import frappe
from frappe.model.mapper import map_doc
from frappe.tests import IntegrationTestCase

from woocommerce_conduit.custom_fields import get_custom_fields, get_customer_form_top


# Only reads: making a field commits (updatedb), so a test that made one would leave it on the site
class TestCustomFields(IntegrationTestCase):
	def test_the_site_has_the_fields_as_defined(self):
		for doctype, fields in get_custom_fields().items():
			for df in fields:
				with self.subTest(doctype=doctype, fieldname=df["fieldname"]):
					field = frappe.db.get_value(
						"Custom Field",
						{"dt": doctype, "fieldname": df["fieldname"]},
						["is_system_generated", *df],
						as_dict=True,
					)
					self.assertIsNotNone(field)
					self.assertEqual(field.pop("is_system_generated"), 1)
					self.assertEqual(field, df)

	def test_the_customer_form_starts_with_its_possible_duplicates_then_its_shops(self):
		# Above ERPNext's first section, the duplicates in a section of their own, so they take the whole width
		fields = frappe.get_meta("Customer").fields
		fieldnames = [df.fieldname for df in fields]
		first = fieldnames.index("woocommerce_duplicates_section")
		self.assertEqual(
			fieldnames[first : first + 4],
			[
				"woocommerce_duplicates_section",
				"woocommerce_duplicates",
				"woocommerce_section",
				"woocommerce_servers",
			],
		)
		# At the top of a tab, the form's or ERPNext's, right above ERPNext's first section: a tab right after them
		# would leave them a tab of their own
		self.assertTrue(first == 0 or fields[first - 1].fieldtype == "Tab Break")
		self.assertEqual(fields[first + 4].fieldname, "basic_info")

	def test_the_customer_sections_open_the_details_tab_where_erpnext_has_one(self):
		with patch("frappe.get_meta", return_value=MagicMock(has_field=lambda fieldname: True)):
			self.assertEqual(get_customer_form_top(), {"insert_after": "details_tab"})
		with patch("frappe.get_meta", return_value=MagicMock(has_field=lambda fieldname: False)):
			self.assertEqual(get_customer_form_top(), {})

	def test_a_duplicate_sales_order_is_not_the_shops_order_and_an_amendment_is(self):
		# In memory. The copy the form's Duplicate and Auto Repeat make leaves out the no-copy fields, Amend's
		# keeps them (`from_amend`, and `frappe.copy_doc` in amend_sales_order).
		values = {
			"woocommerce_server": "shop.example.com",
			"woocommerce_id": "7",
			"woocommerce_status": "processing",
			"woocommerce_payment_method": "Card",
			"woocommerce_payment_method_id": "stripe",
			"woocommerce_customer_note": "Leave it at the door",
			"woocommerce_sync_issue": "Totals differ",
			"woocommerce_sync_issue_checked_by": "Administrator",
			"woocommerce_sync_issue_checked_on": "2026-11-04 11:00:00",
			"woocommerce_last_sync_hash": "2026-11-04 10:00:00",
		}
		sales_order = frappe.new_doc("Sales Order")
		sales_order.update(values)

		duplicate = frappe.copy_doc(sales_order, ignore_no_copy=False)
		self.assertEqual({field: duplicate.get(field) for field in values}, dict.fromkeys(values))
		amendment = frappe.copy_doc(sales_order)
		self.assertEqual({field: amendment.get(field) for field in values}, values)

	def test_the_delivery_note_takes_the_parcel_recipient_of_its_sales_order(self):
		# ERPNext's mapper (make_delivery_note) copies a field of the same name unless it is no-copy
		sales_order = frappe.new_doc("Sales Order")
		sales_order.woocommerce_recipient_contact = "Bob Nowak-Ann Smith"
		delivery_note = frappe.new_doc("Delivery Note")

		map_doc(sales_order, delivery_note, {"doctype": "Delivery Note"})

		self.assertEqual(delivery_note.woocommerce_recipient_contact, "Bob Nowak-Ann Smith")

	def test_each_field_follows_a_field_of_its_doctype(self):
		# Frappe puts a field whose insert_after it doesn't find at the end of the form, such as after a rename
		for doctype, fields in get_custom_fields().items():
			meta = frappe.get_meta(doctype)
			for df in fields:
				if df.get("insert_after"):
					with self.subTest(doctype=doctype, fieldname=df["fieldname"]):
						self.assertTrue(meta.has_field(df["insert_after"]))
