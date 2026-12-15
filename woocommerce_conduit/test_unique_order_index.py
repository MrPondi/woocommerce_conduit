from unittest.mock import patch

import frappe
from frappe import _dict
from frappe.tests import IntegrationTestCase

from woocommerce_conduit import unique_order_index
from woocommerce_conduit.unique_order_index import (
	COLUMN,
	ensure_unique_order_index,
	find_duplicates,
	get_duplicates_message,
	has_index,
	validate_one_sales_order_per_order,
)

SERVER = "one.example.com"


class TestUniqueOrderIndex(IntegrationTestCase):
	"""
	The database keeps one Sales Order that isn't cancelled per WooCommerce order. Written with SQL, as the
	index holds whatever writes the table.
	"""

	def setUp(self):
		frappe.db.savepoint("unique_order_index")

	def tearDown(self):
		frappe.db.rollback(save_point="unique_order_index")

	def insert(self, name, docstatus=1, server=SERVER, order_id="12"):
		frappe.db.sql(
			"insert into `tabSales Order` (name, docstatus, woocommerce_server, woocommerce_id)"
			" values (%s, %s, %s, %s)",
			(name, docstatus, server, order_id),
		)

	def assert_refused(self, name, **values):
		try:
			self.insert(name, **values)
		except Exception as error:
			self.assertTrue(frappe.db.is_unique_key_violation(error), error)
		else:
			self.fail(f"{name} was taken")

	def test_the_site_has_the_index(self):
		self.assertTrue(has_index())
		self.assertTrue(frappe.db.has_column("Sales Order", COLUMN))

	def test_an_order_has_one_sales_order_that_is_not_cancelled(self):
		self.insert("_T-SO-1")
		self.assert_refused("_T-SO-2")
		# A draft is one too
		self.assert_refused("_T-SO-3", docstatus=0)

	def test_a_cancelled_one_makes_way_for_its_amendment(self):
		self.insert("_T-SO-1")
		frappe.db.sql("update `tabSales Order` set docstatus = 2 where name = '_T-SO-1'")
		self.insert("_T-SO-1-1", docstatus=0)
		frappe.db.sql("update `tabSales Order` set docstatus = 1 where name = '_T-SO-1-1'")
		# Cancelled ones never clash
		self.insert("_T-SO-0", docstatus=2)
		self.assertEqual(
			frappe.db.get_value("Sales Order", "_T-SO-1-1", COLUMN),
			f"{SERVER}~12",
			"the key of the amendment",
		)
		self.assertIsNone(frappe.db.get_value("Sales Order", "_T-SO-1", COLUMN))

	def test_other_orders_shops_and_sales_orders_of_no_order_do_not_clash(self):
		self.insert("_T-SO-1")
		self.insert("_T-SO-2", order_id="13")
		self.insert("_T-SO-3", server="two.example.com")
		for name in ("_T-SO-4", "_T-SO-5"):
			self.insert(name, server=None, order_id=None)
			self.insert(f"{name}-empty", server="", order_id="")

	def test_the_frappe_document_never_writes_the_column(self):
		self.assertNotIn(COLUMN, frappe.get_meta("Sales Order").get_valid_columns())

	def test_a_site_with_the_index_is_left_as_it_is(self):
		with patch.object(frappe.db, "sql_ddl") as sql_ddl:
			ensure_unique_order_index()
		sql_ddl.assert_not_called()

	def test_duplicates_stop_the_migrate_and_are_named(self):
		duplicates = [
			_dict(woocommerce_server=SERVER, woocommerce_id="12", sales_orders="SO-1, SO-2"),
			_dict(woocommerce_server="two.example.com", woocommerce_id="7", sales_orders="SO-3, SO-4"),
		]
		with (
			patch.object(unique_order_index, "has_index", return_value=False),
			patch.object(unique_order_index, "find_duplicates", return_value=duplicates),
			patch.object(frappe.db, "sql_ddl") as sql_ddl,
			self.assertRaises(frappe.ValidationError) as refused,
		):
			ensure_unique_order_index()
		sql_ddl.assert_not_called()
		message = str(refused.exception)
		self.assertIn(f"order 12 of {SERVER}: SO-1, SO-2", message)
		self.assertIn("order 7 of two.example.com: SO-3, SO-4", message)

	def test_many_duplicates_are_counted(self):
		duplicates = [
			_dict(woocommerce_server=SERVER, woocommerce_id=str(i), sales_orders=f"A-{i}, B-{i}")
			for i in range(25)
		]
		message = get_duplicates_message(duplicates)
		self.assertIn("order 19 of", message)
		self.assertNotIn("order 20 of", message)
		self.assertIn("and 5 more", message)

	def test_cancelled_ones_are_no_duplicates(self):
		self.insert("_T-SO-1", docstatus=2)
		self.insert("_T-SO-2", docstatus=2)
		self.insert("_T-SO-3")
		self.assertEqual(find_duplicates(), [])

	def test_a_person_is_told_which_sales_order_the_order_has(self):
		self.insert("_T-SO-1")
		# Amended while the order has another, say
		sales_order = frappe._dict(
			name="_T-SO-0-1", docstatus=0, woocommerce_server=SERVER, woocommerce_id="12"
		)
		with self.assertRaises(frappe.UniqueValidationError) as refused:
			validate_one_sales_order_per_order(sales_order)
		self.assertIn("_T-SO-1", str(refused.exception))
		self.assertIn(f"WooCommerce order 12 of {SERVER}", str(refused.exception))

	def test_its_own_sales_order_cancelled_ones_and_other_orders_pass(self):
		self.insert("_T-SO-1")
		self.insert("_T-SO-0", docstatus=2)
		for values in (
			# Itself, saved again
			{"name": "_T-SO-1"},
			# Cancelled itself
			{"name": "_T-SO-2", "docstatus": 2},
			{"name": "_T-SO-2", "woocommerce_id": "13"},
			{"name": "_T-SO-2", "woocommerce_server": "two.example.com"},
			{"name": "_T-SO-2", "woocommerce_server": None, "woocommerce_id": None},
		):
			with self.subTest(values):
				validate_one_sales_order_per_order(
					frappe._dict(
						{"docstatus": 1, "woocommerce_server": SERVER, "woocommerce_id": "12", **values}
					)
				)

	def test_the_hook_is_registered(self):
		self.assertIn(
			"woocommerce_conduit.unique_order_index.validate_one_sales_order_per_order",
			frappe.get_hooks("doc_events")["Sales Order"]["validate"],
		)
