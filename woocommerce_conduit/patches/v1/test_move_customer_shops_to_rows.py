from unittest.mock import patch

import frappe
from frappe import _dict
from frappe.tests import IntegrationTestCase

from woocommerce_conduit.patches.v1.move_customer_shops_to_rows import (
	move_rows,
	read_old_customers,
	read_old_decisions,
)

SERVER = "moved.example.com"
OTHER_SERVER = "other.example.com"


def old_customer(name, identifier, server=None):
	"""
	A Customer as the old fields had it: its identifier, and its shop on a site that had the field
	"""
	row = _dict(name=f"_Test WC {name}", woocommerce_identifier=identifier)
	if server:
		row.woocommerce_server = server
	return row


class TestMoveCustomerShopsToRows(IntegrationTestCase):
	def setUp(self):
		frappe.db.savepoint("test_move_customer_shops_to_rows")
		self.addCleanup(frappe.db.rollback, save_point="test_move_customer_shops_to_rows")
		for name in ("Ann", "Bob", "Guest", "Kept"):
			frappe.get_doc(
				{"doctype": "Customer", "name": f"_Test WC {name}", "customer_name": name}
			).db_insert()

	def move(self, customers, decisions=(), servers=(SERVER, OTHER_SERVER)):
		"""
		move_rows on a site with these WooCommerce Servers, and what it printed
		"""
		get_all = frappe.get_all
		with (
			patch.object(
				frappe,
				"get_all",
				side_effect=lambda doctype, *args, **kwargs: (
					list(servers) if doctype == "WooCommerce Server" else get_all(doctype, *args, **kwargs)
				),
			),
			patch("builtins.print") as print_,
		):
			made = move_rows(customers, list(decisions))
		return made, print_

	def get_shops(self, name) -> list[tuple[str, str, int]]:
		return [
			(row.woocommerce_server, row.woocommerce_identifier, row.idx)
			for row in frappe.get_all(
				"Customer WooCommerce Server",
				filters={"parenttype": "Customer", "parent": f"_Test WC {name}"},
				fields=["woocommerce_server", "woocommerce_identifier", "idx"],
				order_by="idx asc",
			)
		]

	def test_each_customer_gets_the_row_of_its_shop_and_identifier(self):
		made, print_ = self.move([old_customer("Ann", "ann", SERVER)])

		self.assertEqual(made, [("_Test WC Ann", SERVER, "ann")])
		self.assertEqual(self.get_shops("Ann"), [(SERVER, "ann", 1)])
		self.assertEqual(
			frappe.db.get_value(
				"Customer WooCommerce Server", {"parent": "_Test WC Ann"}, ["parenttype", "parentfield"]
			),
			("Customer", "woocommerce_servers"),
		)
		print_.assert_not_called()

	def test_a_customer_without_a_shop_gets_that_of_its_first_sales_order(self):
		# Before the shop field, the sync looked Customers up by their identifier alone, so Bob's orders may be
		# of two shops
		for idx, (server, creation) in enumerate(((OTHER_SERVER, "2026-01-02"), (SERVER, "2026-01-03"))):
			frappe.get_doc(
				{
					"doctype": "Sales Order",
					"name": f"_Test WC SO {idx}",
					"customer": "_Test WC Bob",
					"woocommerce_server": server,
					"creation": creation,
				}
			).db_insert()

		made, print_ = self.move([old_customer("Bob", "bob"), old_customer("Guest", "Guest-12")])

		# The Guest has no Sales Order, and there are two shops to pick from
		self.assertEqual(made, [("_Test WC Bob", OTHER_SERVER, "bob")])
		self.assertIn("_Test WC Bob", print_.call_args.args[0])

	def test_a_customer_without_a_shop_or_sales_order_gets_the_only_shop(self):
		made, _print = self.move([old_customer("Guest", "Guest-12")], servers=[SERVER])

		self.assertEqual(made, [("_Test WC Guest", SERVER, "Guest-12")])

	def test_a_merged_customers_identifier_becomes_a_row_of_the_kept_one(self):
		decisions = [
			_dict(customer="_Test WC Kept", woocommerce_server=SERVER, woocommerce_identifier="ann2"),
			# Ann has that row herself, and Gone is no more
			_dict(customer="_Test WC Kept", woocommerce_server=SERVER, woocommerce_identifier="ann"),
			_dict(customer="_Test WC Gone", woocommerce_server=SERVER, woocommerce_identifier="gone"),
		]

		self.move([old_customer("Kept", "kept", SERVER), old_customer("Ann", "ann", SERVER)], decisions)

		self.assertEqual(self.get_shops("Kept"), [(SERVER, "kept", 1), (SERVER, "ann2", 2)])
		self.assertEqual(self.get_shops("Ann"), [(SERVER, "ann", 1)])

	def test_a_row_made_already_is_not_made_again(self):
		customers = [old_customer("Ann", "ann", SERVER)]
		self.move(customers)

		made, _print = self.move(customers)

		self.assertEqual(made, [])
		self.assertEqual(self.get_shops("Ann"), [(SERVER, "ann", 1)])

	def test_a_site_without_the_old_columns_has_nothing_to_move(self):
		with patch.object(frappe.db, "has_column", return_value=False):
			self.assertEqual(read_old_customers(), [])
			self.assertEqual(read_old_decisions(), [])
