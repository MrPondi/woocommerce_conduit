# Copyright (c) 2026, Karol Parzonka and Contributors
# See license.txt

from datetime import datetime, timedelta
from unittest.mock import patch

import frappe
from frappe.tests import IntegrationTestCase

from woocommerce_conduit.tasks import order_import, unsynced_orders
from woocommerce_conduit.tasks.sync_sales_orders import get_order_sync_job_id
from woocommerce_conduit.tasks.unsynced_orders import (
	RETRY_JOB_ID,
	STATE_KEY,
	enqueue_unsynced_order_retry,
	find_came_back_orders,
	forget_orders_not_listed,
	retry_unsynced_orders,
	retry_unsynced_orders_of_server,
	send_unsynced_orders_notification,
)
from woocommerce_conduit.woocommerce import woocommerce_api
from woocommerce_conduit.woocommerce.doctype.woocommerce_order.woocommerce_order import WooCommerceOrder
from woocommerce_conduit.woocommerce.doctype.woocommerce_server_order_status.woocommerce_server_order_status import (
	ACTION_HOLD,
	get_default_status_rows,
)

SERVER = "one.example.com"
START = datetime(2026, 12, 15, 10, 0, 0)


def make_server(rows=None):
	return frappe.get_doc(
		{
			"doctype": "WooCommerce Server",
			"name": SERVER,
			"woocommerce_server_url": f"https://{SERVER}",
			"enabled": 1,
			"sales_order_status_map": get_default_status_rows() if rows is None else rows,
		}
	)


class Shop:
	"""
	What the passes see: the shop's orders, the Sales Orders, the queue and the cache. A job that is enqueued
	waits in the queue until the test runs it.
	"""

	def __init__(self, records, with_sales_order=(), came_back=()):
		self.records = records
		self.with_sales_order = set(with_sales_order)
		# Back in an active status, with a Sales Order a status before cancelled (find_came_back_orders)
		self.came_back = set(came_back)
		self.queued: set[str] = set()
		self.enqueued: list[str] = []
		self.cache: dict = {}
		self.notified: list[list[str]] = []
		# Those of the notices of orders back in the shop, whose Sales Order is cancelled
		self.notified_back: list[list[str]] = []
		self.now = START

	def run_jobs(self, succeed=()):
		"""
		The queued syncs run: those of `succeed` make their Sales Order, the others fail
		"""
		self.with_sales_order.update(name for name in self.queued if name in succeed)
		self.queued.clear()

	def enqueue(self, woocommerce_order_name):
		self.queued.add(woocommerce_order_name)
		self.enqueued.append(woocommerce_order_name)

	def pass_at(self, minutes):
		"""
		A pass, `minutes` after the first one. Returns the orders it enqueued.
		"""
		self.now = START + timedelta(minutes=minutes)
		enqueued_before = len(self.enqueued)
		job_ids = {get_order_sync_job_id(name): name for name in self.queued}
		with (
			patch.object(frappe, "get_cached_doc", return_value=make_server()),
			patch.object(
				WooCommerceOrder,
				"get_list_of_records",
				return_value=[{"status": "processing", **record} for record in self.records],
			) as listing,
			patch.object(
				order_import,
				"leave_out_imported",
				side_effect=lambda server, names: [n for n in names if n not in self.with_sales_order],
			),
			patch.object(
				unsynced_orders,
				"find_came_back_orders",
				side_effect=lambda server, names: {n for n in names if n in self.came_back},
			),
			patch.object(
				unsynced_orders, "is_queued_or_running", side_effect=lambda job_id: job_id in job_ids
			),
			patch.object(unsynced_orders, "enqueue_sales_order_sync", side_effect=self.enqueue),
			patch.object(unsynced_orders, "now_datetime", return_value=self.now),
			patch.object(frappe.cache, "get_value", side_effect=lambda key, **kwargs: self.cache.get(key)),
			patch.object(
				frappe.cache,
				"set_value",
				side_effect=lambda key, value, **kwargs: self.cache.__setitem__(key, dict(value)),
			),
			# As Redis has them, with the site's prefix
			patch.object(
				frappe.cache,
				"get_keys",
				side_effect=lambda prefix: [
					f"site.test|{key}" for key in self.cache if key.startswith(prefix)
				],
			),
			patch.object(
				frappe.cache,
				"delete_value",
				side_effect=lambda keys: [self.cache.pop(key, None) for key in keys],
			),
			patch.object(
				unsynced_orders,
				"send_unsynced_orders_notification",
				side_effect=lambda server, records, came_back=False: (
					self.notified_back if came_back else self.notified
				).append([r["name"] for r in records]),
			),
		):
			retry_unsynced_orders_of_server(SERVER, self.now - timedelta(days=7), 7)
		self.listing = listing.call_args.args[0]
		return self.enqueued[enqueued_before:]


class TestRetryingOrders(IntegrationTestCase):
	def test_a_failed_order_is_synced_again_by_the_next_pass(self):
		# The hourly sync or the webhook enqueued both, and the sync of the second failed
		shop = Shop([{"name": f"{SERVER}~1"}, {"name": f"{SERVER}~2"}], with_sales_order=[f"{SERVER}~1"])

		self.assertEqual(shop.pass_at(0), [f"{SERVER}~2"])
		shop.run_jobs(succeed=[f"{SERVER}~2"])
		# It has its Sales Order now
		self.assertEqual(shop.pass_at(15), [])

	def test_an_order_queued_already_is_not_enqueued_again(self):
		shop = Shop([{"name": f"{SERVER}~2"}])
		shop.queued.add(f"{SERVER}~2")

		self.assertEqual(shop.pass_at(0), [])
		# Nor is it counted as failing
		self.assertEqual(shop.cache, {})

	def test_a_pass_does_not_enqueue_an_order_whose_job_still_waits(self):
		shop = Shop([{"name": f"{SERVER}~2"}])

		self.assertEqual(shop.pass_at(0), [f"{SERVER}~2"])
		# The workers are busy, so the job hasn't run by the next pass
		self.assertEqual(shop.pass_at(15), [])
		self.assertEqual(shop.enqueued, [f"{SERVER}~2"])

	def test_lists_the_recent_orders_of_the_statuses_that_make_a_sales_order(self):
		shop = Shop([])
		with patch.object(woocommerce_api, "get_system_timezone", return_value="Europe/Warsaw"):
			shop.pass_at(0)

		filters = shop.listing["filters"]
		# Seven days before the pass, in UTC
		self.assertIn(["WooCommerce Order", "date_modified_gmt", ">", "2026-12-08T09:00:00"], filters)
		# Those that make a Sales Order, and the other active ones, which bring an order back
		self.assertIn(
			["WooCommerce Order", "status", "in", ["pending", "on-hold", "processing", "completed"]], filters
		)
		self.assertEqual(shop.listing["servers"], [SERVER])
		self.assertTrue(shop.listing["strict"])

	def test_a_server_whose_map_makes_no_sales_orders_is_not_read(self):
		rows = [{"woocommerce_status": "processing", ACTION_HOLD: 1}]
		with (
			patch.object(frappe, "get_cached_doc", return_value=make_server(rows)),
			patch.object(WooCommerceOrder, "get_list_of_records") as listing,
		):
			retry_unsynced_orders_of_server(SERVER, START, 7)
		listing.assert_not_called()

	def test_a_person_is_told_once_of_an_order_whose_sync_keeps_failing(self):
		shop = Shop([{"name": f"{SERVER}~2", "number": "1002"}])

		for minutes in (0, 15, 30, 45):
			self.assertEqual(shop.pass_at(minutes), [f"{SERVER}~2"])
			shop.run_jobs()
		self.assertEqual(shop.notified, [])

		# An hour without a Sales Order
		self.assertEqual(shop.pass_at(60), [])
		self.assertEqual(shop.notified, [[f"{SERVER}~2"]])

		# Then it is tried about once an hour after the last try, and nobody is told again
		self.assertEqual(shop.pass_at(75), [])
		self.assertEqual(shop.pass_at(90), [])
		self.assertEqual(shop.pass_at(105), [f"{SERVER}~2"])
		shop.run_jobs()
		self.assertEqual(shop.pass_at(120), [])
		self.assertEqual(shop.pass_at(165), [f"{SERVER}~2"])
		self.assertEqual(shop.notified, [[f"{SERVER}~2"]])

	def test_orders_failing_together_are_named_in_one_notification(self):
		shop = Shop([{"name": f"{SERVER}~2"}, {"name": f"{SERVER}~3"}])
		shop.pass_at(0)
		shop.run_jobs()
		shop.pass_at(60)
		self.assertEqual(shop.notified, [[f"{SERVER}~2", f"{SERVER}~3"]])

	def test_a_completed_order_without_a_sales_order_is_left_to_an_import(self):
		shop = Shop([{"name": f"{SERVER}~2", "status": "completed"}])
		self.assertEqual(shop.pass_at(0), [])

	def test_an_order_back_whose_newest_sales_order_is_cancelled_is_synced_again(self):
		# Its amendment failed, which is flagged on the cancelled Sales Order and tried by nothing else
		shop = Shop(
			[{"name": f"{SERVER}~2", "status": "completed"}, {"name": f"{SERVER}~3"}],
			with_sales_order=[f"{SERVER}~2", f"{SERVER}~3"],
			came_back=[f"{SERVER}~2"],
		)

		self.assertEqual(shop.pass_at(0), [f"{SERVER}~2"])
		shop.run_jobs()
		# Its pull flagged it already, and each try writes an Error Log: tried once a day
		self.assertEqual(shop.pass_at(15), [])
		self.assertEqual(shop.pass_at(60), [])
		# Named once, as an order whose Sales Order is cancelled
		self.assertEqual((shop.notified, shop.notified_back), ([], [[f"{SERVER}~2"]]))
		self.assertEqual(shop.pass_at(75), [])
		self.assertEqual(shop.notified_back, [[f"{SERVER}~2"]])
		self.assertEqual(shop.pass_at(24 * 60), [f"{SERVER}~2"])
		shop.run_jobs()
		# Amended at last
		shop.came_back.clear()
		shop.pass_at(24 * 60 + 15)
		self.assertEqual(shop.cache, {})

	def test_the_notice_of_an_order_back_says_its_sales_order_is_cancelled(self):
		with patch.object(unsynced_orders, "enqueue_create_notification") as notify:
			unsynced_orders.send_unsynced_orders_notification(
				SERVER, [{"name": f"{SERVER}~2", "number": "2"}], came_back=True
			)
		notice = notify.call_args.args[1]
		self.assertIn("back in the shop, whose Sales Order is cancelled: #2", notice["subject"])
		self.assertIn("once a day", notice["email_content"])

	def test_an_order_the_shop_no_longer_lists_is_forgotten(self):
		# Both fail for an hour, then the shop cancels the second, which no longer makes a Sales Order
		shop = Shop([{"name": f"{SERVER}~2"}, {"name": f"{SERVER}~3"}])
		shop.pass_at(0)
		shop.run_jobs()
		shop.pass_at(60)
		self.assertEqual(len(shop.cache), 2)

		shop.records = [{"name": f"{SERVER}~2"}]
		shop.pass_at(75)
		self.assertEqual(list(shop.cache), [STATE_KEY.format(f"{SERVER}~2")])

		# The first gets its Sales Order, and the shop has no order left to retry
		shop.with_sales_order.add(f"{SERVER}~2")
		shop.pass_at(90)
		self.assertEqual(shop.cache, {})
		shop.cache[STATE_KEY.format(f"{SERVER}~4")] = {"first_missed": START}
		shop.records = []
		shop.pass_at(105)
		self.assertEqual(shop.cache, {})

	def test_an_order_whose_sync_is_queued_is_not_forgotten(self):
		shop = Shop([{"name": f"{SERVER}~2"}])
		shop.pass_at(0)
		shop.queued.add(f"{SERVER}~2")
		shop.pass_at(15)
		self.assertEqual(list(shop.cache), [STATE_KEY.format(f"{SERVER}~2")])

	def test_a_listing_cut_off_at_its_limit_forgets_nothing(self):
		shop = Shop([{"name": f"{SERVER}~2"}])
		shop.cache[STATE_KEY.format(f"{SERVER}~3")] = {"first_missed": START}
		with patch.object(unsynced_orders, "MAX_ORDERS_PER_SYNC", 1):
			shop.pass_at(0)
		self.assertIn(STATE_KEY.format(f"{SERVER}~3"), shop.cache)

	def test_forgets_only_the_shops_orders_in_the_cache(self):
		names = [f"{SERVER}~2", f"{SERVER}~3", "two.example.com~3"]
		for name in names:
			frappe.cache.set_value(STATE_KEY.format(name), {"first_missed": START}, expires_in_sec=60)
		try:
			forget_orders_not_listed(SERVER, {f"{SERVER}~2"})

			self.assertEqual(
				[name for name in names if frappe.cache.get_value(STATE_KEY.format(name))],
				[f"{SERVER}~2", "two.example.com~3"],
			)
		finally:
			frappe.cache.delete_value([STATE_KEY.format(name) for name in names])


class TestRetryPass(IntegrationTestCase):
	def run_pass(self, servers, paused=(), days=7, failing=()):
		def retry(server, since, days):
			if server in failing:
				raise ConnectionError(server)

		with (
			patch.object(frappe.db, "get_single_value", return_value=days),
			patch.object(frappe, "get_all", return_value=servers),
			patch.object(
				unsynced_orders, "is_order_sync_paused", side_effect=lambda server: server in paused
			),
			patch.object(
				unsynced_orders, "retry_unsynced_orders_of_server", side_effect=retry
			) as retry_of_server,
			patch.object(unsynced_orders, "now_datetime", return_value=START),
			patch.object(frappe, "log_error") as log_error,
		):
			retry_unsynced_orders()
		self.log_error = log_error
		return [call.args for call in retry_of_server.call_args_list]

	def test_a_paused_server_is_left_out(self):
		calls = self.run_pass(["a.example.com", "b.example.com"], paused=["a.example.com"])
		self.assertEqual(calls, [("b.example.com", START - timedelta(days=7), 7)])

	def test_no_days_turns_it_off(self):
		self.assertEqual(self.run_pass(["a.example.com"], days=0), [])

	def test_a_shop_that_cannot_be_read_does_not_hold_up_the_others(self):
		calls = self.run_pass(["a.example.com", "b.example.com"], failing=["a.example.com"])
		self.assertEqual([call[0] for call in calls], ["a.example.com", "b.example.com"])
		self.log_error.assert_called_once()


class TestRetryJob(IntegrationTestCase):
	def test_the_scheduler_runs_a_pass_on_the_long_queue_once_at_a_time(self):
		from woocommerce_conduit import hooks

		self.assertEqual(
			hooks.scheduler_events["cron"]["*/15 * * * *"],
			["woocommerce_conduit.tasks.unsynced_orders.enqueue_unsynced_order_retry"],
		)
		with (
			patch.object(frappe.db, "get_single_value", return_value=7),
			patch.object(frappe, "enqueue") as enqueue,
		):
			enqueue_unsynced_order_retry()

		enqueue.assert_called_once()
		self.assertEqual(enqueue.call_args.args, (retry_unsynced_orders,))
		kwargs = enqueue.call_args.kwargs
		self.assertEqual(
			(kwargs["queue"], kwargs["job_id"], kwargs["deduplicate"]), ("long", RETRY_JOB_ID, True)
		)
		self.assertGreater(kwargs["timeout"], 300)

	def test_no_days_enqueues_nothing(self):
		with (
			patch.object(frappe.db, "get_single_value", return_value=0),
			patch.object(frappe, "enqueue") as enqueue,
		):
			enqueue_unsynced_order_retry()
		enqueue.assert_not_called()


class TestUnsyncedOrdersNotification(IntegrationTestCase):
	def notify(self, records):
		with (
			patch.object(unsynced_orders, "get_notified_users", return_value=["admin@example.com"]),
			patch.object(unsynced_orders, "enqueue_create_notification") as enqueue,
		):
			send_unsynced_orders_notification(SERVER, records)
		return enqueue.call_args.args

	def test_one_order_leads_to_its_form(self):
		users, notification = self.notify([{"name": f"{SERVER}~2", "number": "1002"}])

		self.assertEqual(users, ["admin@example.com"])
		# In the bell, by no email
		self.assertEqual(notification["type"], "Alert")
		self.assertEqual(notification["link"], f"/app/woocommerce-order/{SERVER}~2")
		self.assertIn("#1002", notification["subject"])

	def test_several_lead_to_the_shops_orders(self):
		_users, notification = self.notify([{"name": f"{SERVER}~{n}"} for n in range(1, 23)])

		self.assertEqual(notification["link"], f"/app/woocommerce-order?woocommerce_server={SERVER}")
		# Named by id without a number; the first 20 named, the rest counted
		self.assertIn("#1, #2", notification["subject"])
		self.assertIn("#20 and 2 more", notification["subject"])
		self.assertEqual(
			(notification["document_type"], notification["document_name"]), ("WooCommerce Server", SERVER)
		)


class TestCameBackOrders(IntegrationTestCase):
	def setUp(self):
		frappe.db.savepoint("came_back")
		self.addCleanup(frappe.db.rollback, save_point="came_back")

	@staticmethod
	def add_sales_order(woocommerce_id, docstatus, woocommerce_status, creation, server=SERVER):
		frappe.get_doc(
			{
				"doctype": "Sales Order",
				"name": frappe.generate_hash(length=12),
				"docstatus": docstatus,
				"woocommerce_server": server,
				"woocommerce_id": woocommerce_id,
				"woocommerce_status": woocommerce_status,
				"creation": creation,
			}
		).db_insert()

	def test_those_whose_newest_sales_order_a_status_cancelled(self):
		# Cancelled by the shop's failed, its amendment failed
		self.add_sales_order("1", 2, "failed", "2026-12-01 10:00:00")
		# Amended once, and the amendment cancelled by the shop again
		self.add_sales_order("2", 2, "failed", "2026-12-01 10:00:00")
		self.add_sales_order("2", 2, "cancelled", "2026-12-02 10:00:00")
		# Amended: the order has its Sales Order
		self.add_sales_order("3", 2, "failed", "2026-12-01 10:00:00")
		self.add_sales_order("3", 1, "processing", "2026-12-02 10:00:00")
		# A person cancelled it while the shop went on: left alone
		self.add_sales_order("4", 2, "processing", "2026-12-01 10:00:00")
		# Of another shop
		self.add_sales_order("5", 2, "failed", "2026-12-01 10:00:00", server="two.example.com")
		names = [f"{SERVER}~{order_id}" for order_id in ("1", "2", "3", "4", "5", "6")]

		with patch.object(frappe, "get_cached_doc", return_value=make_server()):
			came_back = find_came_back_orders(SERVER, names)

		self.assertEqual(came_back, {f"{SERVER}~1", f"{SERVER}~2"})
