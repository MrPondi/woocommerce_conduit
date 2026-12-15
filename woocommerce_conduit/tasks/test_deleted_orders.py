# Copyright (c) 2026, Karol Parzonka and Contributors
# See license.txt

import json
from unittest.mock import patch

import frappe
from frappe import _dict
from frappe.core.doctype.deleted_document.deleted_document import restore
from frappe.tests import IntegrationTestCase

from woocommerce_conduit.patches.v1 import record_deleted_orders
from woocommerce_conduit.tasks import order_import, sync_sales_orders
from woocommerce_conduit.tasks.deleted_orders import (
	DELETED_ORDER_DOCTYPE,
	forget_deleted_order,
	is_deleted_order,
	leave_out_deleted,
	make_sales_order_again,
	record_deleted_sales_order,
)
from woocommerce_conduit.tasks.order_import import leave_out_imported
from woocommerce_conduit.tasks.test_customer_tax_id import SalesOrderCase
from woocommerce_conduit.tasks.test_order_import import make_importer
from woocommerce_conduit.tasks.test_sync_sales_orders import SERVER, make_server, make_sync

ORDER = f"{SERVER}~51"


def insert_sales_order(name, woocommerce_id="51", docstatus=2, **values) -> str:
	frappe.get_doc(
		{
			"doctype": "Sales Order",
			"name": name,
			"customer": "_Test WC Ann",
			"docstatus": docstatus,
			"po_no": "1051",
			"woocommerce_server": SERVER,
			"woocommerce_id": woocommerce_id,
			**values,
		}
	).db_insert()
	return name


class DeletedOrderCase(IntegrationTestCase):
	def setUp(self):
		super().setUp()
		frappe.db.savepoint("test_deleted_orders")
		self.addCleanup(frappe.db.rollback, save_point="test_deleted_orders")
		make_server().db_insert()
		frappe.get_doc(
			{"doctype": "Customer", "name": "_Test WC Ann", "customer_name": "Ann Smith"}
		).db_insert()

	def delete(self, name):
		# As a person deletes a cancelled Sales Order: its own on_trash isn't what is tested
		doc = frappe.get_doc("Sales Order", name)
		record_deleted_sales_order(doc)
		frappe.db.delete("Sales Order", name)


class TestRecordingDeletions(DeletedOrderCase):
	def test_a_deleted_sales_order_is_kept_with_its_order(self):
		self.delete(insert_sales_order("_Test WC SO 1"))

		record = frappe.get_doc(DELETED_ORDER_DOCTYPE, ORDER)
		self.assertEqual(
			(record.woocommerce_server, record.woocommerce_id, record.order_number, record.sales_order),
			(SERVER, "51", "1051", "_Test WC SO 1"),
		)
		self.assertEqual((record.customer, record.deleted_by), ("_Test WC Ann", frappe.session.user))
		self.assertTrue(is_deleted_order(ORDER))

	def test_the_hook_keeps_it_when_frappe_deletes_it(self):
		from woocommerce_conduit import hooks

		events = hooks.doc_events["Sales Order"]
		self.assertEqual(
			events["on_trash"], "woocommerce_conduit.tasks.deleted_orders.record_deleted_sales_order"
		)
		self.assertEqual(
			events["after_insert"], "woocommerce_conduit.tasks.deleted_orders.forget_deleted_order"
		)

	def test_an_order_with_another_sales_order_is_not_deleted(self):
		# The amendment, or the cancelled one it amends, is the order's
		insert_sales_order("_Test WC SO 1")
		self.delete(insert_sales_order("_Test WC SO 1-1", amended_from="_Test WC SO 1"))
		self.assertFalse(is_deleted_order(ORDER))

		self.delete("_Test WC SO 1")
		self.assertTrue(is_deleted_order(ORDER))

	def test_a_sales_order_of_no_order_is_not_kept(self):
		self.delete(insert_sales_order("_Test WC SO 2", woocommerce_id=""))
		self.assertEqual(frappe.db.count(DELETED_ORDER_DOCTYPE), 0)

	def test_a_sales_order_made_again_forgets_it(self):
		self.delete(insert_sales_order("_Test WC SO 3"))

		forget_deleted_order(_dict(woocommerce_server=SERVER, woocommerce_id=51))

		self.assertFalse(is_deleted_order(ORDER))

	def test_deletions_from_before_are_kept_from_deleted_documents(self):
		def deleted_document(name, woocommerce_id, restored=0):
			frappe.get_doc(
				{
					"doctype": "Deleted Document",
					"deleted_doctype": "Sales Order",
					"deleted_name": name,
					"restored": restored,
					"data": json.dumps(
						{
							"name": name,
							"woocommerce_server": SERVER,
							"woocommerce_id": woocommerce_id,
							"po_no": f"10{woocommerce_id}",
							"customer": "_Test WC Ann",
						}
					),
				}
			).insert(ignore_permissions=True)

		deleted_document("_Test WC SO 4", "54")
		# Made again since, and restored
		deleted_document("_Test WC SO 5", "55")
		insert_sales_order("_Test WC SO 5-again", "55")
		deleted_document("_Test WC SO 6", "56", restored=1)

		record_deleted_orders.execute()
		record_deleted_orders.execute()

		self.assertEqual(frappe.get_all(DELETED_ORDER_DOCTYPE, pluck="name"), [f"{SERVER}~54"])
		self.assertEqual(frappe.db.get_value(DELETED_ORDER_DOCTYPE, f"{SERVER}~54", "order_number"), "1054")


class TestSyncLeavesThemOut(DeletedOrderCase):
	def setUp(self):
		super().setUp()
		self.delete(insert_sales_order("_Test WC SO 1"))

	def test_no_job_is_enqueued_for_one_by_a_webhook_or_the_hourly_sync(self):
		with patch.object(frappe, "enqueue") as enqueue:
			sync_sales_orders.enqueue_sales_order_sync(ORDER)
			enqueue.assert_not_called()

			sync_sales_orders.enqueue_sales_order_sync(f"{SERVER}~52")
			enqueue.assert_called_once()

	def sync(self):
		sync = make_sync(woocommerce_order_name=ORDER)
		sync.woocommerce_order = _dict(name=ORDER, status="processing", woocommerce_server=SERVER)
		return sync

	def test_a_sync_already_queued_makes_no_sales_order(self):
		sync = self.sync()
		with (
			patch.object(frappe, "get_cached_doc", return_value=make_server()),
			patch.object(sync, "create_sales_order") as create_sales_order,
		):
			sync.sync_wc_order_with_erpnext_order()
		create_sales_order.assert_not_called()

	def test_the_form_says_why(self):
		sync = self.sync()
		with (
			patch.object(frappe, "get_cached_doc", return_value=make_server()),
			patch.object(sync_sales_orders.frappe, "request", True, create=True),
			self.assertRaisesRegex(frappe.ValidationError, "Make Sales Order Again"),
		):
			sync.sync_wc_order_with_erpnext_order()

	def test_the_retry_the_imports_and_their_notices_leave_it_out(self):
		names = [ORDER, f"{SERVER}~52"]
		self.assertEqual(leave_out_imported(SERVER, names), [f"{SERVER}~52"])
		self.assertEqual(leave_out_deleted(names), [f"{SERVER}~52"])

	def test_an_order_import_skips_it(self):
		importer = make_importer(wc_order=_dict(name=ORDER, woocommerce_id="51", status="completed"))

		with patch.object(order_import.OrderImport, "create_sales_order") as create_sales_order:
			importer.import_wc_order()

		create_sales_order.assert_not_called()
		self.assertIn("deleted in ERPNext", importer.result.message)

	def test_make_sales_order_again_undoes_it_and_syncs_the_order(self):
		with patch.object(sync_sales_orders, "enqueue_sales_order_sync") as enqueue:
			make_sales_order_again(ORDER)

		self.assertFalse(is_deleted_order(ORDER))
		enqueue.assert_called_once_with(woocommerce_order_name=ORDER)

	def test_make_sales_order_again_needs_permission_to_delete_it(self):
		frappe.set_user("Guest")
		self.addCleanup(frappe.set_user, "Administrator")

		with self.assertRaises(frappe.PermissionError):
			make_sales_order_again(ORDER)
		frappe.set_user("Administrator")
		self.assertTrue(is_deleted_order(ORDER))

	def test_it_is_listed_where_people_look(self):
		workspace = frappe.get_doc("Workspace", "WooCommerce")
		self.assertIn(DELETED_ORDER_DOCTYPE, [link.link_to for link in workspace.links])


class TestDeletingASalesOrder(SalesOrderCase):
	def test_a_sales_order_deleted_stays_deleted_until_it_is_restored(self):
		name = self.make_sales_order(self.firm, woocommerce_id="61")
		sales_order = frappe.get_doc("Sales Order", name)
		sales_order.flags.created_by_sync = True
		sales_order.cancel()

		frappe.delete_doc("Sales Order", name)

		self.assertTrue(is_deleted_order(f"{SERVER}~61"))
		self.assertEqual(frappe.db.get_value(DELETED_ORDER_DOCTYPE, f"{SERVER}~61", "sales_order"), name)

		restore(frappe.db.get_value("Deleted Document", {"deleted_name": name}, "name"))

		self.assertFalse(is_deleted_order(f"{SERVER}~61"))
