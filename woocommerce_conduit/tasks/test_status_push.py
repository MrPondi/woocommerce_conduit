# Copyright (c) 2026, Karol Parzonka and Contributors
# See license.txt

from datetime import timedelta
from unittest.mock import patch

import frappe
from frappe.tests import IntegrationTestCase
from frappe.utils import add_days, add_to_date, get_datetime, now_datetime, nowdate

from woocommerce_conduit.tasks import order_status, status_push
from woocommerce_conduit.tasks.order_status import (
	clear_status_push_due,
	get_status_push_job_id,
	mark_status_push_due,
)
from woocommerce_conduit.tasks.status_push import TRIED_KEY, push_due_statuses
from woocommerce_conduit.tests import integrations_switch
from woocommerce_conduit.woocommerce.doctype.woocommerce_server_order_status.woocommerce_server_order_status import (
	get_default_status_rows,
)

SERVER = "push.example.com"


class TestStatusPushPass(IntegrationTestCase):
	"""
	Real Sales Orders of a shop that pushes statuses, which the pass reads every 10 minutes. The push job itself
	is TestPushingStatus's.
	"""

	def setUp(self):
		frappe.db.savepoint("test_status_push")
		self.addCleanup(frappe.db.rollback, save_point="test_status_push")
		self.company = frappe.db.get_value("Company", {}, "name", order_by="creation asc")
		if not self.company:
			self.skipTest("The site has no company")
		server = frappe.get_doc(
			{
				"doctype": "WooCommerce Server",
				"name": SERVER,
				"woocommerce_server_url": f"https://{SERVER}",
				"enabled": 1,
				"enabled_order_status": 1,
				"sales_order_status_map": get_default_status_rows(),
			}
		)
		server.db_insert()
		for row in server.sales_order_status_map:
			row.db_insert()
		# The server as this test made it, also after its rollback
		frappe.clear_document_cache("WooCommerce Server", SERVER)
		self.addCleanup(frappe.clear_document_cache, "WooCommerce Server", SERVER)

		self.item = "_Test WC Push Item"
		if not frappe.db.exists("Item", self.item):
			frappe.get_doc(
				{
					"doctype": "Item",
					"item_code": self.item,
					"item_group": frappe.db.get_value("Item Group", {"is_group": 0}, "name"),
					"stock_uom": "Nos",
					"is_stock_item": 0,
				}
			).insert()
		self.customer = "_Test WC Push Customer"
		if not frappe.db.exists("Customer", self.customer):
			frappe.get_doc(
				{"doctype": "Customer", "customer_name": self.customer, "customer_type": "Individual"}
			).insert()
		self.enqueued = []

	def make_sales_order(self, woocommerce_id="41", woocommerce_status="pending"):
		sales_order = frappe.get_doc(
			{
				"doctype": "Sales Order",
				"customer": self.customer,
				"company": self.company,
				"transaction_date": nowdate(),
				"delivery_date": add_days(nowdate(), 7),
				"woocommerce_server": SERVER,
				"woocommerce_id": woocommerce_id,
				"woocommerce_status": woocommerce_status,
				"items": [{"item_code": self.item, "qty": 1, "rate": 100}],
			}
		)
		sales_order.flags.created_by_sync = True
		sales_order.insert()
		sales_order.submit()
		self.addCleanup(frappe.cache.delete_value, TRIED_KEY.format(sales_order.name))
		return sales_order

	def cancelled(self, minutes_ago, **values):
		"""
		A Sales Order a person cancelled, whose cancel the hook left to the pass
		"""
		sales_order = self.make_sales_order(**values)
		sales_order.flags.created_by_sync = True
		sales_order.cancel()
		mark_status_push_due(sales_order)
		self.date(sales_order, minutes_ago)
		return sales_order

	def delivered(self, minutes_ago=5, **values):
		"""
		A Sales Order a person billed, whose push of processing failed
		"""
		sales_order = self.make_sales_order(**values)
		frappe.db.set_value("Sales Order", sales_order.name, "status", "To Deliver", update_modified=False)
		mark_status_push_due(sales_order)
		self.date(sales_order, minutes_ago)
		return sales_order

	@staticmethod
	def date(sales_order, minutes_ago):
		"""
		Owe the push since `minutes_ago`
		"""
		frappe.db.set_value(
			"Sales Order",
			sales_order.name,
			"woocommerce_status_push_due_since",
			add_to_date(now_datetime(), minutes=-minutes_ago),
			update_modified=False,
		)

	@staticmethod
	def due_since(sales_order):
		return get_datetime(
			frappe.db.get_value("Sales Order", sales_order.name, "woocommerce_status_push_due_since")
		)

	def set_server(self, **values):
		if values:
			frappe.db.set_value("WooCommerce Server", SERVER, values)
		frappe.clear_document_cache("WooCommerce Server", SERVER)

	def run_hooks(self, change):
		"""
		Run a change of a Sales Order with its hooks, as outside tests, and return what was enqueued
		"""
		with (
			patch.object(frappe, "in_test", False),
			integrations_switch(1),
			patch.object(order_status, "enqueue_after_commit_unless_queued") as enqueue,
		):
			change()
		return enqueue

	def run_pass(self, switch=1, running=()):
		with (
			# The app's jobs run in unit tests whatever the switch
			patch.object(frappe, "in_test", False),
			integrations_switch(switch),
			patch.object(
				status_push,
				"is_queued_or_running",
				side_effect=lambda job_id: job_id in {get_status_push_job_id(name) for name in running},
			),
			patch.object(status_push, "enqueue_status_push", side_effect=self.enqueued.append),
		):
			push_due_statuses()
		enqueued, self.enqueued = self.enqueued, []
		return enqueued

	@staticmethod
	def is_due(sales_order) -> bool:
		return bool(frappe.db.get_value("Sales Order", sales_order.name, "woocommerce_status_push_due"))

	def test_a_cancel_left_standing_is_pushed_once_after_the_delay(self):
		sales_order = self.cancelled(minutes_ago=10)
		self.assertEqual(self.run_pass(), [])
		self.assertTrue(self.is_due(sales_order))

		self.date(sales_order, minutes_ago=31)
		self.assertEqual(self.run_pass(), [sales_order.name])
		# Not again while its job is queued or running, nor within the hour
		self.assertEqual(self.run_pass(running=[sales_order.name]), [])
		self.assertEqual(self.run_pass(), [])
		# Pushed: nothing is owed any more
		sales_order.reload()
		clear_status_push_due(sales_order)
		frappe.cache.delete_value(TRIED_KEY.format(sales_order.name))
		self.assertEqual(self.run_pass(), [])

	def test_a_cancel_amended_within_the_delay_is_never_pushed(self):
		sales_order = self.cancelled(minutes_ago=5)
		amendment = frappe.copy_doc(sales_order)
		amendment.amended_from = sales_order.name
		amendment.docstatus = 0
		amendment.flags.created_by_sync = True
		amendment.insert()
		# Amend copies every field, and the amendment owes none of its pushes
		self.assertFalse(self.is_due(amendment))
		self.assertEqual(self.run_pass(), [])

		self.date(sales_order, minutes_ago=31)
		self.assertEqual(self.run_pass(), [])
		self.assertFalse(self.is_due(sales_order))

	def test_a_failed_push_is_tried_again(self):
		sales_order = self.delivered()

		self.assertEqual(self.run_pass(running=[sales_order.name]), [])
		self.assertEqual(self.run_pass(), [sales_order.name])
		# The job failed: tried again within the hour, not at every pass
		self.assertEqual(self.run_pass(), [])
		frappe.cache.delete_value(TRIED_KEY.format(sales_order.name))
		self.assertEqual(self.run_pass(), [sales_order.name])
		self.assertTrue(self.is_due(sales_order))

	def test_a_sales_order_with_nothing_to_push_is_cleared_without_the_shop(self):
		# The shop has the status already, say the pull of a status a person set in wp-admin, or it is on hold
		for woocommerce_id, woocommerce_status in (("41", "processing"), ("42", "on-hold")):
			with self.subTest(woocommerce_status):
				sales_order = self.delivered(
					woocommerce_id=woocommerce_id, woocommerce_status=woocommerce_status
				)
				self.assertEqual(self.run_pass(), [])
				self.assertFalse(self.is_due(sales_order))

	def test_a_push_owed_for_a_week_is_flagged_for_a_person(self):
		sales_order = self.delivered(minutes_ago=8 * 24 * 60)

		self.assertEqual(self.run_pass(), [])
		self.assertFalse(self.is_due(sales_order))
		self.assertIn(
			"could not be pushed to WooCommerce as processing",
			frappe.db.get_value("Sales Order", sales_order.name, "woocommerce_sync_issue"),
		)
		# The shop's status, which the invoice doesn't take
		self.assertFalse(frappe.db.get_value("Sales Order", sales_order.name, "woocommerce_finance_issue"))

	def test_a_push_that_cant_be_tried_waits_and_isnt_given_up(self):
		# Paused, disabled, its status push switched off, or integrations off: kept, and tried for as long once
		# it can be, as the shop wasn't asked meanwhile
		for woocommerce_id, server_values, switch in (
			("41", {"pause_order_sync": 1}, 1),
			("42", {"enabled": 0}, 1),
			("43", {"enabled_order_status": 0}, 1),
			("44", {}, 0),
		):
			with self.subTest(server_values or "integrations off"):
				sales_order = self.delivered(minutes_ago=8 * 24 * 60, woocommerce_id=woocommerce_id)
				self.set_server(**server_values)
				before = now_datetime()

				self.assertEqual(self.run_pass(switch=switch), [])
				self.assertTrue(self.is_due(sales_order))
				self.assertGreaterEqual(self.due_since(sales_order), before.replace(microsecond=0))
				self.assertFalse(
					frappe.db.get_value("Sales Order", sales_order.name, "woocommerce_sync_issue")
				)

				self.set_server(pause_order_sync=0, enabled=1, enabled_order_status=1)
				self.assertEqual(self.run_pass(), [sales_order.name])
				self.assertTrue(self.is_due(sales_order))
				clear_status_push_due(frappe.get_doc("Sales Order", sales_order.name))

	def test_a_cancel_waits_for_an_amendment_from_when_it_can_be_pushed(self):
		sales_order = self.cancelled(minutes_ago=40)
		self.set_server(pause_order_sync=1)
		self.assertEqual(self.run_pass(), [])

		self.set_server(pause_order_sync=0)
		self.assertEqual(self.run_pass(), [])
		self.date(sales_order, minutes_ago=31)
		self.assertEqual(self.run_pass(), [sales_order.name])

	def test_nothing_to_push_is_cleared_first_also_when_it_cant_be_tried(self):
		# Neither waits for the shop, nor is given up for a person
		for woocommerce_id, switch in (("41", 0), ("42", 1)):
			with self.subTest(switch=switch):
				# Integrations off, or the shop paused
				sales_order = self.delivered(
					minutes_ago=8 * 24 * 60, woocommerce_id=woocommerce_id, woocommerce_status="processing"
				)
				self.set_server(pause_order_sync=switch)
				self.assertEqual(self.run_pass(switch=switch), [])
				self.assertFalse(self.is_due(sales_order))
				self.assertFalse(
					frappe.db.get_value("Sales Order", sales_order.name, "woocommerce_sync_issue")
				)
		# A replaced cancel
		sales_order = self.cancelled(minutes_ago=8 * 24 * 60, woocommerce_id="43")
		amendment = frappe.copy_doc(sales_order)
		amendment.amended_from = sales_order.name
		amendment.docstatus = 0
		amendment.flags.created_by_sync = True
		amendment.insert()
		self.assertEqual(self.run_pass(switch=0), [])
		self.assertFalse(self.is_due(sales_order))
		self.assertFalse(frappe.db.get_value("Sales Order", sales_order.name, "woocommerce_sync_issue"))

	def test_a_payment_owes_no_push_and_a_change_of_status_does(self):
		# ERPNext writes what was paid with db_set, which runs the Sales Order's on_change. A To Deliver Sales
		# Order whose order the shop has completed, or in a status of its own, keeps it.
		for woocommerce_id, woocommerce_status in (("41", "completed"), ("42", "przedsprzedaz")):
			with self.subTest(woocommerce_status):
				sales_order = self.make_sales_order(
					woocommerce_id=woocommerce_id, woocommerce_status=woocommerce_status
				)
				frappe.db.set_value(
					"Sales Order", sales_order.name, "status", "To Deliver", update_modified=False
				)
				paid = frappe.get_doc("Sales Order", sales_order.name)
				enqueue = self.run_hooks(lambda paid=paid: paid.db_set("advance_paid", 100))
				enqueue.assert_not_called()
				self.assertFalse(self.is_due(sales_order))

		# The status ERPNext writes with db_set when an invoice is submitted (set_status) is a change
		sales_order = self.make_sales_order(woocommerce_id="43", woocommerce_status="pending")
		billed = frappe.get_doc("Sales Order", sales_order.name)
		self.assertEqual(billed.status, "To Deliver and Bill")
		enqueue = self.run_hooks(lambda: billed.db_set("status", "To Deliver"))
		enqueue.assert_called_once()
		self.assertTrue(self.is_due(sales_order))
		self.assertGreaterEqual(self.due_since(sales_order), add_to_date(now_datetime(), minutes=-1))

	def test_an_amendment_after_the_cancel_was_pushed_is_flagged_and_pushes_nothing(self):
		sales_order = self.cancelled(minutes_ago=31)
		# The pass pushed it, and the job noted the shop's status
		frappe.db.set_value(
			"Sales Order",
			sales_order.name,
			{"woocommerce_status": "cancelled", "woocommerce_status_push_due": 0},
			update_modified=False,
		)

		# A person amends it
		amendment = frappe.copy_doc(frappe.get_doc("Sales Order", sales_order.name))
		amendment.amended_from = sales_order.name
		amendment.docstatus = 0
		amendment.insert()
		self.assertIn("Its order is cancelled in WooCommerce", amendment.woocommerce_sync_issue)

		# Submitted, then paid: neither status is pushed over the shop's cancel
		self.run_hooks(amendment.submit).assert_not_called()
		amendment.reload()
		self.run_hooks(lambda: amendment.db_set("status", "To Deliver")).assert_not_called()
		self.assertFalse(self.is_due(amendment))
		self.assertIn(
			"Its order is cancelled in WooCommerce",
			frappe.db.get_value("Sales Order", amendment.name, "woocommerce_sync_issue"),
		)

	def test_a_push_that_ends_after_a_newer_status_leaves_that_owed(self):
		# An invoice, then a Delivery Note at once: the push of the invoiced status read the Sales Order before
		# the delivery gave it another, whose push is queued behind it, and may be lost
		sales_order = self.delivered()
		read_by_the_first_push = frappe.get_doc("Sales Order", sales_order.name)
		frappe.db.set_value("Sales Order", sales_order.name, "status", "Completed", update_modified=False)

		clear_status_push_due(read_by_the_first_push)

		self.assertTrue(self.is_due(sales_order))
		self.assertEqual(self.run_pass(), [sales_order.name])

	def test_marking_and_clearing_leave_the_sales_order_as_it_was(self):
		# Neither may run its hooks or change its modified, and the push is owed from when it was marked
		sales_order = self.cancelled(minutes_ago=20)
		modified = frappe.db.get_value("Sales Order", sales_order.name, "modified")
		sales_order.reload()
		with patch.object(type(sales_order), "run_method") as run_method:
			clear_status_push_due(sales_order)
			self.assertIsNone(
				frappe.db.get_value("Sales Order", sales_order.name, "woocommerce_status_push_due_since")
			)
			before = now_datetime().replace(microsecond=0)
			mark_status_push_due(sales_order)
		run_method.assert_not_called()
		self.assertEqual(frappe.db.get_value("Sales Order", sales_order.name, "modified"), modified)
		self.assertGreaterEqual(self.due_since(sales_order), before)

	def test_the_pass_runs_every_ten_minutes(self):
		self.assertIn(
			"woocommerce_conduit.tasks.status_push.push_due_statuses",
			frappe.get_hooks("scheduler_events")["cron"]["*/10 * * * *"],
		)
		self.assertGreater(status_push.STATUS_PUSH_DAYS, 0)
		self.assertEqual(status_push.RETRY_INTERVAL, timedelta(minutes=55))
