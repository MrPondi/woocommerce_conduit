import json

import frappe
from frappe.desk.doctype.number_card.number_card import get_result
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
	def count(self) -> int:
		# As the desk asks for it: the card's filters, with no dynamic ones
		card = frappe.get_doc("Number Card", SYNC_ISSUES_CARD)
		self.assertFalse(card.dynamic_filters_json)
		return int(get_result(card.as_dict(), card.filters_json))

	def add_sales_order(self, docstatus: int, sync_issue: str | None, checked_on: str | None = None):
		# Only the row is needed, so nothing is validated
		frappe.get_doc(
			{
				"doctype": "Sales Order",
				"name": frappe.generate_hash(length=12),
				"docstatus": docstatus,
				"woocommerce_sync_issue": sync_issue,
				"woocommerce_sync_issue_checked_by": "Administrator" if checked_on else None,
				"woocommerce_sync_issue_checked_on": checked_on,
			}
		).db_insert()

	def test_it_counts_the_flagged_sales_orders_that_are_not_cancelled_nor_dealt_with(self):
		frappe.db.savepoint("sync_issues_card")
		try:
			before = self.count()
			self.add_sales_order(0, "Totals differ from WooCommerce")
			self.add_sales_order(1, "Totals differ from WooCommerce")
			self.add_sales_order(2, "Totals differ from WooCommerce")
			self.add_sales_order(1, None)
			self.add_sales_order(1, "")
			# A person marked it as dealt with (mark_sync_issue_checked)
			self.add_sales_order(1, "Totals differ from WooCommerce", "2026-12-01 10:00:00")
			self.assertEqual(self.count(), before + 2)
		finally:
			frappe.db.rollback(save_point="sync_issues_card")
