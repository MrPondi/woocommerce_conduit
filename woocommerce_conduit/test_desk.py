import json
from unittest.mock import patch

import frappe
from frappe.tests import IntegrationTestCase

from woocommerce_conduit import hooks

WORKSPACE = "WooCommerce"
SYNC_ISSUES_CARD = "WooCommerce Sync Issues"


class TestWorkspace(IntegrationTestCase):
	def test_the_app_opens_on_its_workspace(self):
		self.assertEqual(hooks.app_home, "/desk/" + frappe.scrub(WORKSPACE).replace("_", "-"))
		self.assertEqual(hooks.add_to_apps_screen[0]["route"], hooks.app_home)
		self.assertTrue(frappe.db.get_value("Workspace", WORKSPACE, "public"))

	def test_every_block_has_its_row(self):
		workspace = frappe.get_doc("Workspace", WORKSPACE)
		rows = {
			"number_card": {row.number_card_name for row in workspace.number_cards},
			"shortcut": {row.label for row in workspace.shortcuts},
			"card": {row.label for row in workspace.links if row.type == "Card Break"},
		}
		blocks = {kind: set() for kind in rows}
		for block in json.loads(workspace.content):
			if block["type"] in blocks:
				blocks[block["type"]].add(block["data"][f"{block['type']}_name"])
		self.assertEqual(blocks, rows)

	def test_its_links_lead_somewhere(self):
		workspace = frappe.get_doc("Workspace", WORKSPACE)
		sidebar = frappe.get_doc("Sidebar", WORKSPACE)
		links = [(row.link_type, row.link_to) for row in workspace.links if row.type == "Link"]
		links += [("DocType", row.link_to) for row in workspace.shortcuts]
		links += [(row.link_type, row.link_to) for row in sidebar.items if row.type == "Link"]
		for link_type, link_to in links:
			with self.subTest(link_to=link_to):
				self.assertTrue(frappe.db.exists(link_type, link_to))

	def test_integration_requests_are_the_shops(self):
		workspace = frappe.get_doc("Workspace", WORKSPACE)
		sidebar = frappe.get_doc("Sidebar", WORKSPACE)
		filters = [["Integration Request", "integration_request_service", "=", "WooCommerce"]]
		for row in [*workspace.shortcuts, *sidebar.items]:
			if row.link_to == "Integration Request":
				with self.subTest(row=row.doctype):
					self.assertEqual(json.loads(row.get("stats_filter") or row.get("filters")), filters)


class TestSyncIssuesCard(IntegrationTestCase):
	def setUp(self):
		frappe.db.savepoint("sync_issues_card")
		self.addCleanup(frappe.db.rollback, save_point="sync_issues_card")

	def count(self) -> dict:
		# As the desk asks for it, and prestige_garden's Operations workspace, which reads the card by its name
		card = frappe.get_doc("Number Card", SYNC_ISSUES_CARD)
		self.assertEqual((card.type, card.document_type), ("Custom", "Sales Order"))
		self.assertTrue(card.method.startswith("woocommerce_conduit."))
		return frappe.get_attr(card.method)(filters=card.filters_json)

	def add_sales_order(
		self,
		docstatus: int,
		sync_issue: str | None,
		checked_on: str | None = None,
		woocommerce_id: str | None = None,
		creation: str | None = None,
		back_in_shop: int = 0,
	) -> str:
		# Only the row is needed, so nothing is validated
		doc = frappe.get_doc(
			{
				"doctype": "Sales Order",
				"name": frappe.generate_hash(length=12),
				"docstatus": docstatus,
				"woocommerce_sync_issue": sync_issue,
				"woocommerce_sync_issue_checked_by": "Administrator" if checked_on else None,
				"woocommerce_sync_issue_checked_on": checked_on,
				"woocommerce_server": "one.example.com" if woocommerce_id else None,
				"woocommerce_id": woocommerce_id,
				"creation": creation,
				"woocommerce_back_in_shop": back_in_shop,
			}
		)
		doc.db_insert()
		return doc.name

	def test_it_counts_the_flagged_sales_orders_that_are_not_cancelled_nor_dealt_with(self):
		before = self.count()["value"]
		self.add_sales_order(0, "Totals differ from WooCommerce")
		self.add_sales_order(1, "Totals differ from WooCommerce")
		self.add_sales_order(2, "Totals differ from WooCommerce")
		self.add_sales_order(1, None)
		self.add_sales_order(1, "")
		# A person marked it as dealt with (mark_sync_issue_checked)
		self.add_sales_order(1, "Totals differ from WooCommerce", "2026-12-01 10:00:00")

		result = self.count()

		self.assertEqual(result["value"], before + 2)
		# Opened with the card's filters
		self.assertEqual(result["route"], ["List", "Sales Order"])
		self.assertEqual(result["route_options"]["docstatus"], ["!=", 2])

	def test_at_0_it_opens_nothing(self):
		with patch("woocommerce_conduit.tasks.order_status.get_open_sync_issues", return_value=[]):
			result = self.count()
		self.assertEqual(result, {"value": 0, "fieldtype": "Int", "route": None, "route_options": {}})

	def test_it_counts_a_cancelled_sales_order_that_is_its_orders_newest(self):
		# The order came back, and its amendment failed, which is flagged on the cancelled Sales Order
		before = self.count()["value"]
		failed = self.add_sales_order(
			2,
			"Back in WooCommerce, but the Sales Order could not be amended",
			woocommerce_id="7",
			back_in_shop=1,
		)
		# One amended since, and one the newer cancelled one replaced
		self.add_sales_order(
			2, "Back in WooCommerce", woocommerce_id="8", creation="2026-12-01 10:00:00", back_in_shop=1
		)
		self.add_sales_order(1, None, woocommerce_id="8", creation="2026-12-02 10:00:00")
		self.add_sales_order(
			2, "Cancelled", woocommerce_id="9", creation="2026-12-01 10:00:00", back_in_shop=1
		)
		self.add_sales_order(2, None, woocommerce_id="9", creation="2026-12-02 10:00:00")
		# The shop cancelled its order too, and it keeps an old flag to read
		self.add_sales_order(2, "Totals differ from WooCommerce", woocommerce_id="10")

		result = self.count()

		self.assertEqual(result["value"], before + 1)
		# Opened by name, as the list's filters can't say which cancelled ones
		self.assertIn(failed, result["route_options"]["name"][1])

	def test_it_counts_only_for_who_may_read_sales_orders(self):
		from woocommerce_conduit.tasks.order_status import count_sync_issues

		frappe.set_user("Guest")
		try:
			with self.assertRaises(frappe.PermissionError):
				count_sync_issues()
		finally:
			frappe.set_user("Administrator")
