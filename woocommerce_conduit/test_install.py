from unittest.mock import patch

import frappe
from frappe.tests import IntegrationTestCase

from woocommerce_conduit.install import SETTINGS, set_settings_defaults


# What is stored is mocked, and so is the write, which would change the site's own Settings
class TestSettingsDefaults(IntegrationTestCase):
	def set_defaults(self, stored: dict):
		"""
		Give the Settings their defaults with `stored` in tabSingles, and return what was written
		"""
		with (
			patch.object(
				frappe.db, "get_singles_dict", return_value=frappe._dict(stored)
			) as get_singles_dict,
			patch.object(frappe.db, "set_single_value") as set_single_value,
		):
			set_settings_defaults()
		get_singles_dict.assert_called_once_with(SETTINGS)
		if not set_single_value.called:
			return None
		set_single_value.assert_called_once()
		self.assertEqual(set_single_value.call_args.args[0], SETTINGS)
		# Not a change anyone made
		self.assertEqual(set_single_value.call_args.kwargs, {"update_modified": False})
		return set_single_value.call_args.args[1]

	def defaults(self, *leave_out: str) -> dict[str, str]:
		return {
			df.fieldname: df.default
			for df in frappe.get_meta(SETTINGS).fields
			if df.default and df.fieldname not in leave_out
		}

	def test_a_site_with_nothing_stored_gets_every_default(self):
		written = self.set_defaults({})

		self.assertEqual(written, self.defaults())
		# Those the product list and the Duplicate Customers report read
		self.assertEqual((written["variation_batch_size"], written["max_variations"]), ("20", "100"))
		self.assertIn("gmail.com", written["ignore_email_domains"])
		# A field without a default isn't stored
		self.assertNotIn("minimum_creation_date", written)

	def test_a_stored_cursor_is_left_alone_and_the_other_fields_get_their_defaults(self):
		# The hourly order sync stored it before anyone saved the Settings
		written = self.set_defaults({"wc_last_sync_date_orders": "2026-11-05 10:00:00"})

		self.assertEqual(written, self.defaults())
		self.assertNotIn("wc_last_sync_date_orders", written)

	def test_a_field_stored_empty_is_kept(self):
		# A person emptied it, and the Settings' save stored it so
		for empty in ("", None):
			with self.subTest(empty=empty):
				written = self.set_defaults(
					{"wc_last_sync_date_orders": "2026-11-05 10:00:00", "ignore_email_domains": empty}
				)
				self.assertEqual(written, self.defaults("ignore_email_domains"))

	def test_nothing_is_written_when_every_field_is_stored(self):
		stored = {df.fieldname: df.default or "" for df in frappe.get_meta(SETTINGS).fields}
		self.assertIsNone(self.set_defaults(stored))
