# Copyright (c) 2025, Karol Parzonka and Contributors
# See license.txt

import ast
import base64
import hashlib
import hmac
import inspect
import json
import logging
import re
from contextlib import contextmanager, nullcontext
from datetime import date, datetime, timedelta
from pathlib import Path
from unittest.mock import MagicMock, call, patch

import frappe
from erpnext.controllers.taxes_and_totals import calculate_taxes_and_totals
from frappe import _dict
from frappe.tests import IntegrationTestCase
from frappe.utils import cstr, get_datetime
from rq.job import JobStatus
from rq.timeouts import JobTimeoutException

from woocommerce_conduit import endpoint
from woocommerce_conduit.exceptions import SyncDisabledError
from woocommerce_conduit.integrations import SKIPPED_FLAG, IntegrationsOffError
from woocommerce_conduit.tasks import (
	order_customer,
	order_import,
	order_lines,
	order_status,
	sync_sales_orders,
)
from woocommerce_conduit.tasks import sync as tasks_sync
from woocommerce_conduit.tasks.field_map import LOGGED_PROBLEMS_FLAG
from woocommerce_conduit.tasks.order_customer import (
	clean_phone,
	get_addresses_linking_to,
	get_buyer_lock_name,
	international_phone,
	normalise_tax_id,
)
from woocommerce_conduit.tasks.order_lines import (
	build_charges,
	get_line_rate,
	get_product_id,
	get_vat_shares,
	rates_match,
	totals_differ,
	woocommerce_charged_tax,
)
from woocommerce_conduit.tasks.order_status import (
	BACK_IN_SHOP_FIELD,
	STATUS_PUSH_METHOD,
	SalesOrderStatusMixin,
	clear_status_push_due,
	enqueue_status_push,
	enqueue_status_push_from_hook,
	flag_amendment_of_cancelled_order,
	get_order_invoices,
	get_order_payment_entries,
	get_status_to_push,
	get_statuses_to_sync,
	mark_sync_issue_checked,
	reset_status_push_due,
)
from woocommerce_conduit.tasks.sync_sales_orders import (
	SynchroniseSalesOrder,
	commit_order_sync,
	enqueue_sales_order_sync,
	find_sales_order,
	get_changed_order_names,
	get_names_of_wc_orders,
	get_payment_method,
	get_payment_method_id,
	get_sales_order_name,
	get_utm_values,
	sync_paused_orders,
	sync_woocommerce_orders_modified_since,
	wc_order_changed,
)
from woocommerce_conduit.tasks.test_sync import read_item_price_writes, tick_item_price_writes
from woocommerce_conduit.tests import integrations_switch
from woocommerce_conduit.woocommerce import woocommerce_api
from woocommerce_conduit.woocommerce.doctype.woocommerce_order.woocommerce_order import WooCommerceOrder
from woocommerce_conduit.woocommerce.doctype.woocommerce_server_order_status.woocommerce_server_order_status import (
	ACTION_CANCEL,
	ACTION_CLOSE,
	ACTION_HOLD,
	ACTION_SKIP,
	ACTION_SUBMIT,
	ACTIONS,
	get_default_status_rows,
	is_active_status,
	normalise_status,
)
from woocommerce_conduit.woocommerce.woocommerce_api import map_frappe_filters_to_wc_params

SERVER = "one.example.com"

# Actions that statuses tick together
SUBMIT = frozenset({ACTION_SUBMIT})
SUBMIT_HOLD = frozenset({ACTION_SUBMIT, ACTION_HOLD})


def ticked(row: dict) -> set[str]:
	"""
	The actions that a row of the status map, as a dict, ticks
	"""
	return {action for action in ACTIONS if row.get(action)}


def make_server(rows=None, push=True, **fields):
	"""
	A WooCommerce Server with a status map, which is all the sync asks of it. The default map unless given.
	"""
	return frappe.get_doc(
		{
			"doctype": "WooCommerce Server",
			"name": SERVER,
			"woocommerce_server_url": f"https://{SERVER}",
			"enabled": 1,
			"enabled_order_status": 1 if push else 0,
			"sales_order_status_map": get_default_status_rows() if rows is None else rows,
			**fields,
		}
	)


def make_sync(**kwargs) -> SynchroniseSalesOrder:
	return SynchroniseSalesOrder(**kwargs)


def flagged_issue(sales_order: MagicMock) -> str:
	"""
	The issue the last db_set of a mocked Sales Order flagged, which clears the mark of a person who dealt
	with the flag before
	"""
	(values,) = sales_order.db_set.call_args.args
	assert values["woocommerce_sync_issue_checked_by"] is None
	assert values["woocommerce_sync_issue_checked_on"] is None
	return values["woocommerce_sync_issue"]


def flagged_as_finance(sales_order: MagicMock) -> bool:
	"""
	Whether the last db_set of a mocked Sales Order flagged an issue that holds its invoice
	(has_open_finance_issue)
	"""
	(values,) = sales_order.db_set.call_args.args
	return bool(values.get("woocommerce_finance_issue"))


def invoice_row(name="ACC-SINV-1", docstatus=1, **values):
	"""
	A Sales Invoice of the Sales Order as get_order_invoices returns it, unpaid
	"""
	return _dict(
		{
			"name": name,
			"docstatus": docstatus,
			"is_return": 0,
			"outstanding_amount": 100,
			"grand_total": 100,
			"rounded_total": 100,
			**values,
		}
	)


class TestFilterMapping(IntegrationTestCase):
	def test_id_filters_select_the_order(self):
		filters = [["WooCommerce Order", "id", "=", 12]]
		self.assertEqual(map_frappe_filters_to_wc_params(filters), {"include": [12]})

		filters = [["WooCommerce Order", "woocommerce_id", "in", [1, "2"]]]
		self.assertEqual(map_frappe_filters_to_wc_params(filters), {"include": "1,2"})

	def test_status_filters(self):
		filters = [["WooCommerce Order", "status", "in", ["pending", "processing"]]]
		self.assertEqual(map_frappe_filters_to_wc_params(filters), {"status": "pending,processing"})

		filters = [["WooCommerce Order", "status", "=", "pending"]]
		self.assertEqual(map_frappe_filters_to_wc_params(filters), {"status": ["pending"]})

	def test_unsupported_filter_is_an_error(self):
		with self.assertRaises(frappe.ValidationError):
			map_frappe_filters_to_wc_params([["WooCommerce Order", "customer_id", "=", 1]])

	def test_dates_in_utc_say_so(self):
		filters = [["WooCommerce Order", "date_modified_gmt", ">", "2026-10-30T09:00:00"]]
		self.assertEqual(
			map_frappe_filters_to_wc_params(filters),
			{"modified_after": "2026-10-30T09:00:00", "dates_are_gmt": "true"},
		)

	def test_dates_in_the_shops_timezone_send_no_gmt_flag(self):
		filters = [["WooCommerce Order", "date_modified", ">", "2026-10-30T09:00:00"]]
		self.assertNotIn("dates_are_gmt", map_frappe_filters_to_wc_params(filters))

	def test_dates_in_utc_and_in_the_shops_timezone_do_not_mix(self):
		# dates_are_gmt applies to every date of the request
		filters = [
			["WooCommerce Order", "date_modified_gmt", ">", "2026-10-30T09:00:00"],
			["WooCommerce Order", "date_created", ">", "2026-10-01"],
		]
		with self.assertRaises(frappe.ValidationError):
			map_frappe_filters_to_wc_params(filters)


class TestStrictFetching(IntegrationTestCase):
	def fetch(self, **args):
		self.api = failing_api = MagicMock(
			woocommerce_server=SERVER, woocommerce_server_url=f"https://{SERVER}"
		)
		failing_api.get.return_value = _dict(status_code=500, text="boom", headers={})
		with (
			patch.object(WooCommerceOrder, "_init_api", return_value=[failing_api]),
			patch.object(frappe, "log_error"),
		):
			return WooCommerceOrder.get_list_of_records({"doctype": "WooCommerce Order", **args})

	def test_failing_server_is_skipped_by_default(self):
		self.assertEqual(self.fetch(), [])
		self.assertTrue(self.api.get.called)

	def test_failing_server_raises_when_strict(self):
		with self.assertRaises(ConnectionError):
			self.fetch(strict=True)

	def test_unsupported_filter_does_not_return_unrelated_orders(self):
		with self.assertRaises(frappe.ValidationError):
			self.fetch(filters=[["WooCommerce Order", "customer_id", "=", 1]])


class TestGetNamesOfOrders(IntegrationTestCase):
	def list_since(self, date_time_from, timezone="Europe/Warsaw", records=None):
		with (
			patch.object(woocommerce_api, "get_system_timezone", return_value=timezone),
			patch.object(
				WooCommerceOrder,
				"get_list_of_records",
				return_value=[{"name": "a~1"}, {"name": "b~2"}] if records is None else records,
			) as get_list_of_records,
			patch.object(order_import, "notify_orders_to_import") as notify_orders_to_import,
		):
			names = get_names_of_wc_orders(date_time_from, ["pending", "processing"])
		self.notify_orders_to_import = notify_orders_to_import
		return names, get_list_of_records.call_args.args[0]

	def test_asks_for_the_modified_orders_with_a_status(self):
		names, args = self.list_since("2026-10-30 10:00:00.123456")

		self.assertEqual(names, ["a~1", "b~2"])
		self.assertTrue(args["strict"])
		self.assertIn(["WooCommerce Order", "status", "in", ["pending", "processing"]], args["filters"])

	def test_the_cursor_is_sent_in_utc_with_an_overlap(self):
		# ERPNext's clock, in Warsaw: CET in the winter, 10 minutes read again before it
		_names, args = self.list_since("2026-10-30 10:00:00.123456")
		date_filters = [f for f in args["filters"] if f[1].startswith("date_")]
		self.assertEqual(
			date_filters, [["WooCommerce Order", "date_modified_gmt", ">", "2026-10-30T08:50:00"]]
		)
		# Which WooCommerce is told are in UTC
		self.assertEqual(
			map_frappe_filters_to_wc_params(date_filters),
			{"modified_after": "2026-10-30T08:50:00", "dates_are_gmt": "true"},
		)

	def test_the_cursor_follows_daylight_saving_time(self):
		_names, args = self.list_since("2026-07-01 12:00:00")
		self.assertIn(["WooCommerce Order", "date_modified_gmt", ">", "2026-07-01T09:50:00"], args["filters"])

	def test_a_cursor_in_utc_is_only_moved_back_by_the_overlap(self):
		_names, args = self.list_since("2026-07-01 12:00:00", timezone="UTC")
		self.assertIn(["WooCommerce Order", "date_modified_gmt", ">", "2026-07-01T11:50:00"], args["filters"])

	def test_the_orders_of_the_overlap_are_synced_and_looked_through_for_an_import(self):
		records = [
			# In the overlap: the last run may have missed it, by the clocks or a slow request
			{"name": "a~1", "status": "completed", "date_modified_gmt": "2026-10-30T08:55:00"},
			{"name": "a~2", "status": "completed", "date_modified_gmt": "2026-10-30T09:05:00"},
		]
		names, args = self.list_since("2026-10-30 10:00:00", records=records)

		self.assertEqual(names, ["a~1", "a~2"])
		# Each is brought up once, whichever run lists it first (notify_orders_to_import)
		self.notify_orders_to_import.assert_called_once_with(records)
		self.assertEqual(args["extra_wc_fields"], ["date_modified_gmt"])

	def test_without_a_cursor_every_order_is_listed(self):
		names, args = self.list_since(None)
		self.assertEqual(names, ["a~1", "b~2"])
		self.assertFalse([f for f in args["filters"] if f[1].startswith("date_")])

	def test_asks_only_the_servers_given(self):
		with (
			patch.object(WooCommerceOrder, "get_list_of_records", return_value=[]) as get_list_of_records,
		):
			get_names_of_wc_orders(servers=[SERVER])

		self.assertEqual(get_list_of_records.call_args.args[0]["servers"], [SERVER])

	def test_the_listed_orders_are_looked_through_for_those_waiting_for_an_import(self):
		records = [{"name": "a~1", "status": "completed", "number": "1001"}]
		with (
			patch.object(
				WooCommerceOrder, "get_list_of_records", return_value=records
			) as get_list_of_records,
			patch.object(order_import, "notify_orders_to_import") as notify_orders_to_import,
		):
			self.assertEqual(get_names_of_wc_orders(), ["a~1"])

		notify_orders_to_import.assert_called_once_with(records)
		# The status and number tell them, in the same requests
		self.assertEqual(get_list_of_records.call_args.args[0]["fields"], ["name", "status", "number"])

	def test_a_notice_that_fails_does_not_hold_up_the_sync(self):
		with (
			patch.object(WooCommerceOrder, "get_list_of_records", return_value=[{"name": "a~1"}]),
			patch.object(order_import, "notify_orders_to_import", side_effect=ValueError("broken")),
			patch.object(frappe, "log_error") as log_error,
		):
			self.assertEqual(get_names_of_wc_orders(), ["a~1"])

		log_error.assert_called_once()


class TestSyncHash(IntegrationTestCase):
	def test_order_changed(self):
		hash_ = datetime(2026, 10, 30, 10, 0, 0)
		self.assertTrue(wc_order_changed("2026-10-30T10:00:00", None))
		self.assertFalse(wc_order_changed("2026-10-30T10:00:00", hash_))
		self.assertFalse(wc_order_changed("2026-10-30T09:59:59", hash_))
		self.assertTrue(wc_order_changed("2026-10-30T10:00:01", hash_))

	def sync_with(self, last_sync_hash):
		sync = make_sync(woocommerce_order_name=f"{SERVER}~12")
		sync.sales_order = _dict(docstatus=2, woocommerce_last_sync_hash=last_sync_hash)
		sync.woocommerce_order = _dict(
			status="whatever", woocommerce_server=SERVER, woocommerce_date_modified="2026-10-30T10:00:00"
		)
		return sync

	def test_unchanged_order_is_not_pulled(self):
		sync = self.sync_with(datetime(2026, 10, 30, 10, 0, 0))
		with (
			patch.object(frappe, "get_cached_doc", return_value=make_server()),
			patch.object(sync, "update_sales_order") as update_sales_order,
		):
			sync.sync_wc_order_with_erpnext_order()
		update_sales_order.assert_not_called()

	def test_changed_order_is_pulled(self):
		sync = self.sync_with(datetime(2026, 10, 30, 9, 0, 0))
		with (
			patch.object(frappe, "get_cached_doc", return_value=make_server()),
			patch.object(sync, "update_sales_order") as update_sales_order,
		):
			sync.sync_wc_order_with_erpnext_order()
		# The map doesn't know the status, so it isn't active
		update_sales_order.assert_called_once_with(frozenset(), active=False)

	def test_hash_is_stored_when_nothing_else_changed(self):
		sync = make_sync(woocommerce_order_name=f"{SERVER}~12")
		sync.sales_order = MagicMock(
			docstatus=1,
			woocommerce_status="Processing",
			woocommerce_customer_note=None,
			woocommerce_payment_method="Card",
			flags=_dict(),
		)
		sync.woocommerce_order = _dict(
			status="processing",
			customer_note=None,
			payment_method_title="Card",
			payment_method="stripe",
			woocommerce_date_modified="2026-10-30T10:00:00",
		)
		# The lines of a mock can't be updated, and the failure would be logged as an Error Log
		with (
			patch.object(sync, "update_sales_order_items"),
			patch.object(sync, "get_tax_id_change", return_value=None),
			patch.object(sync_sales_orders, "hold_tax_id_lock"),
		):
			sync.update_sales_order()

		sync.sales_order.db_set.assert_called_once()
		bookkeeping = sync.sales_order.db_set.call_args
		self.assertEqual(bookkeeping.args[0]["woocommerce_last_sync_hash"], datetime(2026, 10, 30, 10, 0, 0))
		self.assertEqual(bookkeeping.args[0]["woocommerce_payment_method_id"], "stripe")
		self.assertEqual(bookkeeping.kwargs, {"update_modified": False})
		self.assertTrue(sync.sales_order.flags.created_by_sync)
		sync.sales_order.save.assert_not_called()


class TestOrderLookup(IntegrationTestCase):
	def test_sales_order_loads_its_own_woocommerce_order(self):
		sync = make_sync(sales_order_name="SAL-ORD-1")
		sync.sales_order = _dict(name="SAL-ORD-1", woocommerce_server=SERVER, woocommerce_id="12")
		loaded = _dict(name=f"{SERVER}~12")

		with (
			patch.object(frappe, "get_cached_doc", return_value=_dict(enabled=1)),
			patch.object(sync_sales_orders, "load_wc_order", return_value=loaded) as load_wc_order,
		):
			sync.get_corresponding_sales_order_or_woocommerce_order()

		load_wc_order.assert_called_once_with(f"{SERVER}~12")
		self.assertIs(sync.woocommerce_order, loaded)

	def test_disabled_server_is_not_synced(self):
		sync = make_sync(sales_order_name="SAL-ORD-1")
		sync.sales_order = _dict(name="SAL-ORD-1", woocommerce_server=SERVER, woocommerce_id="12")

		with (
			patch.object(frappe, "get_cached_doc", return_value=_dict(enabled=0)),
			self.assertRaises(SyncDisabledError),
		):
			sync.get_corresponding_sales_order_or_woocommerce_order()

	def test_unlinked_sales_order_is_an_error(self):
		sync = make_sync(sales_order_name="SAL-ORD-1")
		sync.sales_order = _dict(name="SAL-ORD-1", woocommerce_server=None, woocommerce_id=None)

		with self.assertRaises(frappe.ValidationError):
			sync.get_corresponding_sales_order_or_woocommerce_order()

	def find(self, *rows):
		with patch.object(
			frappe, "get_all", return_value=[_dict(name=n, docstatus=d) for n, d in rows]
		) as get_all:
			name = find_sales_order(SERVER, 12)
		self.assertEqual(
			get_all.call_args.kwargs["filters"], {"woocommerce_server": SERVER, "woocommerce_id": "12"}
		)
		return name

	def test_the_amendment_of_a_cancelled_order_is_its_sales_order(self):
		# Newest first
		self.assertEqual(self.find(("SAL-ORD-1-1", 1), ("SAL-ORD-1", 2)), "SAL-ORD-1-1")

	def test_a_cancelled_order_is_found_so_it_is_not_made_again(self):
		self.assertEqual(self.find(("SAL-ORD-1", 2)), "SAL-ORD-1")
		self.assertIsNone(self.find())

	def test_a_product_the_shop_no_longer_has_is_left_to_the_placeholder(self):
		sync = make_sync(woocommerce_order_name=f"{SERVER}~12")
		sync.woocommerce_order = _dict(
			woocommerce_server=SERVER,
			line_items=json.dumps(
				[{"id": 1, "product_id": 10, "variation_id": 0}, {"id": 2, "product_id": 20}]
			),
		)
		with (
			patch.object(order_lines, "find_item_code", return_value=None),
			patch.object(
				order_lines, "run_item_sync", side_effect=[frappe.DoesNotExistError, (None, None)]
			) as run_item_sync,
		):
			sync.create_missing_items()

		self.assertEqual(run_item_sync.call_count, 2)

	def test_an_address_without_a_country_is_in_the_companys(self):
		sync = make_sync(woocommerce_order_name=f"{SERVER}~12")
		sync.woocommerce_order = _dict(woocommerce_server=SERVER)
		values = {
			("WooCommerce Server", SERVER, "company"): "Test Company",
			("Company", "Test Company", "country"): "Poland",
		}
		with (
			patch.object(frappe.db, "get_value", return_value=None),
			patch.object(frappe, "get_cached_value", side_effect=lambda *key: values[key]),
		):
			self.assertEqual(sync.get_country(""), "Poland")
			self.assertEqual(sync.get_country("XX"), "Poland")


class TestJobs(IntegrationTestCase):
	def enqueue(self, status, next_status=None):
		job_id = f"woocommerce_order_sync::{SERVER}~12"
		statuses = {job_id: status, f"{job_id}::next": next_status}
		with (
			patch.object(tasks_sync, "get_job_status", side_effect=statuses.get),
			patch.object(frappe, "enqueue") as enqueue,
		):
			enqueue_sales_order_sync(woocommerce_order_name=f"{SERVER}~12")
		return enqueue

	def test_jobs_get_names_and_are_deduplicated(self):
		enqueue = self.enqueue(None)

		self.assertEqual(
			enqueue.call_args.args, ("woocommerce_conduit.tasks.sync_sales_orders.run_sales_order_sync",)
		)
		kwargs = enqueue.call_args.kwargs
		self.assertEqual(kwargs["job_id"], f"woocommerce_order_sync::{SERVER}~12")
		self.assertTrue(kwargs["deduplicate"])
		self.assertTrue(kwargs["enqueue_after_commit"])
		self.assertEqual(kwargs["woocommerce_order_name"], f"{SERVER}~12")

	def test_a_waiting_job_picks_up_the_change(self):
		self.enqueue(JobStatus.QUEUED).assert_not_called()

	def test_a_started_job_doesnt_swallow_the_next_change(self):
		# Say the order's payment came in while the job of its creation ran, which read it unpaid
		enqueue = self.enqueue(JobStatus.STARTED)

		enqueue.assert_called_once()
		self.assertEqual(enqueue.call_args.kwargs["job_id"], f"woocommerce_order_sync::{SERVER}~12::next")
		self.assertEqual(enqueue.call_args.kwargs["woocommerce_order_name"], f"{SERVER}~12")
		self.assertTrue(enqueue.call_args.kwargs["enqueue_after_commit"])

	def test_two_webhooks_while_the_job_runs_queue_one_job_behind_it(self):
		# A payment's order.updated webhooks, say, while the job of the order's creation runs
		job_id = f"woocommerce_order_sync::{SERVER}~12"
		statuses = {job_id: JobStatus.STARTED}

		def enqueue(method, job_id=None, **kwargs):
			statuses[job_id] = JobStatus.QUEUED

		with (
			patch.object(tasks_sync, "get_job_status", side_effect=statuses.get),
			patch.object(frappe, "enqueue", side_effect=enqueue) as frappe_enqueue,
		):
			enqueue_sales_order_sync(woocommerce_order_name=f"{SERVER}~12")
			enqueue_sales_order_sync(woocommerce_order_name=f"{SERVER}~12")

		frappe_enqueue.assert_called_once()
		self.assertEqual(frappe_enqueue.call_args.kwargs["job_id"], f"{job_id}::next")
		# The retry of unsynced orders sees it
		with patch.object(tasks_sync, "is_job_enqueued", side_effect=lambda job: job == f"{job_id}::next"):
			self.assertTrue(tasks_sync.is_queued_or_running(job_id))

	def test_both_sides_of_an_order_share_a_lock(self):
		from_woocommerce = make_sync(woocommerce_order_name=f"{SERVER}~12")
		from_erpnext = make_sync(sales_order_name="SAL-ORD-1")

		with patch.object(
			frappe.db, "get_value", return_value=_dict(woocommerce_server=SERVER, woocommerce_id="12")
		):
			self.assertEqual(from_erpnext.get_lock_name(), from_woocommerce.get_lock_name())

		self.assertEqual(from_woocommerce.get_lock_name(), f"woocommerce_order_{SERVER}~12")

	def test_lock_name_is_a_safe_file_name(self):
		sync = make_sync(woocommerce_order_name="../shop:8080~1")
		self.assertNotIn("/", sync.get_lock_name())
		self.assertNotIn(":", sync.get_lock_name())

	def test_erpnext_writes_no_item_prices_from_what_the_sync_makes(self):
		# Everything the sync makes runs under the order's lock: its Sales Orders, amendments, the import's
		# invoices and Delivery Notes
		tick_item_price_writes(self)
		sync = make_sync(woocommerce_order_name=f"{SERVER}~12")
		seen = []
		with (
			patch.object(sync, "load_orders"),
			patch.object(sync, "get_corresponding_sales_order_or_woocommerce_order"),
		):
			sync.run_locked(lambda: seen.append(read_item_price_writes()), while_paused=True)

		self.assertEqual(seen, [[0, 0]])
		self.assertEqual(read_item_price_writes(), [1, 1])


class TestLockedSync(IntegrationTestCase):
	"""
	Two syncs of one order, say a webhook's job and the form's button, mustn't both make its Sales Order
	"""

	def run_locked(self, sync_step, commit=True, request=False, sync=None):
		events = []

		@contextmanager
		def filelock(name, timeout):
			# The order's lock, else another the sync holds (hold_lock)
			label = "" if name.startswith("woocommerce_order_") else f" {name}"
			events.append(f"lock{label}")
			try:
				yield
			finally:
				events.append(f"unlock{label}")

		sync = sync or make_sync(woocommerce_order_name=f"{SERVER}~12")
		with (
			patch.object(sync_sales_orders, "filelock", filelock),
			patch.object(sync_sales_orders, "commit_order_sync", side_effect=lambda: events.append("commit")),
			patch.object(sync, "load_orders", side_effect=lambda: events.append("load")),
			patch.object(sync, "get_corresponding_sales_order_or_woocommerce_order"),
			patch.object(frappe, "log_error"),
			patch.object(frappe, "request", MagicMock(), create=True) if request else nullcontext(),
		):
			try:
				sync.run_locked(lambda: (events.append("sync"), sync_step()), commit=commit)
			except ValueError:
				events.append("raised")
		return events

	def test_a_job_commits_inside_the_lock(self):
		# Committed first, so it reads what the sync before it committed (REPEATABLE READ keeps the snapshot of
		# the first read), and after, so the next one finds its Sales Order
		self.assertEqual(
			self.run_locked(lambda: None), ["lock", "commit", "load", "sync", "commit", "unlock"]
		)

	def test_a_sync_that_fails_commits_nothing_of_its_own(self):
		def fail():
			raise ValueError("broken")

		self.assertEqual(self.run_locked(fail), ["lock", "commit", "load", "sync", "unlock", "raised"])

	def test_a_caller_with_work_of_its_own_commits_it_itself(self):
		self.assertEqual(self.run_locked(lambda: None, commit=False), ["lock", "load", "sync", "unlock"])

	def test_a_buyers_lock_is_held_until_the_last_commit(self):
		# So the sync of the buyer's other order, waiting for it, finds the Customer this one made. It commits
		# once it holds it, to read what the sync that held it before made.
		sync = make_sync(woocommerce_order_name=f"{SERVER}~12")
		self.assertEqual(
			self.run_locked(lambda: sync.hold_lock("buyer"), sync=sync),
			["lock", "commit", "load", "sync", "lock buyer", "commit", "commit", "unlock buyer", "unlock"],
		)
		self.assertIsNone(sync.held_locks)

	def test_a_lock_held_already_is_not_taken_again(self):
		# A lock file taken twice by one process waits for itself: the move of a Sales Order whose order's tax ID
		# changed takes the tax ID's lock, and so does the lookup of the Customer it is moved to
		sync = make_sync(woocommerce_order_name=f"{SERVER}~12")
		self.assertEqual(
			self.run_locked(lambda: (sync.hold_lock("buyer"), sync.hold_lock("buyer")), sync=sync),
			["lock", "commit", "load", "sync", "lock buyer", "commit", "commit", "unlock buyer", "unlock"],
		)
		self.assertFalse(sync.held_lock_names)

	def test_a_sync_that_fails_lets_the_buyers_lock_go(self):
		sync = make_sync(woocommerce_order_name=f"{SERVER}~12")

		def fail():
			sync.hold_lock("buyer")
			raise ValueError("broken")

		self.assertEqual(
			self.run_locked(fail, sync=sync),
			["lock", "commit", "load", "sync", "lock buyer", "commit", "unlock buyer", "unlock", "raised"],
		)

	def test_an_import_commits_nothing_when_it_takes_the_buyers_lock(self):
		# It has made the order's Items by then, which go with the whole order or not at all
		importer = order_import.OrderImport(MagicMock(), f"{SERVER}~12")
		self.assertEqual(
			self.run_locked(lambda: importer.hold_lock("buyer"), sync=importer),
			["lock", "commit", "load", "sync", "lock buyer", "commit", "unlock buyer", "unlock"],
		)

	def test_nothing_is_locked_outside_a_locked_run(self):
		# The fill_order_tax_id patch, which runs alone
		sync = make_sync(woocommerce_order_name=f"{SERVER}~12")
		with patch.object(sync_sales_orders, "filelock") as filelock:
			sync.hold_lock("buyer")
		filelock.assert_not_called()

	def test_a_buyers_lock_is_by_tax_id_else_account_else_email(self):
		by_tax_id = get_buyer_lock_name(SERVER, "PL 123-456-78-83", "ann", "ann@example.com")
		# Whatever the shop and how the buyer wrote it, as the tax ID finds the Customer of any shop
		self.assertEqual(by_tax_id, get_buyer_lock_name("two.example.com", "1234567883", None, None))

		by_account = get_buyer_lock_name(SERVER, "", "ann", "ann@example.com")
		self.assertNotEqual(by_account, by_tax_id)
		# Usernames repeat across shops
		self.assertNotEqual(by_account, get_buyer_lock_name("two.example.com", "", "ann", "ann@example.com"))

		by_email = get_buyer_lock_name(SERVER, "", None, " Ann@Example.com ")
		self.assertEqual(by_email, get_buyer_lock_name("two.example.com", None, None, "ann@example.com"))
		self.assertNotIn(by_email, (by_account, by_tax_id))

		self.assertIsNone(get_buyer_lock_name(SERVER, "", None, ""))
		# A file name without personal data
		for name in (by_tax_id, by_account, by_email):
			self.assertRegex(name, r"^woocommerce_buyer_[0-9a-f]{32}$")

	def test_the_jobs_and_the_form_commit_inside_the_lock(self):
		sync = make_sync(woocommerce_order_name=f"{SERVER}~12")
		with patch.object(sync, "run_locked") as run_locked:
			sync.run()
			sync.push_status()
		self.assertEqual([call.kwargs for call in run_locked.call_args_list], [{"commit": True}] * 2)

	def test_tests_never_commit(self):
		with patch.object(frappe.db, "commit") as commit:
			commit_order_sync()
		commit.assert_not_called()

	def test_a_second_sales_order_of_the_order_is_refused_with_its_name(self):
		sync = make_sync(woocommerce_order_name=f"{SERVER}~12")
		sync.woocommerce_order = _dict(name=f"{SERVER}~12")
		new_sales_order = MagicMock(woocommerce_server=SERVER, woocommerce_id="12")
		new_sales_order.insert.side_effect = frappe.UniqueValidationError
		with (
			patch.object(sync_sales_orders, "find_sales_order", return_value="SAL-ORD-1"),
			self.assertRaises(frappe.UniqueValidationError) as refused,
		):
			sync.insert_sales_order(new_sales_order, None)
		self.assertIn("has Sales Order SAL-ORD-1 already", str(refused.exception))


class TestIntegrationsSwitch(IntegrationTestCase):
	"""
	A restored or copied site, without integrations_live, reads no shop and pushes nothing
	"""

	def off(self):
		# Unit tests get past the switch, as they mock the clients
		return (patch.object(frappe, "in_test", False), integrations_switch(0))

	def test_no_order_sync_is_queued(self):
		in_test, conf = self.off()
		with in_test, conf, patch.object(frappe, "enqueue") as enqueue:
			enqueue_sales_order_sync(woocommerce_order_name=f"{SERVER}~12")
			sync_woocommerce_orders_modified_since()
			sync_paused_orders(SERVER, "2026-10-30 10:00:00")
		enqueue.assert_not_called()

	def test_a_job_queued_before_does_nothing(self):
		sync = make_sync(woocommerce_order_name=f"{SERVER}~12")
		in_test, conf = self.off()
		with in_test, conf, patch.object(sync, "load_orders") as load_orders:
			sync.run()
			sync.push_status()
		load_orders.assert_not_called()

	def test_the_form_says_integrations_are_off(self):
		sync = make_sync(woocommerce_order_name=f"{SERVER}~12")
		in_test, conf = self.off()
		with (
			in_test,
			conf,
			patch.object(frappe, "request", MagicMock(), create=True),
			patch.object(sync, "load_orders") as load_orders,
			self.assertRaises(IntegrationsOffError),
		):
			sync.run()
		load_orders.assert_not_called()

	def test_each_skip_is_logged_once_a_job(self):
		in_test, conf = self.off()
		logger = MagicMock(level=logging.WARNING)
		with (
			in_test,
			conf,
			patch.object(frappe, "logger", return_value=logger),
			patch.object(frappe, "enqueue"),
		):
			frappe.flags.pop(SKIPPED_FLAG, None)
			for order_id in range(5):
				enqueue_sales_order_sync(woocommerce_order_name=f"{SERVER}~{order_id}")
		frappe.flags.pop(SKIPPED_FLAG, None)
		logger.warning.assert_called_once()

	def test_with_the_switch_on_orders_are_synced(self):
		with (
			patch.object(frappe, "in_test", False),
			integrations_switch(1),
			patch.object(frappe, "get_cached_value", return_value=0),
			patch.object(sync_sales_orders, "is_deleted_order", return_value=False),
			patch.object(frappe, "enqueue") as enqueue,
		):
			enqueue_sales_order_sync(woocommerce_order_name=f"{SERVER}~12")
		enqueue.assert_called_once()


class TestPausedSync(IntegrationTestCase):
	def paused(self, value=1):
		return patch.object(
			frappe,
			"get_cached_value",
			side_effect=lambda doctype, name, field: value if name == SERVER else 0,
		)

	def test_orders_of_a_paused_server_are_not_queued(self):
		with self.paused(), patch.object(frappe, "enqueue") as enqueue:
			enqueue_sales_order_sync(woocommerce_order_name=f"{SERVER}~12")
			enqueue_sales_order_sync(woocommerce_order_name="two.example.com~12")
		self.assertEqual(enqueue.call_count, 1)
		self.assertEqual(enqueue.call_args.kwargs["woocommerce_order_name"], "two.example.com~12")

	def test_paused_server_is_not_synced(self):
		sync = make_sync(woocommerce_order_name=f"{SERVER}~12")
		with self.paused(), patch.object(sync, "load_orders") as load_orders:
			sync.run()
		load_orders.assert_not_called()

	def test_sync_asked_for_in_the_form_says_it_is_paused(self):
		sync = make_sync(woocommerce_order_name=f"{SERVER}~12")
		with (
			self.paused(),
			patch.object(frappe, "request", MagicMock(), create=True),
			self.assertRaises(frappe.ValidationError),
		):
			sync.run()

	def sync_paused_orders(self, since="2026-10-30 09:00:00", kept=None, paused=False):
		"""
		Run the job enqueued when SERVER was unpaused, with the date of the pause the server keeps
		"""
		with (
			patch.object(sync_sales_orders, "is_order_sync_paused", return_value=paused),
			patch.object(frappe.db, "get_value", return_value=kept),
			patch.object(frappe.db, "set_value") as set_value,
			patch.object(
				sync_sales_orders, "get_names_of_wc_orders", return_value=[f"{SERVER}~12", f"{SERVER}~13"]
			) as get_names,
			patch.object(sync_sales_orders, "get_statuses_to_sync", return_value=["pending"]),
			patch.object(sync_sales_orders, "enqueue_sales_order_sync") as enqueue,
		):
			sync_sales_orders.sync_paused_orders(SERVER, since=since)
		return get_names, enqueue, set_value

	def test_unpausing_syncs_the_orders_of_that_server(self):
		get_names, enqueue, _set_value = self.sync_paused_orders(kept="2026-10-30 09:00:00")

		self.assertEqual(get_names.call_args.kwargs["date_time_from"], "2026-10-30 09:00:00")
		# Only that server is read, so the other shops' orders don't count against the limit of a sync
		self.assertEqual(get_names.call_args.kwargs["servers"], [SERVER])
		self.assertEqual(
			[c.kwargs["woocommerce_order_name"] for c in enqueue.call_args_list],
			[f"{SERVER}~12", f"{SERVER}~13"],
		)

	def test_the_date_of_the_pause_is_cleared_once_the_orders_are_listed(self):
		_get_names, _enqueue, set_value = self.sync_paused_orders(kept="2026-10-30 09:00:00")

		# Only while it is the date listed from, and the server isn't paused again
		set_value.assert_called_once_with(
			"WooCommerce Server",
			{"name": SERVER, "pause_order_sync": 0, "order_sync_paused_since": "2026-10-30 09:00:00"},
			"order_sync_paused_since",
			None,
			update_modified=False,
		)

	def test_a_listing_that_fails_keeps_the_date_for_the_next_try(self):
		def fail(**kwargs):
			raise ConnectionError

		with (
			patch.object(sync_sales_orders, "is_order_sync_paused", return_value=False),
			patch.object(frappe.db, "get_value", return_value="2026-10-30 09:00:00"),
			patch.object(frappe.db, "set_value") as set_value,
			patch.object(sync_sales_orders, "get_names_of_wc_orders", side_effect=fail),
			patch.object(sync_sales_orders, "get_statuses_to_sync", return_value=["pending"]),
			self.assertRaises(ConnectionError),
		):
			sync_sales_orders.sync_paused_orders(SERVER, since="2026-10-30 09:00:00")
		set_value.assert_not_called()

	def test_the_date_the_server_keeps_wins(self):
		# Paused again and unpaused before a job listed the orders: the earlier date is the one kept
		get_names, _enqueue, _set_value = self.sync_paused_orders(
			since="2026-11-02 09:00:00", kept="2026-10-30 09:00:00"
		)
		self.assertEqual(get_names.call_args.kwargs["date_time_from"], "2026-10-30 09:00:00")

	def test_a_server_paused_again_waits_for_its_next_unpausing(self):
		get_names, enqueue, set_value = self.sync_paused_orders(kept="2026-10-30 09:00:00", paused=True)

		get_names.assert_not_called()
		enqueue.assert_not_called()
		set_value.assert_not_called()

	def test_unpausing_without_a_date_does_not_sync_the_whole_shop(self):
		get_names, enqueue, set_value = self.sync_paused_orders(since=None, kept=None)

		get_names.assert_not_called()
		enqueue.assert_not_called()
		set_value.assert_not_called()

	def test_the_hourly_sync_tries_again_where_the_orders_werent_listed(self):
		servers = [_dict(name=SERVER, order_sync_paused_since="2026-10-30 09:00:00")]
		with (
			patch.object(frappe, "get_all", return_value=servers) as get_all,
			patch.object(tasks_sync, "get_job_status", return_value=None),
			patch.object(frappe, "enqueue") as enqueue,
		):
			sync_sales_orders.retry_paused_order_syncs()

		self.assertEqual(
			get_all.call_args.kwargs["filters"],
			{"enabled": 1, "pause_order_sync": 0, "order_sync_paused_since": ["is", "set"]},
		)
		enqueue.assert_called_once()
		self.assertEqual(
			enqueue.call_args.args, ("woocommerce_conduit.tasks.sync_sales_orders.sync_paused_orders",)
		)
		kwargs = enqueue.call_args.kwargs
		self.assertEqual(kwargs["job_id"], f"woocommerce_paused_orders::{SERVER}")
		self.assertEqual((kwargs["woocommerce_server"], kwargs["since"]), (SERVER, "2026-10-30 09:00:00"))

	def test_a_waiting_job_isnt_queued_again(self):
		servers = [_dict(name=SERVER, order_sync_paused_since="2026-10-30 09:00:00")]
		with (
			patch.object(frappe, "get_all", return_value=servers),
			patch.object(tasks_sync, "get_job_status", return_value=JobStatus.QUEUED),
			patch.object(frappe, "enqueue") as enqueue,
		):
			sync_sales_orders.retry_paused_order_syncs()
		enqueue.assert_not_called()


class TestHourlySync(IntegrationTestCase):
	def run_hourly(self, names):
		settings = MagicMock(wc_last_sync_date_orders="2026-10-30 09:00:00")
		seen = {}

		def get_names(**kwargs):
			seen.update(kwargs)
			# The cursor only moves once the orders are fetched
			seen["cursor_while_fetching"] = settings.wc_last_sync_date_orders
			return names

		with (
			patch.object(frappe, "get_cached_doc", return_value=settings),
			patch.object(sync_sales_orders, "now", return_value="2026-10-30 11:00:00"),
			patch.object(sync_sales_orders, "get_names_of_wc_orders", side_effect=get_names),
			patch.object(sync_sales_orders, "enqueue_sales_order_sync") as enqueue,
			patch.object(sync_sales_orders, "retry_paused_order_syncs") as retry_paused_order_syncs,
			patch.object(frappe.db, "set_single_value") as set_single_value,
		):
			sync_woocommerce_orders_modified_since()
		self.set_single_value = set_single_value
		self.retry_paused_order_syncs = retry_paused_order_syncs
		return settings, seen, enqueue

	def test_the_orders_of_a_pause_not_listed_yet_are_tried_again(self):
		self.run_hourly(names=[])
		self.retry_paused_order_syncs.assert_called_once_with()

	def test_syncs_since_the_last_run_and_moves_the_cursor(self):
		_settings, seen, enqueue = self.run_hourly(names=["a~1", "b~2"])

		self.assertEqual(seen["date_time_from"], "2026-10-30 09:00:00")
		self.assertEqual(seen["cursor_while_fetching"], "2026-10-30 09:00:00")
		self.assertEqual(
			[c.kwargs for c in enqueue.call_args_list],
			[
				{"woocommerce_order_name": "a~1"},
				{"woocommerce_order_name": "b~2"},
			],
		)
		# The time before fetching, so nothing modified in the meantime is skipped
		self.set_single_value.assert_called_once_with(
			"WooCommerce Settings", "wc_last_sync_date_orders", "2026-10-30 11:00:00"
		)

	def test_failed_fetch_keeps_the_cursor(self):
		settings = MagicMock(wc_last_sync_date_orders="2026-10-30 09:00:00")
		with (
			patch.object(frappe, "get_cached_doc", return_value=settings),
			patch.object(sync_sales_orders, "get_names_of_wc_orders", side_effect=ConnectionError),
			patch.object(sync_sales_orders, "enqueue_sales_order_sync") as enqueue,
			patch.object(frappe.db, "set_single_value") as set_single_value,
			self.assertRaises(ConnectionError),
		):
			sync_woocommerce_orders_modified_since()

		set_single_value.assert_not_called()
		enqueue.assert_not_called()

	def test_orders_the_webhook_synced_already_are_left_out(self):
		records = [
			{"name": "a~1", "woocommerce_date_modified": "2026-10-30T10:00:00"},
			{"name": "a~2", "woocommerce_date_modified": "2026-10-30T10:30:00"},
			{"name": "a~3", "woocommerce_date_modified": "2026-10-30T10:00:00"},
		]
		sales_orders = [
			# Synced by the webhook
			_dict(woocommerce_id="1", woocommerce_last_sync_hash=datetime(2026, 10, 30, 10, 0, 0)),
			# Changed again since
			_dict(woocommerce_id="2", woocommerce_last_sync_hash=datetime(2026, 10, 30, 10, 0, 0)),
		]
		with patch.object(frappe, "get_all", return_value=sales_orders):
			self.assertEqual(get_changed_order_names(records), ["a~2", "a~3"])


class TestStatusMap(IntegrationTestCase):
	def test_core_statuses_have_defaults(self):
		rows = {row["woocommerce_status"]: row for row in get_default_status_rows()}

		self.assertEqual(ticked(rows["checkout-draft"]), {ACTION_SKIP})
		self.assertEqual(ticked(rows["pending"]), SUBMIT)
		self.assertEqual(ticked(rows["failed"]), {ACTION_CANCEL})
		# An order first seen completed is for a WooCommerce Order Import
		self.assertEqual(ticked(rows["completed"]), set())
		self.assertEqual(ticked(rows["on-hold"]), SUBMIT_HOLD)
		self.assertEqual(ticked(rows["processing"]), SUBMIT)
		self.assertEqual(ticked(rows["cancelled"]), {ACTION_CANCEL})
		self.assertEqual(ticked(rows["refunded"]), {ACTION_CLOSE})
		self.assertEqual(rows["completed"]["push_from_erpnext_status"], "Completed")
		# Billed, as an invoice is made once the order is paid
		self.assertEqual(rows["processing"]["push_from_erpnext_status"], "To Deliver")
		self.assertEqual(rows["cancelled"]["push_from_erpnext_status"], "Cancelled")

	def test_statuses_of_the_shop_are_added(self):
		live = {"wc-processing": "Being processed", "ready-pickup": "Ready for pickup"}
		rows = {row["woocommerce_status"]: row for row in get_default_status_rows(live)}

		# A plugin status does nothing until the user decides what it means
		self.assertEqual(ticked(rows["ready-pickup"]), set())
		self.assertEqual(rows["ready-pickup"]["woocommerce_status_label"], "Ready for pickup")
		# The core status keeps its actions, with the name of the shop
		self.assertEqual(rows["processing"]["woocommerce_status_label"], "Being processed")
		self.assertEqual(ticked(rows["processing"]), SUBMIT)

	def test_existing_rows_are_not_added_again(self):
		rows = get_default_status_rows({"ready-pickup": "Ready"}, existing=["wc-pending", "ready-pickup"])
		slugs = [row["woocommerce_status"] for row in rows]
		self.assertNotIn("pending", slugs)
		self.assertNotIn("ready-pickup", slugs)
		self.assertIn("processing", slugs)

	def test_status_slug_is_normalised(self):
		self.assertEqual(normalise_status("wc-processing"), "processing")
		self.assertEqual(normalise_status(" processing "), "processing")
		self.assertEqual(normalise_status(None), "")

	def test_new_server_starts_with_the_defaults(self):
		server = make_server(rows=[])
		server.before_insert()
		self.assertEqual(
			[row.woocommerce_status for row in server.sales_order_status_map],
			[row["woocommerce_status"] for row in get_default_status_rows()],
		)

	def test_existing_map_is_kept_on_insert(self):
		server = make_server(rows=[{"woocommerce_status": "pending", ACTION_SKIP: 1}])
		server.before_insert()
		self.assertEqual(len(server.sales_order_status_map), 1)

	def test_lookup_by_status(self):
		server = make_server()
		self.assertEqual(server.get_order_status_row("wc-on-hold").get_actions(), SUBMIT_HOLD)
		self.assertIsNone(server.get_order_status_row("quote-sent"))
		self.assertEqual(server.get_push_row("Completed").woocommerce_status, "completed")
		self.assertEqual(server.get_push_row("To Deliver").woocommerce_status, "processing")
		self.assertIsNone(server.get_push_row("To Bill"))
		self.assertIsNone(server.get_push_row(None))

	def test_default_map_is_valid(self):
		make_server().validate_so_status_map()

	def test_actions_that_go_together_are_valid(self):
		for actions in (SUBMIT, {ACTION_HOLD}, SUBMIT_HOLD, set()):
			rows = [{"woocommerce_status": "processing", **dict.fromkeys(actions, 1)}]
			make_server(rows).validate_so_status_map()

	def test_cancel_close_and_skip_are_ticked_alone(self):
		for actions in (
			{ACTION_CANCEL, ACTION_SUBMIT},
			{ACTION_CLOSE, ACTION_HOLD},
			{ACTION_SKIP, ACTION_HOLD},
			{ACTION_CANCEL, ACTION_CLOSE},
		):
			rows = [{"woocommerce_status": "processing", **dict.fromkeys(actions, 1)}]
			with self.assertRaises(frappe.ValidationError, msg=actions):
				make_server(rows).validate_so_status_map()

	def test_statuses_of_orders_that_go_on_are_active(self):
		server = make_server()
		for status in ("pending", "processing", "on-hold", "completed"):
			self.assertTrue(is_active_status(server.get_order_status_row(status)), status)
		for status in ("checkout-draft", "failed", "cancelled", "refunded", "trash"):
			self.assertFalse(is_active_status(server.get_order_status_row(status)), status)
		# A status the map doesn't know leaves ERPNext as it is
		self.assertFalse(is_active_status(server.get_order_status_row("quote-sent")))

	def test_a_status_can_only_be_in_the_map_once(self):
		rows = [
			{"woocommerce_status": "completed", ACTION_SKIP: 1},
			{"woocommerce_status": "wc-completed", ACTION_SKIP: 1},
		]
		with self.assertRaises(frappe.ValidationError):
			make_server(rows).validate_so_status_map()

	def test_a_sales_order_status_is_pushed_as_one_status(self):
		rows = [
			{"woocommerce_status": "completed", ACTION_SKIP: 1, "push_from_erpnext_status": "Completed"},
			{"woocommerce_status": "delivered", ACTION_SKIP: 1, "push_from_erpnext_status": "Completed"},
		]
		with self.assertRaises(frappe.ValidationError):
			make_server(rows).validate_so_status_map()

	def test_statuses_of_the_gateway_and_on_hold_are_not_pushed(self):
		# On hold is a person's stop in the shop
		for status in ("pending", "failed", "on-hold", "checkout-draft"):
			rows = [{"woocommerce_status": status, ACTION_SKIP: 1, "push_from_erpnext_status": "To Bill"}]
			with self.assertRaises(frappe.ValidationError, msg=status):
				make_server(rows).validate_so_status_map()

	def test_processing_can_be_pushed_from_any_sales_order_status(self):
		rows = [{"woocommerce_status": "processing", ACTION_SUBMIT: 1, "push_from_erpnext_status": "To Bill"}]
		make_server(rows).validate_so_status_map()
		make_server().validate_so_status_map()


class TestCreatingOrders(IntegrationTestCase):
	def sync_new_order(self, status, rows=None):
		sync = make_sync(woocommerce_order_name=f"{SERVER}~12")
		sync.woocommerce_order = _dict(
			status=status, woocommerce_server=SERVER, woocommerce_date_modified="2026-10-30T10:00:00"
		)
		with (
			patch.object(frappe, "get_cached_doc", return_value=make_server(rows)),
			patch.object(sync, "create_sales_order") as create_sales_order,
		):
			sync.sync_wc_order_with_erpnext_order()
		return create_sales_order

	def test_orders_that_mean_nothing_are_not_created(self):
		# Making a Sales Order also makes a Customer, Address and Contact, so none of these is
		for status in ("checkout-draft", "failed", "cancelled", "trash", "refunded", "quote-sent"):
			self.sync_new_order(status).assert_not_called()

	def test_only_submit_creates_an_order(self):
		# A status that ticks nothing only acts on a Sales Order that exists
		rows = [{"woocommerce_status": "processing"}]
		self.sync_new_order("processing", rows).assert_not_called()

	def test_orders_that_are_wanted_are_created(self):
		self.sync_new_order("pending").assert_called_once_with(SUBMIT)
		self.sync_new_order("processing").assert_called_once_with(SUBMIT)
		self.sync_new_order("on-hold").assert_called_once_with(SUBMIT_HOLD)

	def test_an_order_first_seen_completed_is_for_an_order_import(self):
		# The import makes it with its invoice and payment, which the sync never makes
		self.sync_new_order("completed").assert_not_called()

		# Unless a person ticks Submit, which makes the Sales Order alone
		rows = [{"woocommerce_status": "completed", ACTION_SUBMIT: 1}]
		self.sync_new_order("completed", rows).assert_called_once_with(SUBMIT)

	def test_order_seen_before_is_not_new(self):
		sync = make_sync(woocommerce_order_name=f"{SERVER}~12")
		sync.sales_order = MagicMock(woocommerce_last_sync_hash="2026-10-30 10:00:00")
		sync.woocommerce_order = _dict(
			status="processing", woocommerce_server=SERVER, woocommerce_date_modified="2026-10-30T10:00:00"
		)
		with (
			patch.object(frappe, "get_cached_doc", return_value=make_server()),
			patch.object(sync, "create_sales_order") as create_sales_order,
			patch.object(sync, "update_sales_order") as update_sales_order,
		):
			sync.sync_wc_order_with_erpnext_order()
		create_sales_order.assert_not_called()
		# WooCommerce didn't change it since
		update_sales_order.assert_not_called()


class TestPullingStatus(IntegrationTestCase):
	def pull(self, previous_status, status, actions, error=None):
		sync = make_sync(woocommerce_order_name=f"{SERVER}~12")
		calls = []
		sync.sales_order = MagicMock(
			docstatus=1,
			woocommerce_status=previous_status,
			woocommerce_customer_note=None,
			woocommerce_payment_method="Card",
			flags=_dict(),
		)

		def db_set(values, **kwargs):
			calls.append("save")
			for fieldname, value in values.items():
				setattr(sync.sales_order, fieldname, value)

		sync.sales_order.db_set.side_effect = db_set
		sync.woocommerce_order = _dict(
			status=status,
			customer_note=None,
			payment_method_title="Card",
			payment_method="stripe",
			woocommerce_date_modified="2026-10-30T10:00:00",
		)
		with (
			patch.object(frappe, "get_cached_doc", return_value=make_server()),
			patch.object(
				sync,
				"apply_status_actions",
				side_effect=error or (lambda actions, active=False: calls.append(actions)),
			),
			patch.object(sync, "update_sales_order_items", side_effect=lambda: calls.append("lines")),
			patch.object(sync_sales_orders, "clear_status_push_due") as clear_status_push_due,
			patch.object(frappe, "log_error"),
		):
			sync.update_sales_order(actions)
		sync.cleared = clear_status_push_due
		return sync, calls

	def test_status_is_stored_as_the_slug(self):
		sync, _calls = self.pull("pending", "wc-processing", SUBMIT)
		self.assertEqual(sync.sales_order.woocommerce_status, "processing")

	def test_action_follows_the_lines_when_the_status_changed(self):
		_sync, calls = self.pull("pending", "processing", SUBMIT)
		self.assertEqual(calls, ["save", "lines", SUBMIT])

	def test_lines_of_a_cancelled_order_are_left(self):
		_sync, calls = self.pull("pending", "failed", {ACTION_CANCEL})
		self.assertEqual(calls, ["save", {ACTION_CANCEL}])

	def test_action_is_not_repeated_for_other_changes(self):
		# The note of an order was edited: a hold put on the Sales Order in ERPNext must stay
		_sync, calls = self.pull("processing", "processing", SUBMIT)
		self.assertEqual(calls, ["save", "lines"])

	def test_a_status_the_sales_order_cannot_follow_is_flagged_and_the_pull_stays(self):
		# Say a submitted proforma of another app links the Sales Order, and that app doesn't cancel it
		error = frappe.LinkExistsError("Cannot cancel because Proforma Invoice PRO-1 is linked")
		sync, calls = self.pull("pending", "cancelled", {ACTION_CANCEL}, error=error)

		# The new status and the sync hash are written, so the order isn't pulled again for nothing, and then
		# the flag
		self.assertEqual(calls, ["save", "save"])
		self.assertEqual(sync.sales_order.woocommerce_status, "cancelled")
		self.assertTrue(sync.sales_order.woocommerce_last_sync_hash)
		issue = sync.sales_order.woocommerce_sync_issue
		self.assertIn("Its status in WooCommerce is now cancelled", issue)
		self.assertIn("PRO-1", issue)
		self.assertTrue(sync.sales_order.woocommerce_finance_issue)
		sync.sales_order.reload.assert_called_once()

	def test_a_status_the_shop_gave_wins_over_one_still_to_be_pushed(self):
		# Staff completed the order in wp-admin after the Sales Order's push failed: the next pass mustn't push
		# the Sales Order's older status over it
		sync, _calls = self.pull("processing", "completed", frozenset())
		sync.cleared.assert_called_once_with(sync.sales_order)

		# A note added keeps it owed
		sync, _calls = self.pull("processing", "processing", SUBMIT)
		sync.cleared.assert_not_called()


class TestStatusActions(IntegrationTestCase):
	def make(self, invoices=(), payment_entries=(), **values):
		sync = make_sync(woocommerce_order_name=f"{SERVER}~12")
		sync.get_invoices = MagicMock(return_value=list(invoices))
		sync.get_payment_entries = MagicMock(return_value=list(payment_entries))
		sync.sales_order = MagicMock(
			**{
				"docstatus": 1,
				"status": "To Deliver and Bill",
				"per_delivered": 0,
				"per_billed": 0,
				"advance_paid": 0,
				"woocommerce_sync_issue": None,
				"flags": _dict(),
				**values,
			}
		)
		sync.sales_order.name = "SAL-ORD-1"
		return sync

	def test_changes_are_not_pushed_back(self):
		sync = self.make()
		sync.apply_status_actions(frozenset())
		self.assertTrue(sync.sales_order.flags.created_by_sync)

	def test_hold_and_resume(self):
		sync = self.make()
		sync.apply_status_actions(SUBMIT_HOLD)
		sync.sales_order.update_status.assert_called_once_with("On Hold")

		sync = self.make(status="On Hold")
		sync.apply_status_actions(SUBMIT_HOLD, active=True)
		sync.sales_order.update_status.assert_not_called()
		sync.apply_status_actions(SUBMIT, active=True)
		sync.sales_order.update_status.assert_called_once_with("Draft")

	def test_resume_leaves_an_order_that_is_not_on_hold(self):
		sync = self.make()
		sync.apply_status_actions(SUBMIT, active=True)
		sync.sales_order.update_status.assert_not_called()

	def test_an_active_status_that_ticks_nothing_lifts_a_hold(self):
		# Completed, whose Invoice and Deliver lifted it before they left the map
		sync = self.make(status="On Hold")
		sync.apply_status_actions(frozenset(), active=True)
		sync.sales_order.update_status.assert_called_once_with("Draft")

	def test_hold_without_submit(self):
		sync = self.make()
		sync.apply_status_actions({ACTION_HOLD})
		sync.sales_order.update_status.assert_called_once_with("On Hold")

	def test_close(self):
		sync = self.make()
		with patch.object(order_status, "get_open_stock_reservations", return_value=[]):
			sync.apply_status_actions({ACTION_CLOSE})
		sync.sales_order.update_status.assert_called_once_with("Closed")
		sync.sales_order.cancel_stock_reservation_entries.assert_not_called()

	def test_a_sales_order_that_reserves_stock_is_unreserved_before_it_is_closed(self):
		# ERPNext refuses to close it while it reserves stock
		sync = self.make()
		with patch.object(order_status, "get_open_stock_reservations", return_value=["MAT-SRE-1"]) as get:
			sync.apply_status_actions({ACTION_CLOSE})

		get.assert_called_once_with("SAL-ORD-1")
		self.assertEqual(
			[
				c
				for c in sync.sales_order.mock_calls
				if c[0] in ("cancel_stock_reservation_entries", "update_status")
			],
			[
				call.cancel_stock_reservation_entries(sre_list=["MAT-SRE-1"], notify=False),
				call.update_status("Closed"),
			],
		)

	def test_only_the_reservations_that_hold_stock_are_cancelled(self):
		def reserve(name, voucher_no="SAL-ORD-SRE-1", docstatus=1, delivered=0):
			frappe.get_doc(
				{
					"doctype": "Stock Reservation Entry",
					"name": name,
					"voucher_type": "Sales Order",
					"voucher_no": voucher_no,
					"reserved_qty": 5,
					"delivered_qty": delivered,
					"docstatus": docstatus,
				}
			).db_insert()

		reserve("SRE-TEST-HOLDS")
		reserve("SRE-TEST-PART", delivered=2)
		reserve("SRE-TEST-DELIVERED", delivered=5)
		reserve("SRE-TEST-CANCELLED", docstatus=2)
		reserve("SRE-TEST-OTHER", voucher_no="SAL-ORD-SRE-2")

		self.assertEqual(
			sorted(order_status.get_open_stock_reservations("SAL-ORD-SRE-1")),
			["SRE-TEST-HOLDS", "SRE-TEST-PART"],
		)

	def test_skip_and_unknown_statuses_leave_the_order(self):
		# Skip isn't active, and an empty set without a row is a status the map doesn't know
		for actions in ({ACTION_SKIP}, frozenset()):
			sync = self.make(status="On Hold")
			sync.apply_status_actions(actions)
			sync.sales_order.update_status.assert_not_called()

	def test_unpaid_order_is_cancelled(self):
		sync = self.make()
		sync.apply_status_actions({ACTION_CANCEL})
		sync.sales_order.cancel.assert_called_once()
		sync.sales_order.update_status.assert_not_called()

	def test_an_order_on_hold_is_cancelled_too(self):
		sync = self.make(status="On Hold")
		sync.apply_status_actions({ACTION_CANCEL})
		sync.sales_order.cancel.assert_called_once()

	def test_an_order_with_an_invoice_a_payment_or_a_delivery_is_closed_and_flagged(self):
		# An invoice is a person's, made when its payment was processed, so the sync cancels or deletes none.
		# ERPNext wouldn't cancel the order while a draft bills it either.
		for values in (
			{"invoices": [invoice_row(docstatus=0)]},
			{"invoices": [invoice_row()], "per_billed": 100},
			{"invoices": [invoice_row(is_return=1)]},
			{"payment_entries": ["ACC-PAY-1"]},
			{"per_delivered": 50},
			{"advance_paid": 50},
		):
			with self.subTest(values):
				sync = self.make(**values)
				with (
					patch.object(frappe, "get_doc") as get_doc,
					patch.object(order_status, "get_open_stock_reservations", return_value=[]),
				):
					sync.apply_status_actions({ACTION_CANCEL})

				get_doc.assert_not_called()
				sync.sales_order.cancel.assert_not_called()
				sync.sales_order.update_status.assert_called_once_with("Closed")
				sync.sales_order.db_set.assert_called_once()
				self.assertTrue(flagged_issue(sync.sales_order))
				self.assertTrue(flagged_as_finance(sync.sales_order))

	def test_an_order_something_was_made_from_is_closed_and_flagged(self):
		# Frappe won't cancel a Sales Order that a submitted document links to
		sync = self.make()
		with (
			patch.object(order_status, "get_made_from", return_value=["Pick List PL-1"]) as get_made_from,
			patch.object(order_status, "get_open_stock_reservations", return_value=[]),
		):
			sync.apply_status_actions({ACTION_CANCEL})

		get_made_from.assert_called_once_with("SAL-ORD-1")
		sync.sales_order.cancel.assert_not_called()
		sync.sales_order.update_status.assert_called_once_with("Closed")
		self.assertIn("Pick List PL-1", flagged_issue(sync.sales_order))
		self.assertTrue(flagged_as_finance(sync.sales_order))

	def test_what_was_made_from_an_order_is_what_is_submitted(self):
		frappe.db.savepoint("made_from")
		self.addCleanup(frappe.db.rollback, save_point="made_from")
		for doctype, parenttype, parent, fieldname, docstatus in (
			("Pick List Item", "Pick List", "_Test WC PL", "sales_order", 1),
			("Purchase Order Item", "Purchase Order", "_Test WC PO", "sales_order", 0),
			("Sales Invoice Item", "Sales Invoice", "_Test WC SI", "sales_order", 1),
		):
			frappe.get_doc(
				{
					"doctype": doctype,
					"name": f"{parent} row",
					"parent": parent,
					"parenttype": parenttype,
					"parentfield": "items",
					fieldname: "_Test WC SO-R04",
					"docstatus": docstatus,
				}
			).db_insert()

		# A draft doesn't keep Frappe from cancelling it, and invoices are looked at before
		self.assertEqual(order_status.get_made_from("_Test WC SO-R04"), ["Pick List _Test WC PL"])

	def test_a_closed_order_stays_closed(self):
		# ERPNext won't cancel a closed Sales Order
		sync = self.make(status="Closed")
		sync.apply_status_actions({ACTION_CANCEL})

		sync.sales_order.cancel.assert_not_called()
		sync.sales_order.update_status.assert_not_called()
		self.assertTrue(flagged_issue(sync.sales_order))
		self.assertTrue(flagged_as_finance(sync.sales_order))


class TestPushingStatus(IntegrationTestCase):
	def make_sales_order(self, **values):
		sales_order = MagicMock(
			**{
				"docstatus": 1,
				"status": "Completed",
				"woocommerce_server": SERVER,
				"woocommerce_id": "12",
				"woocommerce_status": "processing",
				"woocommerce_last_sync_hash": datetime(2026, 10, 30, 10, 0, 0),
				"woocommerce_status_push_due": 1,
				"woocommerce_status_push_due_since": datetime(2026, 10, 30, 9, 0, 0),
				"amended_from": None,
				"flags": _dict(),
				**values,
			}
		)
		# MagicMock takes a name for its own
		sales_order.name = "SAL-ORD-1"
		# Read as a Document reads them
		fields = {"amended_from", "woocommerce_status_push_due_since", *values}
		sales_order.get.side_effect = lambda key, default=None: (
			getattr(sales_order, key) if key in fields else default
		)
		return sales_order

	def test_status_to_push(self):
		with patch.object(frappe, "get_cached_doc", return_value=make_server()):
			self.assertEqual(get_status_to_push(self.make_sales_order()), "completed")
			# Already there
			self.assertIsNone(get_status_to_push(self.make_sales_order(woocommerce_status="completed")))
			# Not a status that is pushed
			self.assertIsNone(get_status_to_push(self.make_sales_order(status="To Bill")))
			# Not linked
			self.assertIsNone(get_status_to_push(self.make_sales_order(woocommerce_id=None)))
			# In the trash, or deleted: a status would take it out of the trash
			self.assertIsNone(get_status_to_push(self.make_sales_order(woocommerce_status="trash")))

	def test_a_billed_order_is_set_to_processing_over_any_status_but_on_hold(self):
		with patch.object(frappe, "get_cached_doc", return_value=make_server()):
			# A failed order that was paid after all, and the shop's own statuses, are overwritten too
			for wc_status in ("pending", "failed", "przedsprzedaz"):
				sales_order = self.make_sales_order(status="To Deliver", woocommerce_status=wc_status)
				self.assertEqual(get_status_to_push(sales_order), "processing", wc_status)

	def test_nothing_is_pushed_over_an_order_on_hold(self):
		# A person's stop in the shop, which only the shop lifts: a Sales Order resumed or paid in ERPNext, or
		# whose hold failed, doesn't push its status over it
		with patch.object(frappe, "get_cached_doc", return_value=make_server()):
			for values in (
				{"status": "To Deliver"},
				{"status": "Completed"},
				{"status": "On Hold", "advance_paid": 1230.0, "grand_total": 1230.0},
				{"status": "Cancelled", "docstatus": 2},
			):
				for wc_status in ("on-hold", "wc-on-hold"):
					sales_order = self.make_sales_order(woocommerce_status=wc_status, **values)
					self.assertIsNone(get_status_to_push(sales_order), (wc_status, values))

	def test_pushing_can_be_switched_off(self):
		with patch.object(frappe, "get_cached_doc", return_value=make_server(push=False)):
			self.assertIsNone(get_status_to_push(self.make_sales_order()))

	def test_an_amendment_of_a_cancelled_order_pushes_nothing(self):
		# Its cancel was pushed, or the shop cancelled it, and amend copied the status: the shop restocked the
		# goods and told the customer, so a person makes the order go on there, if it does
		with patch.object(frappe, "get_cached_doc", return_value=make_server()):
			for wc_status in ("cancelled", "wc-cancelled"):
				amendment = self.make_sales_order(
					status="To Deliver", woocommerce_status=wc_status, amended_from="SAL-ORD-1"
				)
				self.assertIsNone(get_status_to_push(amendment), wc_status)
			# Only an amendment: a Sales Order paid after its order was cancelled pushes what it always did
			self.assertEqual(
				get_status_to_push(
					self.make_sales_order(status="To Deliver", woocommerce_status="cancelled")
				),
				"processing",
			)
			# An amendment whose order goes on pushes as any Sales Order does
			self.assertEqual(
				get_status_to_push(
					self.make_sales_order(
						status="To Deliver", woocommerce_status="pending", amended_from="SAL-ORD-1"
					)
				),
				"processing",
			)

	def test_a_persons_amendment_of_a_cancelled_order_is_flagged(self):
		def amendment(**values):
			return _dict(
				{
					"doctype": "Sales Order",
					"amended_from": "SAL-ORD-1",
					"woocommerce_server": SERVER,
					"woocommerce_id": "12",
					"woocommerce_status": "cancelled",
					"woocommerce_sync_issue": "Totals differ",
					"woocommerce_sync_issue_checked_on": "2026-10-30 10:00:00",
					"flags": _dict(),
					**values,
				}
			)

		with patch.object(frappe, "get_cached_doc", return_value=make_server()):
			doc = amendment()
			flag_amendment_of_cancelled_order(doc)
			self.assertIn("Totals differ; Its order is cancelled in WooCommerce", doc.woocommerce_sync_issue)
			self.assertIn("set the order's status in the shop", doc.woocommerce_sync_issue)
			# A person has to see it, and the shop may have given the money back
			self.assertIsNone(doc.woocommerce_sync_issue_checked_on)
			self.assertEqual(doc.woocommerce_finance_issue, 1)

			for values in (
				# The sync's own, of an order that came back, takes the order's status at once
				{"flags": _dict(created_by_sync=True)},
				# Amended within CANCELLED_PUSH_DELAY: the cancel was never pushed
				{"woocommerce_status": "processing"},
				# Not of an order
				{"woocommerce_id": None},
			):
				doc = amendment(**values)
				flag_amendment_of_cancelled_order(doc)
				self.assertEqual(doc.woocommerce_sync_issue, "Totals differ", values)
				self.assertIsNone(doc.get("woocommerce_finance_issue"), values)
			# A Sales Order made, not amended
			doc = amendment()
			doc.amended_from = None
			flag_amendment_of_cancelled_order(doc)
			self.assertEqual(doc.woocommerce_sync_issue, "Totals differ")

		self.assertIn(
			"woocommerce_conduit.tasks.order_status.flag_amendment_of_cancelled_order",
			frappe.get_hooks("doc_events")["Sales Order"]["before_insert"],
		)

	def run_hook(self, doc, switch=1):
		"""
		Run the on_change hook of the Sales Order, and return what it marked and enqueued
		"""
		with (
			patch.object(frappe, "in_test", False),
			integrations_switch(switch),
			patch.object(frappe, "get_cached_doc", return_value=make_server()),
			patch.object(order_status, "mark_status_push_due") as mark,
			patch.object(order_status, "enqueue_after_commit_unless_queued") as enqueue,
		):
			enqueue_status_push_from_hook(doc)
		return mark, enqueue

	def test_hook_marks_the_push_due_and_enqueues_a_job_by_name(self):
		doc = self.make_sales_order()
		mark, enqueue = self.run_hook(doc)

		mark.assert_called_once_with(doc)
		enqueue.assert_called_once_with(
			STATUS_PUSH_METHOD,
			"woocommerce_order_status::SAL-ORD-1",
			queue="long",
			timeout=300,
			sales_order_name="SAL-ORD-1",
		)

	def test_hook_leaves_the_push_of_a_cancel_to_the_pass(self):
		# A person cancels a Sales Order to amend it as often as for good
		doc = self.make_sales_order(docstatus=2, status="Cancelled")
		mark, enqueue = self.run_hook(doc)

		mark.assert_called_once_with(doc)
		enqueue.assert_not_called()

	def test_hook_owes_a_push_only_for_a_change_of_status(self):
		# ERPNext writes what was paid, billed and delivered on the Sales Order with db_set, which runs its
		# on_change: a payment on a To Deliver Sales Order whose order is completed, or in a status of the
		# shop's own, mustn't push processing over it
		for wc_status in ("completed", "przedsprzedaz"):
			doc = self.make_sales_order(status="To Deliver", woocommerce_status=wc_status)
			doc.get_doc_before_save.return_value = _dict(status="To Deliver", docstatus=1)
			mark, enqueue = self.run_hook(doc)
			mark.assert_not_called()
			enqueue.assert_not_called()

		# Its status changed: by a person, or by ERPNext's set_status after an invoice
		for before in (
			_dict(status="To Deliver and Bill", docstatus=1),
			_dict(status="Draft", docstatus=0),
			None,
		):
			doc = self.make_sales_order(status="To Deliver", woocommerce_status="completed")
			doc.get_doc_before_save.return_value = before
			mark, enqueue = self.run_hook(doc)
			mark.assert_called_once_with(doc)
			enqueue.assert_called_once()

	def test_hook_pushes_nothing_while_integrations_are_off(self):
		mark, enqueue = self.run_hook(self.make_sales_order(), switch=0)
		mark.assert_not_called()
		enqueue.assert_not_called()

	def test_a_push_is_queued_behind_one_that_has_started(self):
		# An invoice and a Delivery Note submitted one after the other: the push of the delivered status is
		# queued while that of the invoiced one runs, as it may have read the status before
		for status, enqueued in ((JobStatus.STARTED, True), (JobStatus.QUEUED, False), (None, True)):
			with (
				self.subTest(status=status),
				patch.object(tasks_sync, "get_job_status", return_value=status),
				patch.object(frappe, "enqueue") as enqueue,
			):
				enqueue_status_push("SAL-ORD-1")
			self.assertEqual(enqueue.called, enqueued)
			if enqueued:
				self.assertEqual(enqueue.call_args.kwargs["sales_order_name"], "SAL-ORD-1")
				# A second job can't take the id the started one holds
				self.assertEqual("job_id" in enqueue.call_args.kwargs, status != JobStatus.STARTED)

	def test_a_push_owed_for_a_newer_status_stays_owed(self):
		# The push of the invoiced status ends after the Delivery Note gave the Sales Order another: only a
		# Sales Order that still has the status it was read with is cleared
		doc = self.make_sales_order(status="To Deliver")
		with patch.object(frappe.db, "set_value") as set_value:
			clear_status_push_due(doc)
		set_value.assert_called_once_with(
			"Sales Order",
			{"name": "SAL-ORD-1", "docstatus": 1, "status": "To Deliver"},
			{"woocommerce_status_push_due": 0, "woocommerce_status_push_due_since": None},
			update_modified=False,
		)
		self.assertEqual(doc.woocommerce_status_push_due, 0)
		self.assertIsNone(doc.woocommerce_status_push_due_since)
		# Nothing to write for one read without it
		with patch.object(frappe.db, "set_value") as set_value:
			clear_status_push_due(doc)
		set_value.assert_not_called()

	def test_an_amendment_owes_none_of_the_pushes_it_copies(self):
		doc = _dict(woocommerce_status_push_due=1, woocommerce_status_push_due_since=datetime(2026, 10, 30))
		reset_status_push_due(doc)
		self.assertEqual(doc.woocommerce_status_push_due, 0)
		self.assertIsNone(doc.woocommerce_status_push_due_since)
		self.assertIn(
			"woocommerce_conduit.tasks.order_status.reset_status_push_due",
			frappe.get_hooks("doc_events")["Sales Order"]["before_insert"],
		)

	def test_hook_ignores_changes_made_by_the_sync_and_drafts(self):
		for values in ({"flags": _dict(created_by_sync=True)}, {"docstatus": 0}, {"status": "To Bill"}):
			doc = self.make_sales_order(**values)
			doc.name = "SAL-ORD-1"
			with (
				patch.object(frappe, "in_test", False),
				patch.object(frappe, "get_cached_doc", return_value=make_server()),
				patch.object(frappe, "enqueue") as enqueue,
			):
				enqueue_status_push_from_hook(doc)
			enqueue.assert_not_called()

	def test_hook_pushes_nothing_while_an_order_import_runs(self):
		# ERPNext changes the status of an imported Sales Order on a copy without the sync's flag, and the
		# shop's old orders must stay as they are
		doc = self.make_sales_order()
		doc.name = "SAL-ORD-1"
		with (
			patch.object(frappe, "in_test", False),
			patch.dict(frappe.flags, {"woocommerce_order_import": True}),
			patch.object(frappe, "get_cached_doc", return_value=make_server()),
			patch.object(frappe, "enqueue") as enqueue,
		):
			enqueue_status_push_from_hook(doc)
		enqueue.assert_not_called()

	def push(
		self,
		wc_status="processing",
		wc_modified="2026-10-30T10:00:00",
		replaced=False,
		pulled_status=None,
		server=None,
		**sales_order_values,
	):
		"""
		Push the Sales Order's status. A pull, when WooCommerce changed the order meanwhile, gives the Sales
		Order the shop's status and date, as the real one does, but for a cancelled Sales Order, whose status the
		pull leaves (`pulled_status`).
		"""
		sync = make_sync(sales_order_name="SAL-ORD-1")
		sync.sales_order = self.make_sales_order(**sales_order_values)
		sync.woocommerce_order = MagicMock(
			status=wc_status, woocommerce_date_modified=wc_modified, flags=_dict()
		)

		def save():
			# WooCommerce answers with the date it changed the order
			sync.woocommerce_order.woocommerce_date_modified = "2026-10-30T10:05:00"

		sync.woocommerce_order.save.side_effect = save

		def pull():
			sync.sales_order.woocommerce_status = pulled_status or wc_status
			sync.sales_order.woocommerce_last_sync_hash = get_datetime(wc_modified)

		with (
			patch.object(frappe, "get_cached_doc", return_value=server or make_server()),
			patch.object(sync, "sync_wc_order_with_erpnext_order", side_effect=pull) as pull,
			patch.object(sync_sales_orders, "has_replacement", return_value=replaced),
			patch.object(sync_sales_orders, "clear_status_push_due") as clear,
			patch.object(sync_sales_orders, "now_datetime", return_value=datetime(2026, 10, 30, 10, 10, 0)),
		):
			sync.push_status_to_woocommerce()
		sync.cleared = clear
		return sync, pull

	def test_status_is_pushed_and_its_date_kept(self):
		sync, pull = self.push()

		self.assertEqual(sync.woocommerce_order.status, "completed")
		sync.woocommerce_order.save.assert_called_once()
		pull.assert_not_called()
		values = sync.sales_order.db_set.call_args.args[0]
		self.assertEqual(values["woocommerce_status"], "completed")
		# So the next pull sees nothing new
		self.assertEqual(values["woocommerce_last_sync_hash"], datetime(2026, 10, 30, 10, 5, 0))
		# And nothing is owed any more
		sync.cleared.assert_called_once_with(sync.sales_order)

	def test_woocommerce_wins_when_it_changed_in_the_meantime(self):
		# The gateway marked the order paid after the Sales Order was last synced
		sync, pull = self.push(
			wc_status="processing", wc_modified="2026-10-30T10:03:00", woocommerce_status="pending"
		)

		sync.woocommerce_order.save.assert_not_called()
		sync.sales_order.db_set.assert_not_called()
		pull.assert_called_once()
		# What the Sales Order owed isn't pushed over it later
		sync.cleared.assert_called_once_with(sync.sales_order)

	def test_nothing_is_written_when_woocommerce_has_the_status(self):
		sync, _pull = self.push(wc_status="completed")

		sync.woocommerce_order.save.assert_not_called()
		self.assertEqual(sync.sales_order.db_set.call_args.args[0]["woocommerce_status"], "completed")
		sync.cleared.assert_called_once()

	def test_a_paid_order_the_shop_has_on_hold_stays_on_hold(self):
		# Paid in ERPNext while a person stopped it in the shop: the hold stays on both sides
		sync, pull = self.push(
			wc_status="on-hold",
			status="On Hold",
			woocommerce_status="on-hold",
			grand_total=1230.0,
			rounded_total=0,
			advance_paid=1230.0,
		)

		sync.woocommerce_order.save.assert_not_called()
		sync.sales_order.db_set.assert_not_called()
		sync.sales_order.update_status.assert_not_called()
		pull.assert_not_called()

	def test_a_billed_order_is_set_to_processing(self):
		sync, pull = self.push(wc_status="pending", status="To Deliver", woocommerce_status="pending")

		self.assertEqual(sync.woocommerce_order.status, "processing")
		sync.woocommerce_order.save.assert_called_once()
		pull.assert_not_called()
		self.assertEqual(sync.sales_order.db_set.call_args.args[0]["woocommerce_status"], "processing")

	def test_an_owed_status_is_pushed_after_a_pull_that_left_the_shops(self):
		# A note, or a plugin's meta, changed the order after the Sales Order last saw it
		sync, pull = self.push(wc_status="processing", wc_modified="2026-10-30T10:03:00", status="Completed")

		pull.assert_called_once()
		self.assertEqual(sync.woocommerce_order.status, "completed")
		sync.woocommerce_order.save.assert_called_once()
		sync.cleared.assert_called_once_with(sync.sales_order)

	def test_after_a_pull_only_an_owed_status_is_pushed(self):
		sync, pull = self.push(
			wc_status="processing",
			wc_modified="2026-10-30T10:03:00",
			status="Completed",
			woocommerce_status_push_due=0,
		)

		pull.assert_called_once()
		sync.woocommerce_order.save.assert_not_called()
		sync.sales_order.db_set.assert_not_called()

	def test_a_push_that_fails_stays_owed(self):
		# The shop down: the pass tries again
		sync = make_sync(sales_order_name="SAL-ORD-1")
		sync.sales_order = self.make_sales_order()
		sync.woocommerce_order = MagicMock(
			status="processing", woocommerce_date_modified="2026-10-30T10:00:00", flags=_dict()
		)
		sync.woocommerce_order.save.side_effect = frappe.ValidationError("WooCommerce answered 503")
		with (
			patch.object(frappe, "get_cached_doc", return_value=make_server()),
			patch.object(sync_sales_orders, "clear_status_push_due") as clear,
			self.assertRaises(frappe.ValidationError),
		):
			sync.push_status_to_woocommerce()
		clear.assert_not_called()

	def cancelled(self, minutes_ago, **values):
		"""
		A Sales Order cancelled `minutes_ago`, whose cancel has been owed since
		"""
		values.setdefault(
			"woocommerce_status_push_due_since",
			datetime(2026, 10, 30, 10, 10, 0) - timedelta(minutes=minutes_ago),
		)
		return self.push(
			wc_status="pending", docstatus=2, status="Cancelled", woocommerce_status="pending", **values
		)

	def test_a_cancel_that_stood_is_pushed(self):
		sync, pull = self.cancelled(31)

		self.assertEqual(sync.woocommerce_order.status, "cancelled")
		sync.woocommerce_order.save.assert_called_once()
		pull.assert_not_called()
		sync.cleared.assert_called_once_with(sync.sales_order)

	def test_a_cancel_is_left_to_the_pass_until_it_has_stood(self):
		sync, pull = self.cancelled(10)

		sync.woocommerce_order.save.assert_not_called()
		pull.assert_not_called()
		sync.cleared.assert_not_called()

	def test_a_cancel_owed_since_it_was_made_is_pushed_only_after_the_delay(self):
		# A status pushed before the cancel was owed from then: the cancel's delay counts from the cancel, which
		# marked it again. One not marked at all isn't pushed.
		sync, _pull = self.cancelled(0, woocommerce_status_push_due_since=None)
		sync.woocommerce_order.save.assert_not_called()
		sync.cleared.assert_not_called()

	def test_a_push_waits_while_the_server_pushes_no_statuses(self):
		# Disabled, or its status push switched off: what is owed is pushed once it is on again
		for server in (make_server(push=False), make_server(enabled=0)):
			sync, pull = self.push(server=server)
			sync.woocommerce_order.save.assert_not_called()
			pull.assert_not_called()
			sync.cleared.assert_not_called()

	def test_a_cancel_amended_is_never_pushed(self):
		sync, pull = self.cancelled(31, replaced=True)

		sync.woocommerce_order.save.assert_not_called()
		pull.assert_not_called()
		sync.cleared.assert_called_once_with(sync.sales_order)

	def test_a_cancel_is_not_pushed_over_a_status_the_shop_gave_since(self):
		# The pull of a cancelled Sales Order writes nothing, so the shop's status is compared as it was read
		sync, pull = self.push(
			wc_status="completed",
			wc_modified="2026-10-30T10:03:00",
			pulled_status="pending",
			docstatus=2,
			status="Cancelled",
			woocommerce_status="pending",
		)

		pull.assert_called_once()
		sync.woocommerce_order.save.assert_not_called()
		sync.cleared.assert_called_once_with(sync.sales_order)


class TestDeletedOrders(IntegrationTestCase):
	"""Orders that the shop deleted for good, which it answers are an invalid id"""

	def test_an_order_the_shop_deleted_is_noted_rather_than_an_error(self):
		sync = make_sync(woocommerce_order_name=f"{SERVER}~12")
		with (
			patch.object(sync_sales_orders, "load_wc_order", side_effect=frappe.DoesNotExistError),
			patch.object(sync_sales_orders, "find_sales_order", return_value=None) as find_sales_order,
		):
			sync.load_orders()
			sync.get_corresponding_sales_order_or_woocommerce_order()

		self.assertTrue(sync.deleted_in_woocommerce)
		self.assertIsNone(sync.woocommerce_order)
		# Looked up by the order's name, as there is no order to read it from
		find_sales_order.assert_called_once_with(SERVER, 12)

	def test_a_sales_order_whose_order_was_deleted_notes_it_too(self):
		sync = make_sync(sales_order_name="SAL-ORD-1")
		sync.sales_order = _dict(name="SAL-ORD-1", woocommerce_server=SERVER, woocommerce_id="12")
		with (
			patch.object(frappe, "get_cached_doc", return_value=_dict(enabled=1)),
			patch.object(sync_sales_orders, "load_wc_order", side_effect=frappe.DoesNotExistError),
		):
			sync.get_corresponding_sales_order_or_woocommerce_order()
		self.assertTrue(sync.deleted_in_woocommerce)

	def deleted(self, **values):
		sync = make_sync(woocommerce_order_name=f"{SERVER}~12")
		sync.deleted_in_woocommerce = True
		sync.sales_order = MagicMock(
			**{
				"docstatus": 1,
				"woocommerce_server": SERVER,
				"woocommerce_status": "processing",
				"flags": _dict(),
				**values,
			}
		)
		return sync

	def sync_deleted(self, sync, push=False):
		with (
			patch.object(frappe, "get_cached_doc", return_value=make_server()),
			patch.object(sync, "apply_status_actions") as apply_status_actions,
		):
			if push:
				sync.push_status_to_woocommerce()
			else:
				sync.sync_wc_order_with_erpnext_order()
		return apply_status_actions

	def test_its_sales_order_does_what_the_trash_row_ticks_once(self):
		sync = self.deleted()
		apply_status_actions = self.sync_deleted(sync)

		sync.sales_order.db_set.assert_called_once_with("woocommerce_status", "trash", update_modified=False)
		self.assertTrue(sync.sales_order.flags.created_by_sync)
		apply_status_actions.assert_called_once_with({ACTION_CANCEL}, False)

		# Trashed before, or synced as deleted already
		sync = self.deleted(woocommerce_status="trash")
		self.sync_deleted(sync).assert_not_called()
		sync.sales_order.db_set.assert_not_called()

	def test_without_a_sales_order_or_with_a_cancelled_one_nothing_is_done(self):
		sync = self.deleted()
		sync.sales_order = None
		self.sync_deleted(sync).assert_not_called()

		sync = self.deleted(docstatus=2)
		self.sync_deleted(sync).assert_not_called()
		sync.sales_order.db_set.assert_not_called()

	def test_a_push_takes_the_deletion_instead(self):
		# Deleting the order is the change WooCommerce made, and there is no order to push to
		sync = self.deleted()
		self.sync_deleted(sync, push=True).assert_called_once_with({ACTION_CANCEL}, False)


class TestCheckedSyncIssue(IntegrationTestCase):
	"""A flag a person has marked as dealt with, until the sync flags something new"""

	def setUp(self):
		frappe.db.savepoint("test_checked_sync_issue")
		self.addCleanup(frappe.db.rollback, save_point="test_checked_sync_issue")
		self.name = "WC-TEST-FLAGGED-1"
		frappe.get_doc(
			{
				"doctype": "Sales Order",
				"name": self.name,
				"docstatus": 1,
				"woocommerce_server": SERVER,
				"woocommerce_id": "12",
				"woocommerce_sync_issue": "Totals differ",
				"woocommerce_finance_issue": 1,
			}
		).db_insert()

	def get_mark(self):
		return frappe.db.get_value(
			"Sales Order",
			self.name,
			["woocommerce_sync_issue_checked_by", "woocommerce_sync_issue_checked_on"],
		)

	def mark(self):
		"""Mark the flag dealt with from a form that shows what is stored"""
		return mark_sync_issue_checked(
			self.name, cstr(frappe.db.get_value("Sales Order", self.name, "woocommerce_sync_issue"))
		)

	def flag(self, message, finance=True):
		sync = SalesOrderStatusMixin()
		sync.sales_order = frappe.get_doc("Sales Order", self.name)
		sync.flag_sync_issue(message, finance=finance)

	def holds_invoice(self) -> bool:
		return order_status.has_open_finance_issue(frappe.get_doc("Sales Order", self.name))

	def test_a_person_marks_the_flag_as_dealt_with(self):
		mark = self.mark()

		checked_by, checked_on = self.get_mark()
		self.assertEqual(checked_by, "Administrator")
		self.assertIsNotNone(checked_on)
		self.assertEqual(mark["woocommerce_sync_issue_checked_by"], "Administrator")
		# The flag stays, to read
		self.assertEqual(
			frappe.db.get_value("Sales Order", self.name, "woocommerce_sync_issue"), "Totals differ"
		)
		self.assertTrue(
			frappe.db.exists(
				"Comment",
				{"reference_doctype": "Sales Order", "reference_name": self.name, "comment_type": "Info"},
			)
		)

	def test_marking_it_again_keeps_who_marked_it_first(self):
		frappe.db.set_value(
			"Sales Order",
			self.name,
			{
				"woocommerce_sync_issue_checked_by": "Guest",
				"woocommerce_sync_issue_checked_on": "2026-11-01 10:00:00",
			},
		)
		self.mark()
		self.assertEqual(self.get_mark(), ("Guest", datetime(2026, 11, 1, 10, 0, 0)))

	def test_a_sales_order_without_a_flag_cant_be_marked(self):
		frappe.db.set_value("Sales Order", self.name, "woocommerce_sync_issue", None)
		with self.assertRaises(frappe.ValidationError):
			self.mark()
		self.assertEqual(self.get_mark(), (None, None))

	def test_marking_needs_write_permission(self):
		with self.set_user("Guest"), self.assertRaises(frappe.PermissionError):
			self.mark()
		self.assertEqual(self.get_mark(), (None, None))

	def test_a_new_flag_clears_the_mark(self):
		self.mark()
		self.flag("Customer bears another name")

		self.assertEqual(self.get_mark(), (None, None))
		self.assertEqual(
			frappe.db.get_value("Sales Order", self.name, "woocommerce_sync_issue"),
			"Totals differ; Customer bears another name",
		)

	def test_an_issue_flagged_already_keeps_the_mark(self):
		self.mark()
		self.flag("Totals differ")
		self.assertEqual(self.get_mark()[0], "Administrator")
		self.assertFalse(self.holds_invoice())

	def test_a_flag_raised_since_the_form_was_opened_cant_be_marked(self):
		# The form showed the phone note; the sync has added a finance flag since, without changing `modified`
		frappe.db.set_value(
			"Sales Order",
			self.name,
			{
				"woocommerce_sync_issue": "The billing phone 1 / 2 isn't a number ERPNext takes",
				"woocommerce_finance_issue": 0,
			},
		)
		shown = "The billing phone 1 / 2 isn't a number ERPNext takes"
		self.flag("Placed as Ann Smith, but its Customer is Bob Smith", finance=True)

		with self.assertRaises(frappe.TimestampMismatchError):
			mark_sync_issue_checked(self.name, shown)
		self.assertEqual(self.get_mark(), (None, None))
		self.assertTrue(self.holds_invoice())

	def test_the_sync_issue_fields_are_only_the_apps_to_write(self):
		# A form opened before the flag, saved after it, writes its old values back without the guard
		stale = frappe.get_doc("Sales Order", self.name)
		self.flag("Placed as Ann Smith, but its Customer is Bob Smith", finance=True)
		stale._doc_before_save = frappe.get_doc("Sales Order", self.name)

		order_status.keep_sync_issue(stale)

		self.assertEqual(
			stale.woocommerce_sync_issue, "Totals differ; Placed as Ann Smith, but its Customer is Bob Smith"
		)
		self.assertTrue(order_status.has_open_finance_issue(stale))

		# The sync's own save, which flags a new Sales Order before its submit, keeps what it set
		mine = frappe.get_doc("Sales Order", self.name)
		mine._doc_before_save = frappe.get_doc("Sales Order", self.name)
		mine.flags.created_by_sync = True
		mine.woocommerce_sync_issue = "New"
		order_status.keep_sync_issue(mine)
		self.assertEqual(mine.woocommerce_sync_issue, "New")

		hooks = frappe.get_hooks("doc_events")["Sales Order"]
		for event in ("validate", "before_update_after_submit"):
			self.assertIn("woocommerce_conduit.tasks.order_status.keep_sync_issue", hooks[event])

	def test_a_finance_flag_holds_the_invoice_until_it_is_marked_dealt_with(self):
		self.assertTrue(self.holds_invoice())
		self.mark()
		self.assertFalse(self.holds_invoice())
		self.assertEqual(frappe.db.get_value("Sales Order", self.name, "woocommerce_finance_issue"), 0)

	def test_a_later_flag_that_isnt_finance_holds_nothing_again(self):
		self.mark()
		self.flag("The billing phone 1 / 2 isn't a number ERPNext takes", finance=False)

		# A person has to see it, but the invoice doesn't wait for it
		self.assertEqual(self.get_mark(), (None, None))
		self.assertFalse(self.holds_invoice())

	def test_a_later_finance_flag_holds_the_invoice_again(self):
		self.mark()
		self.flag("Customer bears another name", finance=True)
		self.assertTrue(self.holds_invoice())

	def test_a_flag_that_isnt_finance_keeps_an_open_finance_flag(self):
		self.flag("The billing phone 1 / 2 isn't a number ERPNext takes", finance=False)
		self.assertTrue(self.holds_invoice())

	def test_an_amendment_keeps_what_holds_the_invoice(self):
		# Amend copies the no-copy fields, the flag and its kind among them
		amendment = frappe.copy_doc(frappe.get_doc("Sales Order", self.name))
		self.assertTrue(order_status.has_open_finance_issue(amendment))

	def test_every_flag_says_its_kind(self):
		# No default, so a flag added later can't hold the invoice, or let it go, by accident
		for function in (
			order_status.flag_sales_order_issue,
			order_status.get_flag_values,
			SalesOrderStatusMixin.flag_sync_issue,
			SalesOrderStatusMixin.run_flagged,
		):
			with self.subTest(function.__name__):
				parameter = inspect.signature(function).parameters["finance"]
				self.assertEqual(parameter.kind, inspect.Parameter.KEYWORD_ONLY)
				self.assertIs(parameter.default, inspect.Parameter.empty)

	def test_every_function_that_writes_a_flag_writes_its_kind(self):
		# A flag written without the helpers must say its kind as well, in the same function. A filter
		# on it ("woocommerce_sync_issue": ["is", "set"]) only reads it.
		app = Path(frappe.get_app_path("woocommerce_conduit"))
		writes = re.compile(
			r"(\.woocommerce_sync_issue\s*=[^=]|[\"']woocommerce_sync_issue[\"']\s*:(?!\s*\[))"
		)
		kind = re.compile(r"woocommerce_finance_issue|\bfinance=|get_flag_values\(")
		writers = []
		for path in app.rglob("*.py"):
			if path.name.startswith("test_") or "tests" in path.parts or path.name == "custom_fields.py":
				continue
			source = path.read_text()
			for node in ast.walk(ast.parse(source)):
				if not isinstance(node, ast.FunctionDef):
					continue
				body = ast.get_source_segment(source, node)
				if writes.search(body):
					writers.append(node.name)
					with self.subTest(f"{path.relative_to(app)}: {node.name}"):
						self.assertRegex(body, kind)
		# The check finds the writers it is meant for
		self.assertIn("create_sales_order", writers)
		self.assertIn("get_flag_values", writers)

	def test_older_flags_not_dealt_with_hold_the_invoice(self):
		from woocommerce_conduit.patches.v1 import classify_sync_issues

		frappe.db.set_value("Sales Order", self.name, "woocommerce_finance_issue", 0)
		checked = "WC-TEST-FLAGGED-2"
		frappe.get_doc(
			{
				"doctype": "Sales Order",
				"name": checked,
				"docstatus": 1,
				"woocommerce_server": SERVER,
				"woocommerce_id": "13",
				"woocommerce_sync_issue": "Totals differ",
				"woocommerce_sync_issue_checked_on": "2026-11-01 10:00:00",
			}
		).db_insert()

		with patch.object(classify_sync_issues, "create_custom_fields"):
			classify_sync_issues.execute()

		self.assertTrue(self.holds_invoice())
		self.assertEqual(frappe.db.get_value("Sales Order", checked, "woocommerce_finance_issue"), 0)


class TestComebacks(IntegrationTestCase):
	"""Orders that are back in WooCommerce after their status cancelled or closed the Sales Order"""

	def pull(self, previous_status, wc_status, amendment=None, **values):
		sync = make_sync(woocommerce_order_name=f"{SERVER}~12")
		sync.sales_order = MagicMock(
			**{
				"docstatus": 1,
				"status": "To Deliver and Bill",
				"woocommerce_status": previous_status,
				"woocommerce_last_sync_hash": datetime(2026, 10, 30, 9, 0, 0),
				"woocommerce_sync_issue": None,
				"flags": _dict(),
				**values,
			}
		)
		sync.sales_order.name = "SAL-ORD-1"
		sync.woocommerce_order = _dict(
			status=wc_status,
			woocommerce_server=SERVER,
			customer_note=None,
			payment_method_title="Card",
			payment_method="stripe",
			woocommerce_date_modified="2026-10-30T10:00:00",
		)
		self.cancelled = sync.sales_order
		with (
			patch.object(frappe, "get_cached_doc", return_value=make_server()),
			patch.object(frappe, "copy_doc", return_value=amendment) as self.copy_doc,
			patch.object(frappe, "log_error") as self.log_error,
			patch.object(sync, "update_sales_order_items"),
			patch.object(sync, "apply_status_actions") as self.apply_status_actions,
		):
			sync.sync_wc_order_with_erpnext_order()
		return sync

	def make_amendment(self, **values):
		amendment = MagicMock(
			**{
				"docstatus": 2,
				"status": "Cancelled",
				"woocommerce_status": "failed",
				"flags": _dict(),
				**values,
			}
		)
		amendment.submit.side_effect = lambda: setattr(amendment, "docstatus", 1)
		return amendment

	def test_a_cancelled_sales_order_is_amended_and_synced_on(self):
		# Failed and cancelled, then paid on a retry
		amendment = self.make_amendment()
		sync = self.pull("failed", "processing", amendment, docstatus=2, status="Cancelled")

		self.copy_doc.assert_called_once_with(self.cancelled)
		self.assertEqual(amendment.amended_from, "SAL-ORD-1")
		amendment.insert.assert_called_once()
		self.assertEqual(amendment.docstatus, 1)
		self.assertTrue(amendment.flags.created_by_sync)
		self.assertTrue(amendment.flags.ignore_mandatory)
		self.assertIs(sync.sales_order, amendment)
		# The pull carries on with the amendment: its status, lines and actions
		self.assertEqual(amendment.db_set.call_args.args[0]["woocommerce_status"], "processing")
		self.apply_status_actions.assert_called_once_with(SUBMIT, True)
		self.log_error.assert_not_called()

	def test_an_order_back_as_completed_is_amended_too(self):
		# Completed makes no Sales Order, and the Order Import leaves out an order that has one, so the order
		# would be lost to both
		amendment = self.make_amendment()
		sync = self.pull("failed", "completed", amendment, docstatus=2, status="Cancelled")

		self.copy_doc.assert_called_once_with(self.cancelled)
		self.assertIs(sync.sales_order, amendment)
		self.apply_status_actions.assert_called_once_with(frozenset(), True)

	def test_an_amendment_that_fails_is_flagged_on_the_cancelled_sales_order(self):
		amendment = self.make_amendment()
		amendment.insert.side_effect = frappe.ValidationError("Item MUG is disabled")
		sync = self.pull("trash", "processing", amendment, docstatus=2, status="Cancelled")

		self.assertIs(sync.sales_order, self.cancelled)
		self.log_error.assert_called_once()
		(flag,) = [
			call.args[0]
			for call in self.cancelled.db_set.call_args_list
			if isinstance(call.args[0], dict) and "woocommerce_sync_issue" in call.args[0]
		]
		self.assertIn("Item MUG is disabled", flag["woocommerce_sync_issue"])
		self.assertEqual(flag["woocommerce_finance_issue"], 1)
		# Counted by the Sync Issues card while the order is back (review R-08)
		self.cancelled.db_set.assert_called_with(BACK_IN_SHOP_FIELD, 1, update_modified=False)
		# Flagged without its status being pushed back
		self.assertTrue(self.cancelled.flags.created_by_sync)
		self.apply_status_actions.assert_not_called()

	def test_a_cancelled_sales_order_whose_order_left_again_is_no_longer_counted(self):
		# Back in the shop and not amended, then cancelled in the shop again
		def get(fieldname, default=None):
			return 1 if fieldname == BACK_IN_SHOP_FIELD else default

		sync = self.pull("trash", "cancelled", docstatus=2, status="Cancelled", get=get)

		self.copy_doc.assert_not_called()
		sync.sales_order.db_set.assert_called_once_with(BACK_IN_SHOP_FIELD, 0, update_modified=False)
		self.assertTrue(sync.sales_order.flags.created_by_sync)

	def test_a_new_sales_order_is_not_back_in_the_shop(self):
		# An amendment copies every field of the cancelled one, no-copy ones included
		doc = _dict(woocommerce_back_in_shop=1)
		reset_status_push_due(doc)
		self.assertEqual(doc.woocommerce_back_in_shop, 0)

	def test_a_closed_sales_order_is_reopened_and_flagged(self):
		# Paid when it was trashed, so the trash closed it rather than cancel it
		sync = self.pull("trash", "processing", status="Closed")

		sync.sales_order.update_status.assert_called_once_with("Draft")
		self.assertEqual(
			flagged_issue(sync.sales_order), "Back in WooCommerce as processing, so it was reopened"
		)
		# It was paid, invoiced, delivered or refunded before it was closed
		self.assertTrue(flagged_as_finance(sync.sales_order))
		self.apply_status_actions.assert_called_once_with(SUBMIT, True)

	def test_an_order_whose_status_did_not_end_its_sales_order_is_left(self):
		# Cancelled or closed in ERPNext by a person, while the shop went on with the order
		sync = self.pull("processing", "completed", docstatus=2, status="Cancelled")
		self.copy_doc.assert_not_called()
		sync.sales_order.db_set.assert_not_called()

		sync = self.pull("processing", "completed", status="Closed")
		sync.sales_order.update_status.assert_not_called()


class TestSalesOrderNames(IntegrationTestCase):
	def sales_order_name(self, order_number="1234", taken=False, **server):
		wc_server = _dict({"name_sales_orders_by_number": 1, "sales_order_prefix": "WEB-", **server})
		with patch.object(frappe.db, "exists", return_value=taken):
			return get_sales_order_name(wc_server, order_number)

	def test_a_server_can_name_them_by_the_order_number(self):
		self.assertEqual(self.sales_order_name(), "WEB-1234")
		self.assertEqual(self.sales_order_name(order_number=1234, sales_order_prefix=" KL/ "), "KL/1234")
		# The number alone
		self.assertEqual(self.sales_order_name(sales_order_prefix=None), "1234")

	def test_the_naming_series_names_them_otherwise(self):
		self.assertIsNone(self.sales_order_name(name_sales_orders_by_number=0))
		# By another shop's order, or a Sales Order made by hand
		self.assertIsNone(self.sales_order_name(taken=True))
		# Not a name Frappe takes
		self.assertIsNone(self.sales_order_name(order_number="<1234>"))
		self.assertIsNone(self.sales_order_name(order_number="1" * 140))
		self.assertIsNone(self.sales_order_name(order_number=""))


class TestStatusesToSync(IntegrationTestCase):
	def test_only_statuses_that_do_something(self):
		with (
			patch.object(frappe, "get_all", return_value=[SERVER]),
			patch.object(frappe, "get_cached_doc", return_value=make_server()),
		):
			statuses = get_statuses_to_sync()

		self.assertNotIn("checkout-draft", statuses)
		# A failed order that has a Sales Order has to be found to be cancelled
		self.assertIn("failed", statuses)
		self.assertIn("pending", statuses)
		self.assertIn("cancelled", statuses)

	def test_a_status_that_ticks_nothing_is_synced(self):
		# The Sales Order of an order with that status still takes its status, lines and payment
		rows = [{"woocommerce_status": "ready-pickup"}, {"woocommerce_status": "quote-sent", ACTION_SKIP: 1}]
		with (
			patch.object(frappe, "get_all", return_value=[SERVER]),
			patch.object(frappe, "get_cached_doc", return_value=make_server(rows)),
		):
			self.assertEqual(get_statuses_to_sync(), ["ready-pickup"])


class TestWebhook(IntegrationTestCase):
	def post(self, event, body, **server):
		headers = {"x-wc-webhook-event": event, "x-wc-webhook-source": f"https://{SERVER}/"}
		wc_server = _dict({"name": SERVER, "enabled": 1, "creation_user": "Administrator", **server})
		with (
			patch.object(endpoint, "validate_request", return_value=(wc_server, None)) as validate_request,
			patch.object(frappe, "request", MagicMock(data=body)),
			patch.object(
				frappe, "get_request_header", side_effect=lambda key, default=None: headers.get(key, default)
			),
			patch.object(frappe, "set_user") as set_user,
			patch.object(endpoint, "enqueue_sales_order_sync") as enqueue,
		):
			response = endpoint.order_created()
		self.validate_request, self.set_user = validate_request, set_user
		return response, enqueue

	def test_order_events_are_synced(self):
		# A deleted order is sent as its id alone
		for event in ("created", "updated", "deleted", "restored"):
			response, enqueue = self.post(event, b'{"id": 12}')
			self.assertEqual(response.status_code, 200)
			enqueue.assert_called_once_with(woocommerce_order_name=f"{SERVER}~12")
			self.set_user.assert_called_once_with("Administrator")

	def test_other_events_are_refused(self):
		response, enqueue = self.post("action", b'{"id": 12}')
		self.assertEqual(response.status_code, 400)
		enqueue.assert_not_called()

	def test_ping_is_accepted(self):
		# WooCommerce sends it unsigned and without headers when the webhook is saved
		response, enqueue = self.post("created", b"webhook_id=3")
		self.assertEqual(response.status_code, 200)
		self.validate_request.assert_not_called()
		enqueue.assert_not_called()

	def test_a_shop_whose_sync_is_off_is_acknowledged_and_left_alone(self):
		response, enqueue = self.post("updated", b'{"id": 12}', enabled=0)
		self.assertEqual(response.status_code, 200)
		enqueue.assert_not_called()
		self.set_user.assert_not_called()

	def test_a_site_with_integrations_off_acknowledges_and_syncs_nothing(self):
		# A restored or copied site the shop's webhooks reach
		with patch.object(frappe, "in_test", False), integrations_switch(0):
			response, enqueue = self.post("updated", b'{"id": 12}')
		self.assertEqual(response.status_code, 200)
		self.validate_request.assert_not_called()
		enqueue.assert_not_called()


class TestWebhookSignature(IntegrationTestCase):
	def validate(self, signature: str | None, secret: str | None = "s3cret", source=f"https://{SERVER}/"):
		body = b'{"id": 12}'
		headers = {"x-wc-webhook-source": source, "x-wc-webhook-signature": signature}
		# A Password field: the server holds its mask, and the secret is read with get_password
		self.server = MagicMock(secret="*" * len(secret or ""))
		self.server.name = SERVER
		self.server.get_password.return_value = secret
		with (
			patch.object(frappe, "request", MagicMock(data=body)),
			patch.object(
				frappe,
				"get_request_header",
				side_effect=lambda key, default=None: headers.get(key) or default,
			),
			patch.object(frappe, "get_doc", return_value=self.server),
		):
			return endpoint.validate_request()

	@staticmethod
	def sign(body: bytes, secret: str) -> str:
		# As WooCommerce sends it in the X-WC-Webhook-Signature header
		return base64.b64encode(hmac.new(secret.encode(), body, hashlib.sha256).digest()).decode()

	def test_a_signed_webhook_names_its_server(self):
		server, refusal = self.validate(self.sign(b'{"id": 12}', "s3cret"))
		self.assertIsNone(refusal)
		self.assertEqual(server.name, SERVER)
		self.server.get_password.assert_called_once_with("secret", raise_exception=False)

	def test_the_mask_the_server_holds_is_not_the_key(self):
		_server, refusal = self.validate(self.sign(b'{"id": 12}', "******"))
		self.assertEqual(refusal.status_code, 401)

	def test_a_server_without_a_secret_takes_no_webhook(self):
		# Anyone can sign with an empty key
		server, refusal = self.validate(self.sign(b'{"id": 12}', ""), secret=None)
		self.assertIsNone(server)
		self.assertEqual(refusal.status_code, 401)

	def test_a_wrong_or_missing_signature_is_refused(self):
		for signature in (self.sign(b'{"id": 12}', "guessed"), None):
			server, refusal = self.validate(signature)
			self.assertIsNone(server)
			self.assertEqual(refusal.status_code, 401)

	def test_a_webhook_without_its_source_is_refused(self):
		_server, refusal = self.validate(self.sign(b'{"id": 12}', "s3cret"), source="")
		self.assertEqual(refusal.status_code, 400)


class TestOrderDocuments(IntegrationTestCase):
	"""The invoices and payments a person made for a Sales Order, which the sync looks at but never makes"""

	def test_invoices_are_found_through_their_items(self):
		with patch.object(frappe, "get_all", return_value=[]) as get_all:
			get_order_invoices("SAL-ORD-1")

		self.assertEqual(get_all.call_args.args[0], "Sales Invoice")
		self.assertEqual(
			get_all.call_args.kwargs["filters"],
			[["Sales Invoice Item", "sales_order", "=", "SAL-ORD-1"], ["docstatus", "<", 2]],
		)

	def test_payments_of_the_order_and_of_its_invoices_are_found(self):
		with patch.object(
			frappe, "get_all", side_effect=[["ACC-PAY-2"], ["ACC-PAY-1", "ACC-PAY-2"]]
		) as get_all:
			payment_entries = get_order_payment_entries("SAL-ORD-1", ["ACC-SINV-1"])

		self.assertEqual(payment_entries, ["ACC-PAY-1", "ACC-PAY-2"])
		self.assertEqual(
			[
				(call.kwargs["filters"]["reference_doctype"], call.kwargs["filters"]["reference_name"])
				for call in get_all.call_args_list
			],
			[("Sales Order", ["in", ["SAL-ORD-1"]]), ("Sales Invoice", ["in", ["ACC-SINV-1"]])],
		)
		self.assertEqual(get_all.call_args.kwargs["filters"]["docstatus"], ["<", 2])

	def test_payment_method_title(self):
		self.assertEqual(
			get_payment_method(_dict(payment_method_title="Card", payment_method="stripe")), "Card"
		)
		# A title that doesn't fit the field
		self.assertEqual(
			get_payment_method(_dict(payment_method_title="C" * 140, payment_method="stripe")), "stripe"
		)
		self.assertIsNone(get_payment_method(_dict(payment_method_title="", payment_method="")))

	def test_payment_method_id(self):
		# The gateway's id, whatever its title
		self.assertEqual(
			get_payment_method_id(
				_dict(payment_method_title="Zapłać z Przelewy24", payment_method="przelewy24")
			),
			"przelewy24",
		)
		# An order made in wp-admin without a payment method
		self.assertEqual(get_payment_method_id(_dict(payment_method_title="", payment_method=None)), "")


def attributed_order(**utm):
	"""
	An order with WooCommerce's order attribution in its meta, `utm` by tracker (`source="google"`)
	"""
	meta = [{"id": 1, "key": "_wc_order_attribution_source_type", "value": "utm"}]
	meta += [
		{"id": index, "key": f"_wc_order_attribution_utm_{tracker}", "value": value}
		for index, (tracker, value) in enumerate(utm.items(), start=2)
	]
	return _dict(name=f"{SERVER}~31", meta_data=json.dumps(meta))


class TestOrderAttribution(IntegrationTestCase):
	"""Where the buyer came from, in ERPNext's UTM fields of the Sales Order"""

	def test_the_attribution_fills_the_utm_fields_and_makes_their_records(self):
		values = get_utm_values(
			attributed_order(
				source="_test-wc-search",
				medium="_test-wc-cpc",
				campaign="_test-wc-sale",
				content="ad &amp; text",
			)
		)

		self.assertEqual(
			values,
			{
				"utm_source": "_test-wc-search",
				"utm_medium": "_test-wc-cpc",
				"utm_campaign": "_test-wc-sale",
				# Unescaped, as WordPress keeps the text HTML-escaped
				"utm_content": "ad & text",
			},
		)
		self.assertTrue(frappe.db.exists("UTM Source", "_test-wc-search"))
		self.assertTrue(frappe.db.exists("UTM Medium", "_test-wc-cpc"))
		self.assertTrue(frappe.db.exists("UTM Campaign", "_test-wc-sale"))

	def test_a_utm_record_is_found_by_its_slug(self):
		source = frappe.new_doc("UTM Source")
		source.name = "_Test WC Newsletter"
		source.slug = "_test-wc-newsletter"
		source.insert()

		self.assertEqual(
			get_utm_values(attributed_order(source="_Test WC newsletter")),
			{"utm_source": "_Test WC Newsletter"},
		)

	def test_values_that_do_not_fit_are_left_out(self):
		cases = {
			"no meta": _dict(name=f"{SERVER}~31", meta_data=None),
			"no attribution": _dict(name=f"{SERVER}~31", meta_data='[{"id": 1, "key": "_x", "value": "y"}]'),
			"meta that isn't JSON": _dict(name=f"{SERVER}~31", meta_data="not json"),
			"empty": attributed_order(source="  "),
			"not text": attributed_order(source=["google"]),
			"too long for its field": attributed_order(source="s" * 141),
		}
		for case, wc_order in cases.items():
			with self.subTest(case):
				self.assertEqual(get_utm_values(wc_order), {})

	def test_attribution_that_fails_is_logged_and_left_out(self):
		with (
			patch.object(sync_sales_orders, "map_trackers", side_effect=frappe.ValidationError("bad name")),
			patch.object(frappe, "log_error") as log_error,
		):
			values = get_utm_values(attributed_order(source="_test-wc-broken"))

		self.assertEqual(values, {})
		log_error.assert_called_once()
		self.assertIn("_test-wc-broken", log_error.call_args.args[1])


def line(line_id, product_id, qty, total, total_tax=0, variation_id=0, name="Mug"):
	return {
		"id": line_id,
		"name": name,
		"product_id": product_id,
		"variation_id": variation_id,
		"quantity": qty,
		"subtotal": str(total),
		"total": str(total),
		"total_tax": str(total_tax),
	}


class TestLineValues(IntegrationTestCase):
	def test_product_id_is_the_variation_if_there_is_one(self):
		self.assertEqual(get_product_id(line(1, 10, 1, 5, variation_id=11)), "11")
		self.assertEqual(get_product_id(line(1, 10, 1, 5)), "10")
		# Deleted in WooCommerce
		self.assertEqual(get_product_id(line(1, 0, 1, 5)), "0")

	def test_rate_is_after_coupons(self):
		mug = {**line(1, 10, 2, 18, total_tax=3.78), "subtotal": "20.00"}
		self.assertEqual(get_line_rate(mug, tax_inclusive=False), 9)
		self.assertAlmostEqual(get_line_rate(mug, tax_inclusive=True), 10.89)
		self.assertEqual(get_line_rate(line(1, 10, 0, 18), tax_inclusive=False), 0)
		# A shop that charges no tax itself: the price the customer paid, VAT in it
		self.assertEqual(get_line_rate(line(1, 10, 2, 520), tax_inclusive=True), 260)

	def test_rates_match_to_the_cent(self):
		self.assertTrue(rates_match(3.33, 10 / 3))
		self.assertFalse(rates_match(3.32, 10 / 3))

	def test_totals_differ_by_any_cent(self):
		# 3 x 3.33 is 9.99, a grosz off what the customer paid, which a payment processor's check won't book
		self.assertTrue(totals_differ(9.99, 10))
		self.assertTrue(totals_differ(10.01, "10.00"))
		self.assertFalse(totals_differ(10, "10.00"))
		# Float noise is no difference
		self.assertFalse(totals_differ(0.1 + 0.2, 0.3))
		self.assertFalse(totals_differ(99.99000000001, "99.99"))


class TestCharges(IntegrationTestCase):
	def order(self, **values):
		return _dict(
			{
				"shipping_total": 5,
				"shipping_tax": 1.05,
				"fee_lines": json.dumps([{"name": "Gift wrap", "total": "1.00", "total_tax": "0.21"}]),
				"tax_lines": json.dumps(
					[
						{
							"label": "VAT",
							"rate_code": "PL-VAT-1",
							"tax_total": "3.99",
							"shipping_tax_total": "1.05",
						},
						{
							"label": "Zero",
							"rate_code": "PL-ZERO-2",
							"tax_total": "0",
							"shipping_tax_total": "0",
						},
					]
				),
				**values,
			}
		)

	def server(self, **values):
		return _dict({"freight_and_forwarding_account": "Freight", **values})

	VAT = [(1, [("VAT", 21.0)])]  # noqa: RUF012

	def test_net_charges_get_the_vat_woocommerce_charged(self):
		charges = build_charges(self.order(), self.server(fee_account="Fees"), True, self.VAT, False)

		self.assertEqual(
			[(c["account_head"], c["tax_amount"], c["description"]) for c in charges],
			[("Freight", 5, "Shipping"), ("Fees", 1, "Gift wrap"), ("VAT", 1.26, "VAT on shipping and fees")],
		)
		self.assertTrue(all(c["charge_type"] == "Actual" for c in charges))
		# Kept out of the VAT rate of the lines, which ERPNext reads from the last row on each account
		self.assertTrue(all(c["set_by_item_tax_template"] for c in charges))

	def test_order_adds_up(self):
		# 2 x 9 after a coupon, 5 shipping, a 1 fee and 5.04 tax, as WooCommerce totals it
		lines = [line(1, 10, 2, 18, total_tax=3.78)]
		item_total = sum(get_line_rate(row, False) * row["quantity"] for row in lines)
		# The template's 21% on the lines
		item_tax = item_total * 0.21
		charges = build_charges(self.order(), self.server(), True, self.VAT, False)
		self.assertAlmostEqual(item_total + item_tax + sum(c["tax_amount"] for c in charges), 29.04)

	def test_fees_fall_back_to_the_freight_account(self):
		charges = build_charges(self.order(), self.server(), True, self.VAT, False)
		self.assertEqual(charges[1]["account_head"], "Freight")

	def test_shipping_rule_charges_the_shipping(self):
		charges = build_charges(self.order(), self.server(fee_account="Fees"), False, self.VAT, False)

		# ERPNext's rule charges the shipping without VAT, so the VAT WooCommerce charged on it is kept
		self.assertEqual(
			[(c["account_head"], c["tax_amount"], c["description"]) for c in charges],
			[("Fees", 1, "Gift wrap"), ("VAT", 1.26, "VAT on shipping and fees")],
		)

	def test_shipping_rule_keeps_the_vat_of_inclusive_shipping(self):
		# A shop that leaves taxes to ERPNext, with prices that include the VAT
		order = self.order(shipping_total=20, shipping_tax=0, fee_lines="[]", tax_lines="[]")
		charges = build_charges(order, self.server(), False, [(1, [("VAT", 23.0)])], True)
		self.assertEqual([(c["account_head"], c["tax_amount"]) for c in charges], [("VAT", 3.74)])

	def test_inclusive_charges_have_the_vat_taken_out(self):
		# A shop that leaves taxes to ERPNext, with prices that include the VAT
		order = self.order(
			shipping_total=20,
			shipping_tax=0,
			fee_lines=json.dumps([{"name": "Gift wrap", "total": "1.23", "total_tax": "0"}]),
			tax_lines="[]",
		)
		charges = build_charges(order, self.server(), True, [(1, [("VAT", 23.0)])], True)

		self.assertEqual(
			[(c["account_head"], c["tax_amount"]) for c in charges],
			[("Freight", 16.26), ("Freight", 1.0), ("VAT", 3.97)],
		)
		self.assertAlmostEqual(sum(c["tax_amount"] for c in charges), 21.23)

	def test_inclusive_charges_woocommerce_taxed_have_its_vat_taken_out(self):
		order = self.order(shipping_total=16.26, shipping_tax=3.74, fee_lines="[]")
		charges = build_charges(order, self.server(), True, [(1, [("VAT", 23.0)])], True)
		self.assertEqual(
			[(c["account_head"], c["tax_amount"]) for c in charges], [("Freight", 16.26), ("VAT", 3.74)]
		)

	def test_inclusive_charges_the_shop_left_untaxed_are_booked_whole(self):
		# WooCommerce taxed the order (it has tax lines), but not its shipping or the fee
		order = self.order(
			shipping_total=20,
			shipping_tax=0,
			fee_lines=json.dumps([{"name": "Gift wrap", "total": "1.23", "total_tax": "0"}]),
		)
		charges = build_charges(order, self.server(), True, [(1, [("VAT", 23.0)])], True)
		self.assertEqual(
			[(c["account_head"], c["tax_amount"]) for c in charges], [("Freight", 20), ("Freight", 1.23)]
		)

	def test_shipping_rule_books_no_vat_on_shipping_the_shop_left_untaxed(self):
		order = self.order(shipping_total=20, shipping_tax=0, fee_lines="[]")
		self.assertEqual(build_charges(order, self.server(), False, [(1, [("VAT", 23.0)])], True), [])

	def test_inclusive_charges_without_vat_rows_stay_whole(self):
		order = self.order(shipping_total=20, shipping_tax=0, fee_lines="[]")
		charges = build_charges(order, self.server(), True, [(1, [])], True)
		self.assertEqual([(c["account_head"], c["tax_amount"]) for c in charges], [("Freight", 20)])

	def untaxed_order(self, **values):
		# A shop that leaves taxes to ERPNext, with prices that include the VAT
		return self.order(
			**{"shipping_total": 20, "shipping_tax": 0, "fee_lines": "[]", "tax_lines": "[]", **values}
		)

	def test_charges_take_the_rate_of_the_goods(self):
		charges = build_charges(self.untaxed_order(), self.server(), True, [(100, [("VAT", 8.0)])], True)
		self.assertEqual(
			[(c["account_head"], c["tax_amount"]) for c in charges], [("Freight", 18.52), ("VAT", 1.48)]
		)

	def test_a_mixed_cart_splits_the_charges_by_the_value_of_its_goods(self):
		# 300 of goods at 23% and 100 at 8% on one VAT account: 15 of the shipping at 23%, 5 at 8%
		shares = [(300, [("VAT", 23.0)]), (100, [("VAT", 8.0)])]
		charges = build_charges(self.untaxed_order(), self.server(), True, shares, True)
		self.assertEqual(
			[(c["account_head"], c["tax_amount"]) for c in charges], [("Freight", 16.83), ("VAT", 3.17)]
		)

	def test_a_mixed_cart_books_the_vat_on_the_account_of_each_rate(self):
		shares = [
			(300, [("VAT 23%", 23.0), ("VAT 8%", 0.0)]),
			(100, [("VAT 23%", 0.0), ("VAT 8%", 8.0)]),
		]
		charges = build_charges(self.untaxed_order(), self.server(), True, shares, True)
		self.assertEqual(
			[(c["account_head"], c["tax_amount"]) for c in charges],
			[("Freight", 16.83), ("VAT 23%", 2.8), ("VAT 8%", 0.37)],
		)
		self.assertAlmostEqual(sum(c["tax_amount"] for c in charges), 20)

	def test_tax_lines_at_zero_percent_are_no_tax(self):
		# A shop with WooCommerce's rates at 0%, whose tax lines charge nothing: the VAT is ERPNext's
		zero_rate = {
			"rate_id": 1,
			"label": "VAT",
			"rate_percent": 0,
			"tax_total": "0.00",
			"shipping_tax_total": "0.00",
		}
		order = self.untaxed_order(
			tax_lines=json.dumps([zero_rate]),
			fee_lines=json.dumps([{"name": "Gift wrap", "total": "1.23", "total_tax": "0"}]),
		)
		charges = build_charges(order, self.server(), True, [(1, [("VAT", 23.0)])], True)
		self.assertEqual(
			[(c["account_head"], c["tax_amount"]) for c in charges],
			[("Freight", 16.26), ("Freight", 1.0), ("VAT", 3.97)],
		)

	def test_woocommerce_charged_tax(self):
		def charged(*tax_lines):
			return woocommerce_charged_tax(_dict(tax_lines=json.dumps(list(tax_lines))))

		self.assertFalse(charged())
		self.assertFalse(charged({"rate_percent": 0, "tax_total": "0.00", "shipping_tax_total": "0.00"}))
		self.assertTrue(charged({"rate_percent": 0, "tax_total": "3.99", "shipping_tax_total": "0.00"}))
		self.assertTrue(charged({"rate_percent": 0, "tax_total": "0.00", "shipping_tax_total": "1.05"}))
		# An order of goods that cost nothing, at a rate that taxes
		self.assertTrue(charged({"rate_percent": 23, "tax_total": "0.00", "shipping_tax_total": "0.00"}))


class TestVatShares(IntegrationTestCase):
	RATES = {"Standard": [("VAT", 23.0)], "Reduced": [("VAT", 8.0)], None: [("VAT", 23.0)]}  # noqa: RUF012
	SERVER = _dict(default_item_tax_template="Standard")

	def shares(self, rows, tax_inclusive=True):
		with patch.object(order_lines, "get_vat_rates", side_effect=lambda _server, name: self.RATES[name]):
			return get_vat_shares(self.SERVER, rows, tax_inclusive)

	def test_goods_are_grouped_by_their_rates_and_weighed_net(self):
		rows = [
			_dict(item_tax_template="Standard", rate=123, qty=2),
			_dict(item_tax_template="Reduced", rate=108, qty=1),
			# No template: the template's own rates, the same as Standard's
			_dict(item_tax_template=None, rate=12.3, qty=1),
		]
		self.assertEqual(self.shares(rows), [(210.0, [("VAT", 23.0)]), (100.0, [("VAT", 8.0)])])

	def test_net_prices_are_weighed_as_they_are(self):
		rows = [
			_dict(item_tax_template="Standard", rate=100, qty=2),
			_dict(item_tax_template="Reduced", rate=50, qty=1),
		]
		self.assertEqual(
			self.shares(rows, tax_inclusive=False), [(200.0, [("VAT", 23.0)]), (50.0, [("VAT", 8.0)])]
		)

	def test_free_goods_weigh_nothing(self):
		rows = [
			_dict(item_tax_template="Reduced", rate=0, qty=1),
			_dict(item_tax_template="Standard", rate=12.3, qty=1),
		]
		self.assertEqual(self.shares(rows), [(10.0, [("VAT", 23.0)])])

	def test_without_goods_of_any_value_the_default_template_taxes_the_charges(self):
		rows = [_dict(item_tax_template="Reduced", rate=0, qty=1)]
		self.assertEqual(self.shares(rows), [(1.0, [("VAT", 23.0)])])


class TestLines(IntegrationTestCase):
	def make(self, lines, items=None, invoices=(), **sales_order_values):
		sync = make_sync(woocommerce_order_name=f"{SERVER}~12")
		sync.get_invoices = MagicMock(return_value=list(invoices))
		sync.woocommerce_order = _dict(
			name=f"{SERVER}~12",
			woocommerce_server=SERVER,
			line_items=json.dumps(lines),
			total=sum(float(row["total"]) for row in lines),
		)
		sync.sales_order = MagicMock(
			**{
				"docstatus": 1,
				"per_delivered": 0,
				"per_billed": 0,
				"delivery_date": "2026-11-06",
				"items": items or [],
				"woocommerce_sync_issue": None,
				**sales_order_values,
			}
		)
		sync.sales_order.name = "SAL-ORD-1"
		sync.sales_order.grand_total = sync.woocommerce_order.total
		return sync

	def build(self, sync, item_codes, **server):
		with (
			patch.object(order_lines, "find_item_code", side_effect=lambda server, pid: item_codes.get(pid)),
			patch.object(order_lines, "get_placeholder_item", return_value=order_lines.PLACEHOLDER_ITEM),
			patch.object(frappe, "get_cached_value", return_value="Mug (Item)"),
		):
			return sync.build_item_rows(_dict(name=SERVER, warehouse="Stores", **server), "2026-11-06")

	def test_every_line_is_a_row(self):
		sync = self.make([line(1, 10, 2, 18), line(2, 0, 1, 5, name="Gone")])
		rows, issues = self.build(sync, {"10": "MUG"})

		self.assertEqual([row["item_code"] for row in rows], ["MUG", order_lines.PLACEHOLDER_ITEM])
		self.assertEqual(rows[0]["rate"], 9)
		self.assertEqual(rows[0]["woocommerce_line_item_id"], "1")
		self.assertEqual(rows[0]["woocommerce_id"], "10")
		self.assertEqual(rows[0]["warehouse"], "Stores")
		self.assertEqual(rows[0]["delivery_date"], "2026-11-06")
		# The placeholder keeps the name the line has in WooCommerce
		self.assertEqual(rows[1]["item_name"], "Gone")
		self.assertEqual(len(issues), 1)

	def test_a_line_without_an_item_reads_plain_and_keeps_its_html_description(self):
		sync = self.make([line(1, 0, 1, 5, name="Sleeves &amp; Toploader")])

		rows, issues = self.build(sync, {})

		self.assertEqual(rows[0]["item_name"], "Sleeves & Toploader")
		# An HTML field, where the escaped name reads right
		self.assertEqual(rows[0]["description"], "Sleeves &amp; Toploader")
		self.assertIn("Sleeves & Toploader", issues[0])

	def map_line(self, *rows, **line_values):
		sync = self.make([{**line(1, 10, 1, 5), **line_values}])
		frappe.flags.pop(LOGGED_PROBLEMS_FLAG, None)
		with patch.object(frappe, "log_error") as log_error:
			built_rows, _issues = self.build(
				sync,
				{"10": "MUG"},
				order_item_field_map=[
					_dict(erpnext_field_name=field, woocommerce_field_name=path) for field, path in rows
				],
			)
		return built_rows[0], log_error

	def test_the_order_line_fields_map_fills_the_row(self):
		row, _log_error = self.map_line(
			("description | Description", "$.meta_data[?key=='Engraving'].value"),
			meta_data=[{"key": "Engraving", "value": "For Ala"}],
		)

		self.assertEqual(row["description"], "For Ala")
		self.assertEqual(row["item_code"], "MUG")

	def test_a_line_value_the_field_can_not_take_is_left_out(self):
		row, log_error = self.map_line(
			("item_name | Item Name", "$.meta_data[?key=='Note'].value"),
			meta_data=[{"key": "Note", "value": "M" * 200}],
		)

		# The row is made all the same, with the Item's name
		self.assertEqual(row["item_name"], "Mug (Item)")
		log_error.assert_called_once()

	def test_inclusive_rows_are_what_the_customer_paid(self):
		sync = self.make([line(1, 10, 2, 400, total_tax=92)])
		with patch.object(order_lines, "prices_include_tax", return_value=True):
			rows, _issues = self.build(sync, {"10": "MOWER"})
		self.assertEqual(rows[0]["rate"], 246)

	def test_a_free_line_is_a_full_discount(self):
		sync = self.make([line(1, 10, 1, 0, name="Gift"), line(2, 11, 2, 18)])
		rows, _issues = self.build(sync, {"10": "GIFT", "11": "MUG"})

		self.assertEqual((rows[0]["rate"], rows[0]["discount_percentage"]), (0, 100))
		self.assertNotIn("discount_percentage", rows[1])

	def test_erpnext_keeps_a_free_line_at_nothing(self):
		# Without the discount ERPNext puts the price list rate in place of a rate of 0
		totals = calculate_taxes_and_totals.__new__(calculate_taxes_and_totals)
		totals.doc = _dict(ignore_pricing_rule=1)
		for discount_percentage, rate in ((0, 20), (100, 0)):
			row = frappe.new_doc("Sales Order Item")
			row.update({"price_list_rate": 20, "rate": 0, "discount_percentage": discount_percentage})
			# As calculate_item_values does before it
			row.round_floats_in(row)
			totals.calculate_item_rate(row)
			self.assertEqual(row.rate, rate)

	def test_erpnext_shows_the_shops_sale_against_its_regular_price(self):
		# A line keeps the rate the customer paid: under the shop's regular price it is a discount, over it a
		# margin
		totals = calculate_taxes_and_totals.__new__(calculate_taxes_and_totals)
		totals.doc = _dict(ignore_pricing_rule=1)
		for rate, discount_amount, margin in ((80, 20, 0), (120, 0, 20), (100, 0, 0)):
			with self.subTest(rate=rate):
				row = frappe.new_doc("Sales Order Item")
				row.update({"price_list_rate": 100, "rate": rate})
				row.round_floats_in(row)
				totals.calculate_item_rate(row)
				self.assertEqual(
					(row.rate, row.discount_amount, row.discount_percentage, row.margin_rate_or_amount),
					(rate, discount_amount, 0, margin),
				)

	def test_product_without_an_item_is_flagged_too(self):
		sync = self.make([line(1, 10, 1, 5)])
		rows, issues = self.build(sync, {})
		self.assertEqual(rows[0]["item_code"], order_lines.PLACEHOLDER_ITEM)
		self.assertEqual(len(issues), 1)

	def row(self, line_id, item_code, qty, rate, name):
		return _dict(
			name=name,
			woocommerce_line_item_id=str(line_id),
			item_code=item_code,
			qty=qty,
			rate=rate,
			uom="Nos",
			conversion_factor=1,
			description=f"{item_code} as described on the Sales Order",
		)

	def wanted(self, line_id, item_code, qty, rate):
		return {
			"woocommerce_line_item_id": str(line_id),
			"woocommerce_id": "10",
			"item_code": item_code,
			"item_name": item_code,
			"description": item_code,
			"qty": qty,
			"rate": rate,
			"warehouse": "Stores",
			"delivery_date": "2026-11-06",
		}

	def update(self, sync, wanted, server=None):
		with (
			patch.object(sync, "get_wc_server", return_value=server or _dict(name=SERVER)),
			patch.object(sync, "create_missing_items"),
			patch.object(sync, "build_item_rows", return_value=(wanted, [])),
			patch.object(order_lines, "update_child_qty_rate") as update_child_qty_rate,
			patch.object(frappe.db, "set_value") as set_value,
		):
			sync.update_sales_order_items()
		trans_items = (
			json.loads(update_child_qty_rate.call_args.args[1]) if update_child_qty_rate.called else None
		)
		return trans_items, set_value

	def test_unchanged_lines_are_left(self):
		sync = self.make([line(1, 10, 2, 18)], items=[self.row(1, "MUG", 2, 9, "SOI-1")])
		trans_items, _set_value = self.update(sync, [self.wanted(1, "MUG", 2, 9)])
		self.assertIsNone(trans_items)

	def test_changed_lines_update_the_sales_order(self):
		sync = self.make(
			[line(1, 10, 3, 27), line(3, 12, 1, 4)],
			items=[self.row(1, "MUG", 2, 9, "SOI-1"), self.row(2, "CUP", 1, 5, "SOI-2")],
		)
		trans_items, _set_value = self.update(
			sync, [self.wanted(1, "MUG", 3, 9), self.wanted(3, "PLATE", 1, 4)]
		)

		# Line 1 keeps its row with the new qty, line 2 is gone and line 3 is new
		self.assertEqual(trans_items[0]["docname"], "SOI-1")
		self.assertEqual(trans_items[0]["qty"], 3)
		self.assertNotIn("docname", trans_items[1])
		self.assertEqual(trans_items[1]["item_code"], "PLATE")
		self.assertEqual(len(trans_items), 2)

	def test_updated_lines_keep_their_descriptions(self):
		# Update Items takes a missing description for a change, and empties the row's
		sync = self.make([line(1, 10, 3, 27), line(3, 12, 1, 4)], items=[self.row(1, "MUG", 2, 9, "SOI-1")])
		trans_items, _set_value = self.update(
			sync, [self.wanted(1, "MUG", 3, 9), self.wanted(3, "PLATE", 1, 4)]
		)

		self.assertEqual(
			[row["description"] for row in trans_items], ["MUG as described on the Sales Order", "PLATE"]
		)

	def test_line_with_another_product_is_a_new_row(self):
		sync = self.make([line(1, 11, 2, 18)], items=[self.row(1, "MUG", 2, 9, "SOI-1")])
		trans_items, _set_value = self.update(sync, [self.wanted(1, "CUP", 2, 9)])
		self.assertNotIn("docname", trans_items[0])

	def test_new_rows_are_linked_to_their_line(self):
		sync = self.make([line(1, 10, 2, 18), line(3, 12, 1, 4)], items=[self.row(1, "MUG", 2, 9, "SOI-1")])

		def reload():
			# What Update Items leaves: a new row without the custom fields
			sync.sales_order.items = [
				self.row(1, "MUG", 2, 9, "SOI-1"),
				_dict(name="SOI-3", item_code="PLATE", woocommerce_line_item_id=None),
			]

		sync.sales_order.reload.side_effect = reload
		_trans_items, set_value = self.update(
			sync, [self.wanted(1, "MUG", 2, 9), self.wanted(3, "PLATE", 1, 4)]
		)

		set_value.assert_called_once()
		self.assertEqual(set_value.call_args.args[:2], ("Sales Order Item", "SOI-3"))
		self.assertEqual(set_value.call_args.args[2]["woocommerce_line_item_id"], "3")

	def test_rows_update_items_adds_get_the_mapped_values_sanitised(self):
		sync = self.make([line(1, 10, 2, 18), line(3, 12, 1, 4)], items=[self.row(1, "MUG", 2, 9, "SOI-1")])

		def reload():
			sync.sales_order.items = [
				self.row(1, "MUG", 2, 9, "SOI-1"),
				_dict(name="SOI-3", item_code="PLATE", woocommerce_line_item_id=None),
			]

		sync.sales_order.reload.side_effect = reload
		new_line = {**self.wanted(3, "PLATE", 1, 4), "additional_notes": "For Ala<script>alert(1)</script>"}
		row = _dict(
			erpnext_field_name="additional_notes | Notes", woocommerce_field_name="$.meta_data[0].value"
		)
		_trans_items, set_value = self.update(
			sync,
			[self.wanted(1, "MUG", 2, 9), new_line],
			server=_dict(name=SERVER, order_item_field_map=[row]),
		)

		# One write, with the line's ids and its mapped value, as a save would store it
		set_value.assert_called_once()
		values = set_value.call_args.args[2]
		self.assertEqual(values["woocommerce_line_item_id"], "3")
		self.assertIn("For Ala", values["additional_notes"])
		self.assertNotIn("<script>", values["additional_notes"])

	def test_lines_of_a_delivered_or_invoiced_order_are_flagged(self):
		# A draft invoice a person started counts too, though per_billed doesn't, as it has the old lines
		for values in (
			{"per_delivered": 50},
			{"per_billed": 100},
			{"docstatus": 0},
			{"invoices": [invoice_row(docstatus=0)]},
		):
			sync = self.make([line(1, 10, 3, 27)], items=[self.row(1, "MUG", 2, 9, "SOI-1")], **values)
			trans_items, _set_value = self.update(sync, [self.wanted(1, "MUG", 3, 9)])

			self.assertIsNone(trans_items)
			self.assertTrue(flagged_issue(sync.sales_order))
			self.assertTrue(flagged_as_finance(sync.sales_order))

	def test_rows_without_a_line_are_flagged(self):
		# Made before the rows were linked to their line
		sync = self.make([line(1, 10, 3, 27)], items=[self.row(None, "MUG", 2, 9, "SOI-1")])
		sync.sales_order.items[0].woocommerce_line_item_id = None
		trans_items, _set_value = self.update(sync, [self.wanted(1, "MUG", 3, 9)])
		self.assertIsNone(trans_items)

	def test_totals_that_differ_are_flagged(self):
		sync = self.make([line(1, 10, 2, 18)])
		sync.sales_order.grand_total = 20
		self.assertIn("18", sync.check_totals(sync.sales_order))
		sync.sales_order.grand_total = 18
		self.assertIsNone(sync.check_totals(sync.sales_order))

	def test_an_order_whose_lines_did_not_change_reads_no_prices(self):
		sync = self.make([line(1, 10, 2, 18)], items=[self.row(1, "MUG", 2, 9, "SOI-1")])
		with patch.object(sync, "add_missing_prices") as add_missing_prices:
			self.update(sync, [self.wanted(1, "MUG", 2, 9)])
		add_missing_prices.assert_not_called()

	def test_changed_lines_get_their_prices_and_items_without_one_are_flagged(self):
		sync = self.make([line(1, 10, 2, 18), line(3, 12, 1, 4)], items=[self.row(1, "MUG", 2, 9, "SOI-1")])
		note = "Item PLATE has no price in Price List Shop"
		with (
			patch.object(sync, "add_missing_prices") as add_missing_prices,
			patch.object(order_lines, "get_price_issues", return_value=[note]) as get_price_issues,
		):
			trans_items, _set_value = self.update(
				sync, [self.wanted(1, "MUG", 2, 9), self.wanted(3, "PLATE", 1, 4)]
			)

		add_missing_prices.assert_called_once()
		self.assertEqual(len(trans_items), 2)
		self.assertEqual(get_price_issues.call_args.args[2], sync.sales_order.selling_price_list)
		self.assertIn(note, flagged_issue(sync.sales_order))
		# The line has the rate the shop charged, so the invoice is right without the price
		self.assertFalse(flagged_as_finance(sync.sales_order))

	def test_changed_lines_with_an_item_without_a_price_still_have_their_totals_checked(self):
		sync = self.make([line(1, 10, 2, 18), line(3, 12, 1, 4)], items=[self.row(1, "MUG", 2, 9, "SOI-1")])
		sync.sales_order.grand_total = 30
		note = "Item PLATE has no price in Price List Shop"
		with (
			patch.object(sync, "add_missing_prices"),
			patch.object(order_lines, "get_price_issues", return_value=[note]),
		):
			self.update(sync, [self.wanted(1, "MUG", 2, 9), self.wanted(3, "PLATE", 1, 4)])

		issue = flagged_issue(sync.sales_order)
		self.assertIn(note, issue)
		self.assertIn("The Sales Order totals 30.0 while WooCommerce has 22.0", issue)
		self.assertTrue(flagged_as_finance(sync.sales_order))

	def test_changed_lines_without_an_item_hold_the_invoice(self):
		sync = self.make([line(1, 10, 2, 18), line(3, 12, 1, 4)], items=[self.row(1, "MUG", 2, 9, "SOI-1")])
		with (
			patch.object(sync, "add_missing_prices"),
			patch.object(order_lines, "get_price_issues", return_value=[]),
			patch.object(
				sync,
				"build_item_rows",
				return_value=(
					[self.wanted(1, "MUG", 2, 9), self.wanted(3, "PLATE", 1, 4)],
					["Line 3 has no Item"],
				),
			),
			patch.object(sync, "get_wc_server", return_value=_dict(name=SERVER)),
			patch.object(sync, "create_missing_items"),
			patch.object(order_lines, "update_child_qty_rate"),
			patch.object(frappe.db, "set_value"),
		):
			sync.update_sales_order_items()

		self.assertEqual(flagged_issue(sync.sales_order), "Line 3 has no Item")
		self.assertTrue(flagged_as_finance(sync.sales_order))


class TestMissingPrices(IntegrationTestCase):
	"""
	The Items of an order get their prices from the shop before its Sales Order is made, so ERPNext never takes
	what the customer paid as a price
	"""

	def add(self, lines, item_codes, priced=(), price_list="Shop", load=None):
		sync = make_sync(woocommerce_order_name=f"{SERVER}~12")
		sync.woocommerce_order = _dict(woocommerce_server=SERVER, line_items=json.dumps(lines))
		self.server = _dict(name=SERVER, price_list=price_list)
		with (
			patch.object(sync, "get_wc_server", return_value=self.server),
			patch.object(order_lines, "find_item_code", side_effect=lambda _server, pid: item_codes.get(pid)),
			patch.object(
				order_lines,
				"has_item_price",
				# A variant priced on its template counts as priced (has_item_price)
				side_effect=lambda code, _list, or_template=False: code in priced and or_template,
			),
			patch.object(
				order_lines,
				"load_wc_product",
				side_effect=load or (lambda name, meta_keys=None: _dict(name=name)),
			) as load_wc_product,
			patch.object(order_lines, "add_product_prices") as add_product_prices,
			patch.object(frappe, "log_error") as log_error,
		):
			sync.add_missing_prices()
		return load_wc_product, add_product_prices, log_error

	def test_an_item_without_a_price_takes_its_products(self):
		load_wc_product, add_product_prices, _log_error = self.add(
			[line(1, 10, 1, 5), line(2, 20, 1, 7, variation_id=21)], {"10": "MUG", "21": "MUG-RED"}
		)

		# A variation is read as itself, as the sync reads it
		self.assertEqual(
			[call.args[0] for call in load_wc_product.call_args_list], [f"{SERVER}~10", f"{SERVER}~21"]
		)
		# Without their meta, which the prices don't need
		self.assertEqual([call.kwargs["meta_keys"] for call in load_wc_product.call_args_list], [(), ()])
		self.assertEqual(
			[call.args for call in add_product_prices.call_args_list],
			[
				("MUG", _dict(name=f"{SERVER}~10"), self.server),
				("MUG-RED", _dict(name=f"{SERVER}~21"), self.server),
			],
		)

	def test_a_price_an_item_has_is_kept(self):
		# Also when the shop's differs: ERPNext's prices go to the shop
		load_wc_product, add_product_prices, _log_error = self.add(
			[line(1, 10, 1, 5)], {"10": "MUG"}, priced={"MUG"}
		)
		load_wc_product.assert_not_called()
		add_product_prices.assert_not_called()

	def test_lines_without_an_item_are_left_to_the_placeholder(self):
		load_wc_product, _add_product_prices, _log_error = self.add([line(1, 0, 1, 5), line(2, 11, 1, 5)], {})
		load_wc_product.assert_not_called()

	def test_a_server_without_a_price_list_reads_nothing(self):
		load_wc_product, _add_product_prices, _log_error = self.add(
			[line(1, 10, 1, 5)], {"10": "MUG"}, price_list=None
		)
		load_wc_product.assert_not_called()

	def test_a_product_the_shop_no_longer_has_leaves_its_item_without_a_price(self):
		def load(name, meta_keys=None):
			if name == f"{SERVER}~10":
				raise frappe.DoesNotExistError
			return _dict(name=name)

		_load_wc_product, add_product_prices, log_error = self.add(
			[line(1, 10, 1, 5), line(2, 11, 1, 5)], {"10": "MUG", "11": "CUP"}, load=load
		)

		self.assertEqual([call.args[0] for call in add_product_prices.call_args_list], ["CUP"])
		log_error.assert_not_called()

	def test_a_read_that_fails_is_logged_and_the_order_goes_on(self):
		def load(name, meta_keys=None):
			if name == f"{SERVER}~10":
				raise ConnectionError
			return _dict(name=name)

		_load_wc_product, add_product_prices, log_error = self.add(
			[line(1, 10, 1, 5), line(2, 11, 1, 5)], {"10": "MUG", "11": "CUP"}, load=load
		)

		log_error.assert_called_once()
		self.assertIn("Item MUG", log_error.call_args.args[1])
		self.assertEqual([call.args[0] for call in add_product_prices.call_args_list], ["CUP"])

	def test_an_import_that_runs_out_of_time_stops(self):
		def load(_name, meta_keys=None):
			raise JobTimeoutException

		with self.assertRaises(JobTimeoutException):
			self.add([line(1, 10, 1, 5)], {"10": "MUG"}, load=load)

	def test_items_without_a_price_in_the_shops_price_list_are_named(self):
		rows = [
			{"item_code": "MUG"},
			{"item_code": "MUG"},
			{"item_code": "CUP"},
			{"item_code": order_lines.PLACEHOLDER_ITEM},
		]
		server = _dict(price_list="Shop")
		with patch.object(
			order_lines,
			"has_item_price",
			side_effect=lambda code, _list, or_template=False: code == "CUP" and or_template,
		):
			issues = order_lines.get_price_issues(rows, server, "Shop")

		# Once each, and not the placeholder, whose line is flagged already
		self.assertEqual(issues, ["Item MUG has no price in Price List Shop"])

	def test_a_sales_order_of_another_price_list_is_not_told_of(self):
		with patch.object(order_lines, "has_item_price") as has_item_price:
			for price_list in ("Standard Selling", None):
				with self.subTest(price_list=price_list):
					issues = order_lines.get_price_issues(
						[{"item_code": "MUG"}], _dict(price_list="Shop"), price_list
					)
					self.assertEqual(issues, [])
		has_item_price.assert_not_called()


class TestSalesOrderPriceList(IntegrationTestCase):
	"""
	A synced Sales Order is priced against the shop's regular prices, which are in the server's Price List
	"""

	def pick(
		self, server_list="Shop", currency="PLN", customer_address="Buyer-Billing", country="Poland", **values
	):
		price_list = frappe.get_doc(
			{
				"doctype": "Price List",
				"price_list_name": "Shop",
				"enabled": 1,
				"selling": 1,
				"currency": "PLN",
				**values,
			}
		)
		with (
			patch.object(frappe, "get_cached_doc", return_value=price_list) as get_cached_doc,
			patch.object(frappe.db, "get_value", return_value=country) as get_value,
		):
			picked = order_lines.get_sales_order_price_list(
				_dict(price_list=server_list), currency, customer_address
			)
		return picked, get_cached_doc, get_value

	def test_the_servers_price_list_is_taken(self):
		picked, get_cached_doc, _get_value = self.pick()
		self.assertEqual(picked, "Shop")
		get_cached_doc.assert_called_once_with("Price List", "Shop")

	def test_a_server_without_a_price_list_keeps_the_default(self):
		picked, get_cached_doc, _get_value = self.pick(server_list=None)
		self.assertIsNone(picked)
		get_cached_doc.assert_not_called()

	def test_a_list_erpnext_would_refuse_keeps_the_default(self):
		for values in ({"enabled": 0}, {"selling": 0, "buying": 1}):
			with self.subTest(values=values):
				self.assertIsNone(self.pick(**values)[0])

	def test_a_list_in_another_currency_keeps_the_default(self):
		# ERPNext would convert its prices at its own rate, not the shop's
		self.assertIsNone(self.pick(currency="EUR")[0])

	def test_a_list_for_other_countries_keeps_the_default(self):
		# ERPNext refuses a Sales Order whose billing country the list's countries leave out
		self.assertIsNone(self.pick(countries=[{"country": "Germany"}])[0])
		self.assertEqual(self.pick(countries=[{"country": "Germany"}, {"country": "Poland"}])[0], "Shop")

	def test_an_order_without_a_billing_country_takes_the_list(self):
		# As ERPNext checks it: only an Address with a country counts
		picked, _get_cached_doc, get_value = self.pick(
			customer_address=None, countries=[{"country": "Germany"}]
		)
		self.assertEqual(picked, "Shop")
		get_value.assert_not_called()
		self.assertEqual(self.pick(country=None, countries=[{"country": "Germany"}])[0], "Shop")


class TestNewSalesOrderLines(IntegrationTestCase):
	def price_list_of(self, picked):
		"""
		The Price List a new Sales Order gets when get_sales_order_price_list picks this, and the one it had
		when ERPNext first looked its lines up
		"""
		sync = make_sync(woocommerce_order_name=f"{SERVER}~12")
		sync.woocommerce_order = _dict(
			name=f"{SERVER}~12",
			woocommerce_server=SERVER,
			line_items=json.dumps([line(1, 10, 2, 18)]),
			fee_lines="[]",
			tax_lines="[]",
		)
		sales_order = frappe.new_doc("Sales Order")
		sales_order.update({"currency": "PLN", "customer_address": "Buyer-Billing"})
		server = make_server(warehouse="Stores", freight_and_forwarding_account="Freight")
		rows = [{"item_code": "MUG", "qty": 2, "rate": 9, "woocommerce_line_item_id": "1"}]
		looked_up = []
		with (
			patch.object(sync, "get_wc_server", return_value=server),
			patch.object(sync, "build_item_rows", return_value=(rows, [])),
			patch.object(
				order_lines, "get_sales_order_price_list", return_value=picked
			) as get_sales_order_price_list,
			patch.object(
				sync,
				"set_line_tax_templates",
				side_effect=lambda sales_order: looked_up.append(sales_order.selling_price_list),
			),
		):
			sync.set_items_in_sales_order(sales_order)
		get_sales_order_price_list.assert_called_once_with(server, "PLN", "Buyer-Billing")
		return sales_order.selling_price_list, looked_up

	def test_a_new_sales_order_has_the_shops_price_list_before_erpnext_looks_its_lines_up(self):
		# ERPNext's first look gives each line its Price List Rate for good
		self.assertEqual(self.price_list_of("Shop"), ("Shop", ["Shop"]))

	def test_otherwise_it_keeps_the_default(self):
		default = frappe.new_doc("Sales Order").selling_price_list
		self.assertEqual(self.price_list_of(None), (default, [default]))

	def test_the_lines_are_looked_up_with_the_orders_exchange_rates(self):
		# ERPNext refuses to look a line up in another currency than the company's while the order has no rate,
		# so its validate sets the rates first
		sync = make_sync(woocommerce_order_name=f"{SERVER}~12")
		sales_order = frappe.new_doc("Sales Order")
		passes = []
		with (
			patch.object(
				type(sales_order),
				"set_price_list_currency",
				autospec=True,
				side_effect=lambda _sales_order, side: passes.append(("rates", side)),
			),
			patch.object(
				type(sales_order),
				"set_missing_item_details",
				autospec=True,
				side_effect=lambda _sales_order, for_validate=False: passes.append(("lines", for_validate)),
			),
		):
			sync.set_line_tax_templates(sales_order)

		self.assertEqual(passes, [("rates", "Selling"), ("lines", True)])

	def test_lines_and_charges_of_a_new_sales_order(self):
		sync = make_sync(woocommerce_order_name=f"{SERVER}~12")
		sync.woocommerce_order = _dict(
			name=f"{SERVER}~12",
			woocommerce_server=SERVER,
			line_items=json.dumps([line(1, 10, 2, 18)]),
			shipping_total=5,
			fee_lines="[]",
			tax_lines="[]",
		)
		sales_order = frappe.new_doc("Sales Order")
		server = make_server(warehouse="Stores", freight_and_forwarding_account="Freight")
		rows = [{"item_code": "MUG", "qty": 2, "rate": 9, "woocommerce_line_item_id": "1"}]
		with (
			patch.object(sync, "get_wc_server", return_value=server),
			patch.object(sync, "build_item_rows", return_value=(rows, ["one issue"])),
			patch.object(sync, "set_line_tax_templates"),
		):
			sync.set_items_in_sales_order(sales_order)

		self.assertEqual(sales_order.ignore_pricing_rule, 1)
		self.assertEqual([row.item_code for row in sales_order.items], ["MUG"])
		self.assertEqual([tax.description for tax in sales_order.taxes], ["Shipping"])
		self.assertEqual(sync.line_issues, ["one issue"])

	def test_inclusive_shipping_has_the_vat_of_the_goods_taken_out(self):
		sync = make_sync(woocommerce_order_name=f"{SERVER}~12")
		sync.woocommerce_order = _dict(
			name=f"{SERVER}~12",
			woocommerce_server=SERVER,
			line_items=json.dumps([line(1, 10, 1, 108)]),
			shipping_total=20,
			shipping_tax=0,
			fee_lines="[]",
		)
		sales_order = frappe.new_doc("Sales Order")
		server = make_server(
			warehouse="Stores",
			freight_and_forwarding_account="Freight",
			default_item_tax_template="VAT 23%",
		)
		rows = [{"item_code": "BOOK", "qty": 1, "rate": 108, "woocommerce_line_item_id": "1"}]
		rates = {"VAT 23%": [("VAT", 23.0)], "VAT 8%": [("VAT", 8.0)]}

		def set_line_tax_templates(sales_order):
			# ERPNext gives the line its Item's template
			for row in sales_order.items:
				row.item_tax_template = "VAT 8%"

		with (
			patch.object(sync, "get_wc_server", return_value=server),
			patch.object(sync, "build_item_rows", return_value=(rows, [])),
			patch.object(sync, "set_line_tax_templates", side_effect=set_line_tax_templates),
			patch.object(order_lines, "get_vat_rates", side_effect=lambda _server, name: rates[name]),
			patch.object(order_lines, "prices_include_tax", return_value=True),
		):
			sync.set_items_in_sales_order(sales_order)

		# At the 8% of the book, not the 23% of the default template
		self.assertEqual(
			[(tax.account_head, tax.tax_amount) for tax in sales_order.taxes],
			[("Freight", 18.52), ("VAT", 1.48)],
		)

	def test_an_order_without_lines_or_warehouse_is_an_error(self):
		sync = make_sync(woocommerce_order_name=f"{SERVER}~12")
		sync.woocommerce_order = _dict(name=f"{SERVER}~12", woocommerce_server=SERVER, line_items="[]")
		for server in (make_server(warehouse="Stores"), make_server(warehouse=None)):
			with (
				patch.object(sync, "get_wc_server", return_value=server),
				self.assertRaises(frappe.ValidationError),
			):
				sync.set_items_in_sales_order(frappe.new_doc("Sales Order"))


# The tax ID a plugin keeps in the order's meta data, mapped into the Customer
TAX_ID_ROW = {
	"erpnext_field_name": "tax_id | Tax ID",
	"woocommerce_field_name": "$.meta_data[?key=='_billing_nip'].value",
}


def nip(tax_id: str) -> str:
	"""
	The meta data of an order with a tax ID, as a plugin's checkout field keeps it. The tests' NIP, 1234567883,
	has its check digit right, as the sync takes only a valid one for a tax ID.
	"""
	return json.dumps([{"id": 1, "key": "_billing_nip", "value": tax_id}])


class TestCustomer(IntegrationTestCase):
	"""
	The Customer, Address and Contact of a new order, made for real in the test's transaction
	"""

	def setUp(self):
		super().setUp()
		# Frappe rolls back once a class is done, and each test finds Customers by what the others left
		frappe.db.savepoint("test_customer")
		self.addCleanup(frappe.db.rollback, save_point="test_customer")
		# What the Customers link to: the order's shop, and another one, whose rows a Customer's save checks
		make_server().db_insert()
		make_server(
			name="two.example.com", woocommerce_server_url="https://two.example.com", enabled=0
		).db_insert()

	def make_customer(self, name, customer_name=None, identifier=None, shops=None, **values) -> str:
		"""
		A Customer of the shops it has rows of, as (shop, identifier): of this shop by `identifier`, and of none
		without either, as one made by hand
		"""
		customer = frappe.get_doc(
			{
				"doctype": "Customer",
				"name": f"_Test WC {name}",
				"customer_name": customer_name or name,
				"customer_type": "Individual",
				"creation": "2026-01-01 10:00:00",
				**values,
			}
		)
		for server, shop_identifier in shops or ([(SERVER, identifier)] if identifier else []):
			customer.append(
				"woocommerce_servers",
				{"woocommerce_server": server, "woocommerce_identifier": shop_identifier},
			)
		customer.db_insert()
		for row in customer.woocommerce_servers:
			row.db_insert()
		return customer.name

	def get_shops(self, customer) -> list[tuple[str, str]]:
		"""
		The rows of the shops the Customer buys in, as (shop, identifier)
		"""
		return [
			(row.woocommerce_server, row.woocommerce_identifier)
			for row in frappe.get_all(
				"Customer WooCommerce Server",
				filters={"parenttype": "Customer", "parent": customer},
				fields=["woocommerce_server", "woocommerce_identifier"],
				order_by="idx asc",
			)
		]

	def make_contact(self, customer, first_name, last_name, email) -> str:
		return (
			frappe.get_doc(
				{
					"doctype": "Contact",
					"first_name": first_name,
					"last_name": last_name,
					"email_ids": [{"email_id": email, "is_primary": 1}],
					"links": [{"link_doctype": "Customer", "link_name": customer}],
				}
			)
			.insert()
			.name
		)

	def make_address(self, customer, address_line1, **values) -> str:
		return (
			frappe.get_doc(
				{
					"doctype": "Address",
					"address_title": "Ann Smith",
					"address_type": "Billing",
					"address_line1": address_line1,
					"city": "Kraków",
					"pincode": "30-001",
					"country": "Poland",
					"phone": "555-0100",
					"links": [{"link_doctype": "Customer", "link_name": customer}],
					**values,
				}
			)
			.insert()
			.name
		)

	def run_step(self, customer_id=0, account=None, field_map=(), hold_lock=None, **values):
		"""
		The customer step of an order Ann Smith placed as a guest, unless `customer_id` names an account, which
		`account` is (the shop no longer has it when None). `values` change the order's fields.
		"""
		sync = make_sync(woocommerce_order_name=f"{SERVER}~12")
		if hold_lock:
			sync.hold_lock = hold_lock
		order = _dict(
			{
				"name": f"{SERVER}~12",
				"woocommerce_server": SERVER,
				"woocommerce_id": "12",
				"customer_id": customer_id,
				"billing_first_name": "Ann",
				"billing_last_name": "Smith",
				"billing_company": "",
				"billing_email": "ann@example.com",
				"billing_phone": "555-0100",
				"billing_address_1": "Order Street 1",
				"billing_city": "Kraków",
				"billing_postcode": "30-001",
				"billing_country": "PL",
				"shipping_first_name": "Ann",
				"shipping_last_name": "Smith",
				"shipping_address_1": "Order Street 1",
				"shipping_city": "Kraków",
				"shipping_postcode": "30-001",
				"shipping_country": "PL",
				"meta_data": "[]",
				**values,
			}
		)
		order.current_wc_api = MagicMock()
		order.current_wc_api.get.return_value = MagicMock(
			status_code=200 if account else 404, json=lambda: account
		)
		sync.woocommerce_order = order
		server = make_server(customer_field_map=list(field_map))
		get_cached_doc = frappe.get_cached_doc
		with patch.object(
			frappe,
			"get_cached_doc",
			side_effect=lambda *args, **kwargs: (
				server if args and args[0] == "WooCommerce Server" else get_cached_doc(*args, **kwargs)
			),
		):
			name = sync.create_or_link_customer_and_address()
		return sync, name

	def test_a_guest_gets_a_customer_of_the_order(self):
		sync, name = self.run_step()

		sync.woocommerce_order.current_wc_api.get.assert_not_called()
		customer = frappe.get_doc("Customer", name)
		self.assertEqual((customer.customer_name, customer.customer_type), ("Ann Smith", "Individual"))
		# Of the order's shop, as the guest of this order
		self.assertEqual(self.get_shops(name), [(SERVER, "Guest-12")])
		# One Address for billing and shipping, and a Contact: its first, so its primary ones
		self.assertEqual(sync.shipping_address, sync.billing_address)
		address = frappe.get_doc("Address", sync.billing_address)
		self.assertEqual(
			(address.address_line1, address.country, address.phone, address.address_title),
			("Order Street 1", "Poland", "555-0100", "Ann Smith"),
		)
		self.assertEqual((address.is_primary_address, address.is_shipping_address), (1, 1))
		contact = frappe.get_doc("Contact", sync.contact)
		self.assertEqual(
			(contact.email_id, contact.phone, contact.is_primary_contact), ("ann@example.com", "555-0100", 1)
		)
		self.assertEqual(
			(customer.customer_primary_address, customer.customer_primary_contact),
			(sync.billing_address, sync.contact),
		)
		self.assertEqual(sync.customer_issues, [])

	def test_the_buyer_is_found_or_made_under_its_lock(self):
		# Two orders of a new buyer synced at once would each find no Customer and make one
		events = []
		find_customer_by_email = order_customer.find_customer_by_email
		with patch.object(
			order_customer,
			"find_customer_by_email",
			side_effect=lambda *args: events.append("find") or find_customer_by_email(*args),
		):
			self.run_step(hold_lock=lambda name: events.append(name))
		self.assertEqual(events, [get_buyer_lock_name(SERVER, "", None, "ann@example.com"), "find"])

		events.clear()
		self.run_step(
			field_map=[TAX_ID_ROW], meta_data=nip("PL1234567883"), hold_lock=lambda name: events.append(name)
		)
		self.assertEqual(events, [get_buyer_lock_name(SERVER, "1234567883", None, None)])

	def test_an_account_no_row_names_takes_the_emails_lock_too(self):
		# A guest's order of the same email, or an account's of another shop, could make the Customer meanwhile
		events = []
		find_customer_by_email = order_customer.find_customer_by_email
		with patch.object(
			order_customer,
			"find_customer_by_email",
			side_effect=lambda *args: events.append("find") or find_customer_by_email(*args),
		):
			_sync, name = self.run_step(
				customer_id=7,
				account={"username": "ann", "role": "customer"},
				hold_lock=lambda lock: events.append(lock),
			)
		# The account's first, then the email's, always in that order
		self.assertEqual(
			events,
			[
				get_buyer_lock_name(SERVER, "", "ann", "ann@example.com"),
				get_buyer_lock_name(SERVER, "", None, "ann@example.com"),
				"find",
			],
		)

		# Found by the account's row, the email isn't looked up nor locked
		events.clear()
		self.run_step(
			customer_id=7,
			account={"username": "ann", "role": "customer"},
			hold_lock=lambda lock: events.append(lock),
		)
		self.assertEqual(events, [get_buyer_lock_name(SERVER, "", "ann", "ann@example.com")])
		self.assertEqual(self.get_shops(name), [(SERVER, "ann")])

	def test_a_guest_goes_to_the_customer_of_its_email_which_keeps_what_it_had(self):
		ann = self.make_customer("Ann", "Ann Smith", "Guest-5")
		contact = self.make_contact(ann, "Ann", "Smith", "ann@example.com")
		address = self.make_address(ann, "Old Street 9")
		modified = frappe.db.get_value("Address", address, "modified")

		sync, name = self.run_step()

		self.assertEqual(name, ann)
		self.assertEqual(sync.customer_issues, [])
		self.assertEqual(sync.contact, contact)
		# It is of the shop already
		self.assertEqual(self.get_shops(ann), [(SERVER, "Guest-5")])
		# The order's address is added, and the Address of the earlier order is left as it was
		self.assertNotEqual(sync.billing_address, address)
		self.assertEqual(
			frappe.db.get_value("Address", address, ["address_line1", "modified"]), ("Old Street 9", modified)
		)

	def test_an_order_of_another_name_on_the_customer_of_its_email_is_flagged(self):
		bob = self.make_customer("Bob", "Bob Smith", "Guest-5")
		bobs_contact = self.make_contact(bob, "Bob", "Smith", "ann@example.com")

		sync, name = self.run_step()

		self.assertEqual(name, bob)
		self.assertEqual(frappe.db.get_value("Customer", bob, "customer_name"), "Bob Smith")
		self.assertEqual(len(sync.customer_issues), 1)
		self.assertIn("Ann Smith", sync.customer_issues[0])
		# The email is Bob's too, but the order's Contact is Ann
		self.assertNotEqual(sync.contact, bobs_contact)
		self.assertEqual(frappe.db.get_value("Contact", sync.contact, "first_name"), "Ann")

	def test_an_order_with_a_tax_id_is_not_put_on_another_buyers_customer_of_its_email(self):
		bob = self.make_customer("Bob", "Bob Smith", "Guest-5")
		self.make_contact(bob, "Bob", "Smith", "ann@example.com")

		sync, name = self.run_step(field_map=[TAX_ID_ROW], meta_data=nip("PL1234567883"))

		self.assertNotEqual(name, bob)
		self.assertEqual(frappe.db.get_value("Customer", name, "tax_id"), "1234567883")
		self.assertIsNone(frappe.db.get_value("Customer", bob, "tax_id"))
		self.assertEqual(sync.customer_issues, [])

	def test_a_guest_goes_to_the_customer_of_its_email_in_another_shop_which_gets_the_shops_row(self):
		ann = self.make_customer("Ann", "Ann Smith", shops=[("two.example.com", "ann")])
		self.make_contact(ann, "Ann", "Smith", "ann@example.com")

		sync, name = self.run_step()

		self.assertEqual(name, ann)
		self.assertEqual(sync.customer_issues, [])
		self.assertEqual(self.get_shops(ann), [("two.example.com", "ann"), (SERVER, "Guest-12")])

	def test_a_guest_goes_to_the_customer_made_by_hand_of_its_email(self):
		ann = self.make_customer("Ann", "Ann Smith", customer_type="Company")
		self.make_contact(ann, "Ann", "Smith", "ann@example.com")

		sync, name = self.run_step()

		self.assertEqual(name, ann)
		self.assertEqual(sync.customer_issues, [])
		# It keeps what it was made with, and is of the shop from now on
		self.assertEqual(
			frappe.db.get_value("Customer", ann, ["customer_name", "customer_type"]), ("Ann Smith", "Company")
		)
		self.assertEqual(self.get_shops(ann), [(SERVER, "Guest-12")])

	def test_the_customer_of_the_orders_shop_comes_first_though_another_is_older(self):
		by_hand = self.make_customer("Ann By Hand", "Ann Smith", creation="2025-01-01 10:00:00")
		elsewhere = self.make_customer(
			"Ann Elsewhere", "Ann Smith", shops=[("two.example.com", "ann")], creation="2025-06-01 10:00:00"
		)
		of_shop = self.make_customer("Ann", "Ann Smith", "Guest-5", creation="2026-02-01 10:00:00")
		for customer in (by_hand, elsewhere, of_shop):
			self.make_contact(customer, "Ann", "Smith", "ann@example.com")

		_sync, name = self.run_step()

		self.assertEqual(name, of_shop)
		# Without a Customer of the shop, the oldest of the others
		frappe.db.set_value("Customer", of_shop, "disabled", 1)
		_sync, name = self.run_step()
		self.assertEqual(name, by_hand)

	def test_a_disabled_customer_is_not_found_by_email(self):
		disabled = self.make_customer("Ann Disabled", "Ann Smith", "Guest-6", disabled=1)
		self.make_contact(disabled, "Ann", "Smith", "ann@example.com")

		_sync, name = self.run_step()

		self.assertNotEqual(name, disabled)
		self.assertEqual(self.get_shops(name), [(SERVER, "Guest-12")])

	def test_a_customer_of_another_name_found_by_email_gets_no_row(self):
		# The email may be someone else's too, so the order says nothing of which shops Bob buys in
		bob = self.make_customer("Bob", "Bob Smith")
		self.make_contact(bob, "Bob", "Smith", "ann@example.com")

		for account in (None, {"username": "ann", "role": "customer"}):
			with self.subTest(account=account):
				sync, name = self.run_step(customer_id=7 if account else 0, account=account)

				self.assertEqual(name, bob)
				self.assertIn("Ann Smith", sync.customer_issues[0])
				self.assertEqual(self.get_shops(bob), [])

	def test_a_registered_customer_is_their_account_which_the_order_does_not_rename(self):
		ann = self.make_customer("Ann", "Ann Old", "ann")
		account = {"email": "ann@account.example.com", "username": "ann", "role": "customer"}

		sync, name = self.run_step(customer_id=7, account=account)

		request = sync.woocommerce_order.current_wc_api.get.call_args
		self.assertEqual(request.args[0], "customers/7")
		self.assertIn("role", request.kwargs["params"]["_fields"].split(","))
		self.assertEqual(name, ann)
		self.assertEqual(frappe.db.get_value("Customer", ann, "customer_name"), "Ann Old")
		self.assertIn("Ann Smith", sync.customer_issues[0])
		# The order's Contact has the email the order gives
		self.assertEqual(frappe.db.get_value("Contact", sync.contact, "email_id"), "ann@example.com")

	def test_a_registered_customer_of_the_orders_name_is_not_flagged(self):
		ann = self.make_customer("Ann", "Ann Smith", "ann")

		sync, name = self.run_step(customer_id=7, account={"username": "ann", "role": "customer"})

		self.assertEqual(name, ann)
		self.assertEqual(sync.customer_issues, [])

	def test_a_new_registered_customer_is_known_by_their_username(self):
		account = {"username": "ann", "avatar_url": "https://a.example.com/ann", "role": "customer"}

		_sync, name = self.run_step(customer_id=7, account=account)

		self.assertEqual(frappe.db.get_value("Customer", name, "image"), "https://a.example.com/ann")
		self.assertEqual(self.get_shops(name), [(SERVER, "ann")])

	def test_a_customer_whose_account_is_gone_is_known_by_email(self):
		_sync, name = self.run_step(customer_id=7)

		self.assertEqual(self.get_shops(name), [(SERVER, "ann@example.com")])

	def test_an_account_no_row_names_goes_to_the_customer_of_its_email_and_gets_its_row(self):
		# Ann ordered as a guest, and has an account now
		ann = self.make_customer("Ann", "Ann Smith", "Guest-5")
		self.make_contact(ann, "Ann", "Smith", "ann@example.com")
		account = {"username": "ann", "role": "customer"}

		sync, name = self.run_step(customer_id=7, account=account)

		self.assertEqual(name, ann)
		self.assertEqual(sync.customer_issues, [])
		self.assertEqual(self.get_shops(ann), [(SERVER, "Guest-5"), (SERVER, "ann")])
		# The account's next order finds her by the row, whatever email it gives
		_sync, name = self.run_step(customer_id=7, account=account, billing_email="ann@new.example.com")
		self.assertEqual(name, ann)
		self.assertEqual(len(self.get_shops(ann)), 2)

	def test_a_disabled_customer_is_not_found_by_account(self):
		# ERPNext refuses a Sales Order for a disabled Customer, so the order would fail on every retry
		disabled = self.make_customer("Ann Disabled", "Ann Smith", "ann", disabled=1)
		ann = self.make_customer("Ann", "Ann Smith", "Guest-5", creation="2026-02-01 10:00:00")
		self.make_contact(ann, "Ann", "Smith", "ann@example.com")
		account = {"username": "ann", "role": "customer"}

		sync, name = self.run_step(customer_id=7, account=account)

		# The order goes to the Customer of its email, which takes the account's row
		self.assertEqual(name, ann)
		self.assertEqual(sync.customer_issues, [])
		self.assertEqual(self.get_shops(ann), [(SERVER, "Guest-5"), (SERVER, "ann")])
		self.assertEqual(self.get_shops(disabled), [(SERVER, "ann")])

	def test_an_account_of_a_merged_customer_goes_to_the_one_it_was_merged_into(self):
		# A merge moves the merged Customer's rows to the one it keeps (record_merge)
		kept = self.make_customer("Kept", "Ann Smith", shops=[(SERVER, "Guest-5"), (SERVER, "ann")])

		sync, name = self.run_step(customer_id=7, account={"username": "ann", "role": "customer"})

		self.assertEqual(name, kept)
		self.assertEqual(sync.customer_issues, [])
		sync.woocommerce_order.current_wc_api.get.assert_called_once()

	def test_an_order_the_shops_staff_placed_is_the_buyers(self):
		admin = self.make_customer("Admin", "Shop Admin", "admin")
		account = {"username": "admin", "avatar_url": "https://a.example.com/admin", "role": "administrator"}

		sync, name = self.run_step(customer_id=1, account=account)

		self.assertNotEqual(name, admin)
		self.assertEqual(
			frappe.db.get_value("Customer", name, ["customer_name", "image"]), ("Ann Smith", None)
		)
		self.assertEqual(self.get_shops(name), [(SERVER, "Guest-12")])
		self.assertEqual(frappe.db.get_value("Customer", admin, "customer_name"), "Shop Admin")
		self.assertEqual(sync.customer_issues, [])

	def test_an_order_the_staff_placed_for_a_customer_finds_them_by_email(self):
		ann = self.make_customer("Ann", "Ann Smith", "ann")
		self.make_contact(ann, "Ann", "Smith", "ann@example.com")

		_sync, name = self.run_step(customer_id=1, account={"username": "manager", "role": "shop_manager"})

		self.assertEqual(name, ann)

	def test_an_order_with_a_tax_id_goes_to_the_customer_with_it(self):
		firm = self.make_customer(
			"Firm", "Firma X sp. z o.o.", "firma", customer_type="Company", tax_id="1234567883"
		)

		sync, name = self.run_step(
			field_map=[TAX_ID_ROW], billing_company="FIRMA X", meta_data=nip("PL 123-456-78-83")
		)

		self.assertEqual(name, firm)
		# The tax ID says which company it is, however the order spells its name
		self.assertEqual(sync.customer_issues, [])
		self.assertEqual(frappe.db.get_value("Customer", firm, "tax_id"), "1234567883")
		self.assertEqual(self.get_shops(firm), [(SERVER, "firma")])

	def test_an_order_with_a_tax_id_goes_to_the_company_made_by_hand_with_it(self):
		firm = self.make_customer("Firm", "Firma X sp. z o.o.", customer_type="Company", tax_id="1234567883")

		sync, name = self.run_step(
			customer_id=7,
			account={"username": "ann", "role": "customer"},
			field_map=[TAX_ID_ROW],
			billing_company="Firma X",
			meta_data=nip("PL1234567883"),
		)

		self.assertEqual(name, firm)
		self.assertEqual(sync.customer_issues, [])
		# Of the shop by its tax ID, not by the account: Ann's own orders are Ann's
		self.assertEqual(self.get_shops(firm), [(SERVER, "TaxID-1234567883")])

	def test_the_company_of_the_orders_shop_comes_first_though_another_is_older(self):
		values = {"customer_type": "Company", "tax_id": "1234567883"}
		self.make_customer("Firm By Hand", "Firma X", creation="2025-01-01 10:00:00", **values)
		of_shop = self.make_customer("Firm", "Firma X", "firma", creation="2026-02-01 10:00:00", **values)

		_sync, name = self.run_step(field_map=[TAX_ID_ROW], meta_data=nip("PL1234567883"))

		self.assertEqual(name, of_shop)

	def test_a_company_without_a_tax_id_never_takes_one_from_a_later_order(self):
		# The account's first order, of a company or a sole trader without a tax ID, made an Individual, as a company has a tax ID,
		# whose Sales Order was placed without it. The next order of the same name with a tax ID must not give it
		# the tax ID: the first order would then be invoiced to the company.
		for account in ({"username": "ann", "role": "customer"}, None):
			with self.subTest(account=account):
				first, name = self.run_step(
					customer_id=7 if account else 0,
					account=account,
					field_map=[TAX_ID_ROW],
					billing_company="Firma X",
				)
				self.assertEqual(
					frappe.db.get_value("Customer", name, ["customer_type", "tax_id"]), ("Individual", None)
				)
				self.assertEqual(first.order_tax_id, "")

				sync, firm = self.run_step(
					customer_id=7 if account else 0,
					account=account,
					field_map=[TAX_ID_ROW],
					billing_company="Firma X",
					meta_data=nip("PL1234567883"),
				)

				self.assertNotEqual(firm, name)
				self.assertIsNone(frappe.db.get_value("Customer", name, "tax_id"))
				self.assertEqual(
					frappe.db.get_value("Customer", firm, ["customer_name", "customer_type", "tax_id"]),
					("Firma X", "Company", "1234567883"),
				)
				self.assertEqual(self.get_shops(firm), [(SERVER, "TaxID-1234567883")])
				self.assertEqual((sync.order_tax_id, sync.customer_issues), ("1234567883", []))
				# Each later order finds its own
				self.assertEqual(
					self.run_step(
						customer_id=7 if account else 0,
						account=account,
						field_map=[TAX_ID_ROW],
						billing_company="Firma X",
					)[1],
					name,
				)
				frappe.db.set_value("Customer", firm, "disabled", 1)

	def test_a_customer_found_by_tax_id_keeps_its_own(self):
		# Made by hand with the tax ID written otherwise: it keeps it as it is
		firm = self.make_customer("Firm", "Firma X", customer_type="Company", tax_id="PL 123-456-78-83")

		_sync, name = self.company_order(tax_id="1234567883")

		self.assertEqual(name, firm)
		self.assertEqual(frappe.db.get_value("Customer", firm, "tax_id"), "PL 123-456-78-83")

	def test_a_person_buying_for_their_company_gets_a_customer_of_the_company(self):
		ann = self.make_customer("Ann", "Ann Smith", "ann")

		sync, name = self.run_step(
			customer_id=7,
			account={"username": "ann", "role": "customer"},
			field_map=[TAX_ID_ROW],
			billing_company="Firma X",
			meta_data=nip("PL1234567883"),
		)

		self.assertNotEqual(name, ann)
		self.assertEqual(
			frappe.db.get_value("Customer", name, ["customer_name", "customer_type", "tax_id"]),
			("Firma X", "Company", "1234567883"),
		)
		self.assertEqual(self.get_shops(name), [(SERVER, "TaxID-1234567883")])
		self.assertIsNone(frappe.db.get_value("Customer", ann, "tax_id"))
		self.assertEqual(sync.customer_issues, [])

	def test_a_guests_company_order_gets_a_customer_with_its_tax_id(self):
		_sync, name = self.run_step(
			field_map=[TAX_ID_ROW], billing_company="Firma X", meta_data=nip("PL1234567883")
		)

		self.assertEqual(
			frappe.db.get_value("Customer", name, ["customer_type", "tax_id"]), ("Company", "1234567883")
		)
		# Known by its tax ID, as a company's Customer always is
		self.assertEqual(self.get_shops(name), [(SERVER, "TaxID-1234567883")])

	def company_order(self, company="Firma X", tax_id="PL1234567883", **values):
		"""
		The customer step of an order of Ann Smith's for a company, with its tax ID
		"""
		return self.run_step(field_map=[TAX_ID_ROW], billing_company=company, meta_data=nip(tax_id), **values)

	def private_order(self, **values):
		"""
		The customer step of an order of Ann Smith's without a tax ID, in a shop that asks for one
		"""
		return self.run_step(field_map=[TAX_ID_ROW], **values)

	def test_an_accounts_order_without_a_tax_id_after_one_with_it_goes_to_the_persons_customer(self):
		account = {"username": "ann", "avatar_url": "https://a.example.com/ann", "role": "customer"}

		sync, firm = self.company_order(customer_id=7, account=account)

		# The company's Customer is known by its tax ID, not by Ann's account, nor with her picture
		self.assertEqual(
			frappe.db.get_value("Customer", firm, ["customer_name", "tax_id", "image"]),
			("Firma X", "1234567883", None),
		)
		self.assertEqual(self.get_shops(firm), [(SERVER, "TaxID-1234567883")])
		self.assertEqual(sync.order_tax_id, "1234567883")

		sync, ann = self.private_order(customer_id=7, account=account)

		# Ann's own purchase is hers, though the company's Contact has her email
		self.assertNotEqual(ann, firm)
		self.assertEqual(
			frappe.db.get_value("Customer", ann, ["customer_name", "customer_type", "tax_id", "image"]),
			("Ann Smith", "Individual", None, "https://a.example.com/ann"),
		)
		self.assertEqual(self.get_shops(ann), [(SERVER, "ann")])
		self.assertEqual((sync.customer_issues, sync.order_tax_id), ([], ""))

		# Each next order finds its own
		self.assertEqual(self.private_order(customer_id=7, account=account)[1], ann)
		self.assertEqual(self.company_order(customer_id=7, account=account)[1], firm)
		self.assertEqual(self.get_shops(firm), [(SERVER, "TaxID-1234567883")])
		self.assertEqual(self.get_shops(ann), [(SERVER, "ann")])

	def test_a_guests_order_without_a_tax_id_after_one_with_it_goes_to_the_persons_customer(self):
		_sync, firm = self.company_order()
		self.assertEqual(frappe.db.get_value("Contact", _sync.contact, "email_id"), "ann@example.com")

		sync, ann = self.private_order(woocommerce_id="13", name=f"{SERVER}~13")

		self.assertNotEqual(ann, firm)
		self.assertEqual(
			frappe.db.get_value("Customer", ann, ["customer_name", "tax_id"]), ("Ann Smith", None)
		)
		self.assertEqual(self.get_shops(ann), [(SERVER, "Guest-13")])
		self.assertEqual(sync.customer_issues, [])
		# Her next order finds her by email, and the company's by its tax ID
		self.assertEqual(self.private_order()[1], ann)
		self.assertEqual(self.company_order()[1], firm)

	def test_an_order_without_a_tax_id_never_goes_to_a_customer_with_one(self):
		# A company's Customer of the account's row and email, as the sync made them before it kept them apart,
		# and one made by hand
		firm = self.make_customer(
			"Firm", "Firma X", "ann", customer_type="Company", tax_id="1234567883", creation="2025-01-01"
		)
		self.make_contact(firm, "Ann", "Smith", "ann@example.com")
		by_hand = self.make_customer("Ann By Hand", "Ann Smith", tax_id="PL0001112233", creation="2025-01-01")
		self.make_contact(by_hand, "Ann", "Smith", "ann@example.com")
		ann_account = {"username": "ann", "role": "customer"}

		for account in (None, ann_account):
			with self.subTest(account=account):
				sync, name = self.private_order(customer_id=7 if account else 0, account=account)

				self.assertNotIn(name, (firm, by_hand))
				self.assertIsNone(frappe.db.get_value("Customer", name, "tax_id"))
				self.assertEqual(sync.customer_issues, [])
		# The guest's Customer, which the account's order found by email and gave the account's row, is the
		# account's from now on. The company keeps the row, which no longer finds it.
		self.assertEqual(self.get_shops(name), [(SERVER, "Guest-12"), (SERVER, "ann")])
		self.assertEqual(self.private_order(customer_id=7, account=ann_account)[1], name)
		self.assertEqual(self.get_shops(firm), [(SERVER, "ann")])

	def test_a_sole_traders_firm_of_their_own_name_and_their_own_customer_are_two(self):
		account = {"username": "ann", "role": "customer"}

		# The firm first, then a private purchase
		_sync, firm = self.company_order("Ann Smith", customer_id=7, account=account)
		sync, ann = self.private_order(customer_id=7, account=account)

		self.assertNotEqual(ann, firm)
		self.assertEqual(
			frappe.db.get_value("Customer", firm, ["customer_name", "customer_type", "tax_id"]),
			("Ann Smith", "Company", "1234567883"),
		)
		self.assertEqual(
			frappe.db.get_value("Customer", ann, ["customer_name", "customer_type", "tax_id"]),
			("Ann Smith", "Individual", None),
		)
		self.assertEqual(sync.customer_issues, [])

	def test_a_sole_traders_own_customer_does_not_take_their_firms_tax_id(self):
		# A private purchase first, then one for the firm, of her name or with none
		ann = self.make_customer("Ann", "Ann Smith", "ann")
		self.make_contact(ann, "Ann", "Smith", "ann@example.com")

		firms = set()
		for company in ("Ann Smith", ""):
			with self.subTest(company=company):
				sync, firm = self.company_order(
					company, customer_id=7, account={"username": "ann", "role": "customer"}
				)
				firms.add(firm)

				self.assertNotEqual(firm, ann)
				self.assertEqual(frappe.db.get_value("Customer", firm, "tax_id"), "1234567883")
				self.assertEqual(self.get_shops(firm), [(SERVER, "TaxID-1234567883")])
				self.assertIsNone(frappe.db.get_value("Customer", ann, "tax_id"))
				self.assertEqual(sync.customer_issues, [])
		# Both orders were the one firm's
		self.assertEqual(len(firms), 1)

	def test_orders_of_one_company_go_to_one_customer(self):
		_sync, firm = self.company_order(customer_id=7, account={"username": "ann", "role": "customer"})
		# Another of its people, as a guest, writing its tax ID otherwise
		_sync, name = self.company_order(
			"FIRMA X", "123-456-78-83", billing_first_name="Bob", billing_email="bob@example.com"
		)

		self.assertEqual(name, firm)
		self.assertEqual(self.get_shops(firm), [(SERVER, "TaxID-1234567883")])

	def test_an_order_the_staff_placed_for_a_company_and_one_for_its_person_are_two(self):
		admin = self.make_customer("Admin", "Shop Admin", "admin")
		staff = {"username": "admin", "role": "administrator"}

		_sync, firm = self.company_order(customer_id=1, account=staff)
		sync, ann = self.private_order(customer_id=1, account=staff)

		self.assertNotIn(firm, (admin, ann))
		self.assertEqual(self.get_shops(firm), [(SERVER, "TaxID-1234567883")])
		self.assertIsNone(frappe.db.get_value("Customer", ann, "tax_id"))
		self.assertEqual(self.get_shops(ann), [(SERVER, "Guest-12")])
		self.assertEqual(self.get_shops(admin), [(SERVER, "admin")])
		self.assertEqual(sync.customer_issues, [])

	def test_the_sales_order_keeps_the_tax_id_the_order_was_placed_with(self):
		# As KSeF writes a NIP, however it was typed
		for step, tax_id, kept in (
			(self.company_order, "PL 123-456-78-83", "1234567883"),
			(self.company_order, "DE 123 456 789", "DE123456789"),
			(self.private_order, None, ""),
		):
			with self.subTest(tax_id=tax_id):
				sync, name = step(tax_id=tax_id) if tax_id else step()
				sales_order = _dict()

				sync.set_customer_in_sales_order(sales_order)

				self.assertEqual(sales_order.customer, name)
				self.assertEqual(sales_order.woocommerce_tax_id, kept)
				self.assertEqual(frappe.db.get_value("Customer", name, "tax_id"), kept or None)

	def test_what_is_no_tax_id_makes_a_private_purchase_flagged(self):
		ann = self.make_customer("Ann", "Ann Smith", "Guest-5")
		self.make_contact(ann, "Ann", "Smith", "ann@example.com")

		# A NIP with a wrong check digit, a word with digits, a foreign number without its country code
		for typed in ("1234567890", "brak 123", "123456789", "PL 123-456-78-80"):
			with self.subTest(typed=typed):
				sync, name = self.run_step(field_map=[TAX_ID_ROW], meta_data=nip(typed))

				self.assertEqual(name, ann)
				self.assertEqual(
					(sync.order_tax_id, frappe.db.get_value("Customer", ann, "tax_id")), ("", None)
				)
				self.assertEqual(len(sync.customer_issues), 1)
				self.assertIn(typed, sync.customer_issues[0])
				self.assertIn("isn't a valid NIP", sync.customer_issues[0])

	def test_what_says_there_is_no_tax_id_is_none(self):
		# Before, every "-" made a company's Customer, and every "brak" went to the first Customer of that tax ID
		brak = self.make_customer("Brak", "Bob Brak", customer_type="Company", tax_id="brak")

		names = set()
		for typed in ("-", "brak", "nie dotyczy", " "):
			with self.subTest(typed=typed):
				sync, name = self.company_order(tax_id=typed)
				names.add(name)

				self.assertNotEqual(name, brak)
				self.assertIsNone(frappe.db.get_value("Customer", name, "tax_id"))
				self.assertEqual((sync.order_tax_id, sync.customer_issues), ("", []))
		# Ann's, found by her email from the second on
		self.assertEqual(len(names), 1)

	def test_every_order_of_arrival_keeps_each_order_on_a_customer_of_its_tax_id(self):
		"""
		An account's or guest's orders, of a person, of a sole trader's firm of their name without and with a NIP,
		of another company, and with something that isn't a NIP, in every order they can come in, and every start
		of one. However they come, each order ends on a Customer whose tax ID is the one it was placed with, or
		that has none when it had none, and stays there: the invariant polish_payments invoices by.
		"""
		kinds = {
			"private": {},
			"sole trader without a NIP": {"billing_company": "Ann Smith"},
			"sole trader": {"billing_company": "Ann Smith", "meta_data": nip("PL 123-456-78-83")},
			"other company": {"billing_company": "Firma Y", "meta_data": nip("5260250995")},
			"not a NIP": {"billing_company": "Ann Smith", "meta_data": nip("123")},
		}
		arrivals = 0

		def arrive(placed: list, customer_id, account) -> None:
			"""
			Each kind not placed yet comes next, on top of what came before, which is checked again after it
			"""
			nonlocal arrivals
			for kind in kinds:
				if kind in (row[0] for row in placed):
					continue
				savepoint = f"arrival_{len(placed)}"
				frappe.db.savepoint(savepoint)
				order_id = 20 + len(placed)
				sync, name = self.run_step(
					customer_id=customer_id,
					account=account,
					field_map=[TAX_ID_ROW],
					woocommerce_id=str(order_id),
					name=f"{SERVER}~{order_id}",
					**kinds[kind],
				)
				arrival = [*placed, (kind, name, sync.order_tax_id)]
				with self.subTest(customer_id=customer_id, arrival=[row[0] for row in arrival]):
					# Only what isn't a NIP is flagged: every Customer is the order's own
					self.assertEqual(len(sync.customer_issues), kind == "not a NIP", sync.customer_issues)
					self.check_arrival(arrival)
				arrivals += 1
				arrive(arrival, customer_id, account)
				frappe.db.rollback(save_point=savepoint)

		arrive([], 7, {"username": "ann", "role": "customer"})
		arrive([], 0, None)
		# Every start of each of the 120 orders, for an account and a guest
		self.assertEqual(arrivals, 2 * (5 + 20 + 60 + 120 + 120))

	def check_arrival(self, placed: list) -> None:
		for kind, name, order_tax_id in placed:
			self.assertEqual(
				normalise_tax_id(frappe.db.get_value("Customer", name, "tax_id")),
				normalise_tax_id(order_tax_id),
				(kind, name),
			)
		by_kind = {kind: name for kind, name, _tax_id in placed}
		# A company is one Customer, and the person's orders, without a NIP, go to another
		companies = [by_kind.get("sole trader"), by_kind.get("other company")]
		persons = {
			by_kind[kind] for kind in ("private", "sole trader without a NIP", "not a NIP") if kind in by_kind
		}
		self.assertLessEqual(len(persons), 1)
		self.assertFalse(persons & set(companies))
		if all(companies):
			self.assertNotEqual(*companies)

	def test_an_address_the_customer_has_is_used_again_as_it_is(self):
		ann = self.make_customer("Ann", "Ann Smith", "Guest-5")
		self.make_contact(ann, "Ann", "Smith", "ann@example.com")
		# The order's address, written with other capitals and spaces
		address = self.make_address(ann, " order  street 1", city="KRAKÓW")
		fields = ["address_line1", "city", "phone", "address_title"]
		written = frappe.db.get_value("Address", address, fields)

		sync, _name = self.run_step()

		self.assertEqual((sync.billing_address, sync.shipping_address), (address, address))
		# Only made the Customer's primary one, which ERPNext marks it as when it saves the Customer
		self.assertEqual(frappe.db.get_value("Address", address, fields), written)
		self.assertEqual(len(get_addresses_linking_to("Customer", ann)), 1)

	def test_a_shipping_address_of_its_own_gets_an_address_of_its_own(self):
		sync, _name = self.run_step(
			shipping_first_name="Bob", shipping_last_name="Smith", shipping_address_1="Gift Street 2"
		)

		self.assertNotEqual(sync.shipping_address, sync.billing_address)
		shipping = frappe.get_doc("Address", sync.shipping_address)
		# Titled for whom it is, and reached at the billing phone, as it has none of its own
		self.assertEqual(
			(shipping.address_title, shipping.address_type, shipping.phone),
			("Bob Smith", "Shipping", "555-0100"),
		)
		self.assertEqual((shipping.is_primary_address, shipping.is_shipping_address), (0, 1))
		self.assertEqual(
			frappe.db.get_value(
				"Address", sync.billing_address, ["is_primary_address", "is_shipping_address"]
			),
			(1, 0),
		)

	def make_recipient(self, customer, first_name, last_name, phone=None, email=None, address=None) -> str:
		"""
		The Contact of someone a parcel was shipped to for the Customer
		"""
		contact = frappe.get_doc(
			{
				"doctype": "Contact",
				"first_name": first_name,
				"last_name": last_name,
				"address": address,
				"woocommerce_recipient": 1,
				"links": [{"link_doctype": "Customer", "link_name": customer}],
			}
		)
		if phone:
			contact.append("phone_nos", {"phone": phone, "is_primary_phone": 1, "is_primary_mobile_no": 1})
		if email:
			contact.append("email_ids", {"email_id": email, "is_primary": 1})
		return contact.insert().name

	def customer_contacts(self, customer) -> set[str]:
		return set(
			frappe.get_all(
				"Dynamic Link",
				filters={"parenttype": "Contact", "link_doctype": "Customer", "link_name": customer},
				pluck="parent",
			)
		)

	def test_a_gift_order_gives_its_recipient_a_contact_at_the_shipping_address(self):
		sync, name = self.run_step(
			shipping_first_name="Bob",
			shipping_last_name="Nowak",
			shipping_company="Nowak Garden",
			shipping_address_1="Gift Street 2",
			shipping_phone="600 100 200",
		)

		contact = frappe.get_doc("Contact", sync.recipient_contact)
		self.assertEqual(
			(contact.first_name, contact.last_name, contact.company_name, contact.phone, contact.mobile_no),
			("Bob", "Nowak", "Nowak Garden", "+48600100200", "+48600100200"),
		)
		# No email, as the shipping address has none, so the buyer gets the carrier's notices
		self.assertEqual(contact.email_ids, [])
		self.assertEqual(
			(contact.address, contact.woocommerce_recipient, contact.is_primary_contact),
			(sync.shipping_address, 1, 0),
		)
		self.assertEqual(
			[(link.link_doctype, link.link_name) for link in contact.links], [("Customer", name)]
		)

		# The order is the buyer's: the Sales Order and the Customer keep her Contact
		self.assertEqual(self.customer_contacts(name), {sync.contact, sync.recipient_contact})
		sales_order = frappe.new_doc("Sales Order")
		sync.set_customer_in_sales_order(sales_order)
		self.assertEqual(
			(sales_order.contact_person, sales_order.contact_display), (sync.contact, "Ann Smith")
		)
		self.assertEqual(frappe.db.get_value("Customer", name, "customer_primary_contact"), sync.contact)
		# Which names the recipient's, for the parcel's label
		self.assertEqual(sales_order.woocommerce_recipient_contact, sync.recipient_contact)

	def test_a_recipient_without_a_phone_has_none(self):
		sync, _name = self.run_step(
			shipping_first_name="Bob",
			shipping_last_name="Nowak",
			shipping_address_1="Gift Street 2",
			billing_phone="500 100 200",
		)

		# The Address is reached at the billing phone, but the shop has no phone of the recipient: a shipping
		# service falls back to the buyer's itself
		self.assertEqual(frappe.db.get_value("Address", sync.shipping_address, "phone"), "+48500100200")
		contact = frappe.get_doc("Contact", sync.recipient_contact)
		self.assertEqual(
			(contact.phone or None, contact.mobile_no or None, contact.phone_nos), (None, None, [])
		)

	def test_a_recipient_at_the_billing_address_gets_no_contact(self):
		# Another name at the billing address, which is then the same Address, as only its title would differ.
		# A Contact there would read as the buyer's.
		sync, name = self.run_step(
			shipping_first_name="Bob",
			shipping_last_name="Nowak",
			billing_phone="600 100 200",
			shipping_phone="600 100 200",
		)

		self.assertEqual(sync.shipping_address, sync.billing_address)
		self.assertIsNone(sync.recipient_contact)
		self.assertEqual(self.customer_contacts(name), {sync.contact})

	def test_another_order_to_the_recipient_there_takes_their_contact(self):
		gift = {
			"shipping_first_name": "Bob",
			"shipping_last_name": "Nowak",
			"shipping_address_1": "Gift Street 2",
		}
		# The Address is the same one when its lines and phone are: a shipping address without a phone of its own
		# has the billing phone, so the buyer's next order without the recipient's phone ships to it again
		phone = {"billing_phone": "600 100 200"}
		first, name = self.run_step(**gift, **phone, shipping_phone="600 100 200")

		second, second_name = self.run_step(**{**gift, "shipping_first_name": "BOB "}, **phone)

		self.assertEqual((second_name, second.recipient_contact), (name, first.recipient_contact))
		self.assertEqual(len(self.customer_contacts(name)), 2)
		# With this order's shipping phone, none, rather than the one of the order before
		contact = frappe.get_doc("Contact", second.recipient_contact)
		self.assertEqual(
			(contact.phone or None, contact.mobile_no or None, contact.phone_nos), (None, None, [])
		)

		self.assertEqual(second.shipping_address, first.shipping_address)

		third, _name = self.run_step(**gift, **phone, shipping_phone="600 100 200")
		self.assertEqual(third.recipient_contact, first.recipient_contact)
		contact = frappe.get_doc("Contact", third.recipient_contact)
		self.assertEqual((contact.phone, contact.mobile_no), ("+48600100200", "+48600100200"))
		self.assertEqual(len(contact.phone_nos), 1)

	def test_a_later_order_to_the_address_without_a_recipient_names_none(self):
		gift = {
			"shipping_first_name": "Bob",
			"shipping_last_name": "Nowak",
			"shipping_address_1": "Gift Street 2",
		}
		first, _name = self.run_step(**gift)
		self.assertTrue(first.recipient_contact)

		# The buyer ships to herself there later: her own name, so no recipient, however the Address is shared
		second, _name = self.run_step(**{**gift, "shipping_first_name": "Ann", "shipping_last_name": "Smith"})

		self.assertIsNone(second.recipient_contact)
		sales_order = frappe.new_doc("Sales Order")
		second.set_customer_in_sales_order(sales_order)
		self.assertIsNone(sales_order.woocommerce_recipient_contact)

	def test_an_order_shipped_to_the_buyer_has_no_recipient(self):
		cases = {
			# The buyer's own other address, under her name however it is written
			"the buyer": {
				"shipping_first_name": "ann",
				"shipping_last_name": " SMITH",
				"shipping_address_1": "Work 3",
			},
			# A company, but no one there
			"no person": {
				"shipping_first_name": "",
				"shipping_last_name": "",
				"shipping_company": "Nowak Garden",
				"shipping_address_1": "Gift Street 2",
			},
			# No shipping address of its own: it ships to the billing one, the buyer's
			"no shipping address": {
				"shipping_first_name": "Bob",
				"shipping_last_name": "Nowak",
				"shipping_address_1": "",
				"shipping_city": "",
				"shipping_postcode": "",
			},
		}
		for case, values in cases.items():
			with self.subTest(case):
				sync, name = self.run_step(**values)

				self.assertIsNone(sync.recipient_contact)
				self.assertEqual(self.customer_contacts(name), {sync.contact})
				sales_order = frappe.new_doc("Sales Order")
				sync.set_customer_in_sales_order(sales_order)
				self.assertIsNone(sales_order.woocommerce_recipient_contact)

	def test_a_buyer_with_only_a_phone_is_never_taken_for_a_recipient(self):
		# Bob got a parcel from Ann, at her phone, and then orders on her account without an email
		ann = self.make_customer("Ann", "Ann Smith", "ann")
		recipient = self.make_recipient(ann, "Bob", "Nowak", phone="+48500100200")

		sync, name = self.run_step(
			customer_id=7,
			account={"username": "ann", "role": "customer"},
			billing_first_name="Bob",
			billing_last_name="Nowak",
			billing_email="",
			billing_phone="500 100 200",
		)

		self.assertEqual(name, ann)
		self.assertNotIn(sync.contact, (None, recipient))
		self.assertEqual(frappe.db.get_value("Contact", sync.contact, "woocommerce_recipient"), 0)

	def test_a_recipients_email_does_not_find_the_customer_who_sent_them_a_parcel(self):
		# A person gave Bob's recipient Contact his email, and Bob then orders as a guest
		ann = self.make_customer("Ann", "Ann Smith", "Guest-5")
		self.make_recipient(ann, "Bob", "Nowak", email="bob@example.com")

		_sync, name = self.run_step(
			billing_first_name="Bob",
			billing_last_name="Nowak",
			billing_email="bob@example.com",
			shipping_first_name="Bob",
			shipping_last_name="Nowak",
		)

		self.assertNotEqual(name, ann)
		self.assertEqual(frappe.db.get_value("Customer", name, "customer_name"), "Bob Nowak")

	def test_an_empty_shipping_address_is_the_billing_one(self):
		sync, _name = self.run_step(
			**{
				f"shipping_{key}": ""
				for key in ("first_name", "last_name", "address_1", "city", "postcode", "country")
			}
		)

		self.assertEqual(sync.shipping_address, sync.billing_address)

	def test_the_sales_order_links_the_address_and_contact_of_its_order(self):
		sync, name = self.run_step(
			shipping_first_name="Bob", shipping_last_name="Smith", shipping_address_1="Gift Street 2"
		)
		sales_order = frappe.new_doc("Sales Order")

		sync.set_customer_in_sales_order(sales_order)

		self.assertEqual(
			(
				sales_order.customer,
				sales_order.customer_address,
				sales_order.shipping_address_name,
				sales_order.contact_person,
			),
			(name, sync.billing_address, sync.shipping_address, sync.contact),
		)
		self.assertEqual(
			(sales_order.contact_display, sales_order.contact_email, sales_order.contact_mobile),
			("Ann Smith", "ann@example.com", "555-0100"),
		)

	def create_sales_order(
		self, sync, customer_issues=(), phone_issues=(), line_issues=(), price_issues=(), totals_issue=None
	):
		"""
		The Sales Order that `sync` makes of an order whose customer step and lines found these issues, and what
		it was flagged with when it was submitted
		"""
		sync.woocommerce_order = _dict(
			woocommerce_server=SERVER,
			woocommerce_id="12",
			number="12",
			woocommerce_date_created="2026-11-03T10:00:00",
			woocommerce_date_modified="2026-11-03T10:00:00",
			currency="PLN",
		)
		sync.line_issues = list(line_issues)
		sync.price_issues = list(price_issues)
		sales_order = MagicMock(flags=_dict(), woocommerce_sync_issue=None, woocommerce_finance_issue=0)
		flagged_at_submit = []
		sales_order.submit.side_effect = lambda: flagged_at_submit.append(sales_order.woocommerce_sync_issue)

		def customer_step():
			sync.customer_issues = list(customer_issues)
			sync.phone_issues = list(phone_issues)
			return "_Test WC Bob"

		with (
			patch.object(sync, "create_or_link_customer_and_address", side_effect=customer_step),
			patch.object(sync, "create_missing_items"),
			patch.object(sync, "add_missing_prices"),
			patch.object(sync, "set_customer_in_sales_order"),
			patch.object(sync, "set_items_in_sales_order"),
			patch.object(sync, "check_totals", return_value=totals_issue),
			patch.object(frappe, "new_doc", return_value=sales_order),
			patch.object(frappe, "get_cached_doc", return_value=make_server()),
		):
			sync.create_sales_order(SUBMIT)
		return sales_order, flagged_at_submit

	def test_what_to_check_about_the_customer_is_flagged_before_the_submit(self):
		_sales_order, flagged_at_submit = self.create_sales_order(
			make_sync(woocommerce_order_name=f"{SERVER}~12"),
			customer_issues=["Placed as Ann Smith, but its Customer is Bob Smith"],
			line_issues=["Line 1 has no Item"],
		)

		# Flagged, the Sales Order isn't invoiced until a person has looked at it
		self.assertEqual(
			flagged_at_submit, ["Placed as Ann Smith, but its Customer is Bob Smith; Line 1 has no Item"]
		)

	def test_a_new_sales_order_gets_the_utm_values_of_its_order(self):
		utm = {"utm_source": "google", "utm_medium": "cpc"}
		with patch.object(sync_sales_orders, "get_utm_values", return_value=utm) as get_utm:
			sales_order, _flagged_at_submit = self.create_sales_order(
				make_sync(woocommerce_order_name=f"{SERVER}~12")
			)

		get_utm.assert_called_once()
		sales_order.update.assert_called_once_with(utm)

	def test_a_phone_erpnext_can_not_take_is_flagged_by_the_sync(self):
		customer_issue = "Placed as Ann Smith, but its Customer is Bob Smith"
		phone_issue = "The billing phone 1 / 2 isn't a number ERPNext takes"
		line_issue = "Line 1 has no Item"

		sales_order, flagged_at_submit = self.create_sales_order(
			make_sync(woocommerce_order_name=f"{SERVER}~12"),
			customer_issues=[customer_issue],
			phone_issues=[phone_issue],
			line_issues=[line_issue],
		)

		self.assertEqual(flagged_at_submit, ["; ".join([customer_issue, phone_issue, line_issue])])
		sales_order.add_comment.assert_not_called()

	def test_an_import_tells_of_a_phone_erpnext_can_not_take_in_a_comment(self):
		note = "The billing phone <1> / 2 isn't a number ERPNext takes"
		importer = order_import.OrderImport(MagicMock(), f"{SERVER}~12")

		sales_order, flagged_at_submit = self.create_sales_order(importer, phone_issues=[note])

		# A flag would hold back the invoice of an order that shipped long ago
		self.assertEqual(flagged_at_submit, [None])
		sales_order.add_comment.assert_called_once_with("Comment", frappe.utils.escape_html(note))

	def test_an_item_without_a_price_is_flagged_by_the_sync(self):
		# A person gives it its price, which ERPNext doesn't take from the order
		note = "Item MUG has no price in Price List Shop"

		sales_order, flagged_at_submit = self.create_sales_order(
			make_sync(woocommerce_order_name=f"{SERVER}~12"),
			line_issues=["Line 1 has no Item"],
			price_issues=[note],
		)

		self.assertEqual(flagged_at_submit, [f"{note}; Line 1 has no Item"])
		sales_order.add_comment.assert_not_called()

	def test_only_what_may_make_the_invoice_wrong_holds_it(self):
		phone_note = "The billing phone 1 / 2 isn't a number ERPNext takes"
		price_note = "Item MUG has no price in Price List Shop"
		for issues, finance in (
			({"customer_issues": ["Placed as Ann Smith, but its Customer is Bob Smith"]}, 1),
			({"line_issues": ["Line 1 has no Item"]}, 1),
			({"totals_issue": "The Sales Order totals 20 while WooCommerce has 18"}, 1),
			(
				{"phone_issues": [phone_note], "price_issues": [price_note], "totals_issue": "Totals differ"},
				1,
			),
			# The courier's phone and an Item without a price leave the invoice right
			({"phone_issues": [phone_note], "price_issues": [price_note]}, 0),
		):
			with self.subTest(issues):
				sales_order, flagged_at_submit = self.create_sales_order(
					make_sync(woocommerce_order_name=f"{SERVER}~12"), **issues
				)
				self.assertTrue(flagged_at_submit[0])
				self.assertEqual(sales_order.woocommerce_finance_issue, finance)
				self.assertEqual(
					order_status.has_open_finance_issue(
						_dict(woocommerce_finance_issue=sales_order.woocommerce_finance_issue)
					),
					bool(finance),
				)

	def test_an_import_tells_of_an_item_without_a_price_in_a_comment(self):
		phone_note = "The billing phone 1 / 2 isn't a number ERPNext takes"
		price_note = "Item MUG has no price in Price List Shop"
		importer = order_import.OrderImport(MagicMock(), f"{SERVER}~12")

		sales_order, flagged_at_submit = self.create_sales_order(
			importer, phone_issues=[phone_note], price_issues=[price_note]
		)

		self.assertEqual(flagged_at_submit, [None])
		sales_order.add_comment.assert_called_once_with(
			"Comment", f"{frappe.utils.escape_html(phone_note)}<br>{frappe.utils.escape_html(price_note)}"
		)

	def test_tax_ids_are_compared_however_they_are_written(self):
		for tax_id in ("PL 123-456-78-83", "pl1234567883", "123 456 78 83"):
			with self.subTest(tax_id=tax_id):
				self.assertEqual(normalise_tax_id(tax_id), "1234567883")
		self.assertEqual(normalise_tax_id(None), "")

	def test_phone_numbers_are_cleaned_as_erpnext_takes_them(self):
		for typed, cleaned in (
			# Taken as they are, so the Addresses made from them still match
			("555-0100", "555-0100"),
			("+48 (12) 345 67 89", "+48 (12) 345 67 89"),
			("-", "-"),
			# En dash, em dash and minus sign
			("+48 \u2013 500-100-200", "+48 - 500-100-200"),
			("500\u2014100\u2014200", "500-100-200"),
			("500\u2212100\u2212200", "500-100-200"),
			# No-break and thin spaces
			("500\u00a0100\u00a0200", "500 100 200"),
			("500\u2009100\u2009200", "500 100 200"),
			# Full-width digits and plus sign
			("\uff0b48 \uff15\uff10\uff10 100 200", "+48 500 100 200"),
			# Other characters are dropped
			("tel. 500 100 200", "500 100 200"),
			("500/100/200", "500 100 200"),
			# Still too long for ERPNext, so left out
			("+48 500 100 200 / +48 600 100 200", ""),
			("brak", ""),
			(None, ""),
		):
			with self.subTest(typed=typed):
				self.assertEqual(clean_phone(typed), cleaned)

	def test_phone_numbers_get_their_country_code(self):
		for typed, region, international in (
			("500 100 200", "PL", "+48500100200"),
			("+48 500-100-200", "PL", "+48500100200"),
			("48500100200", "PL", "+48500100200"),
			("0048 500 100 200", "PL", "+48500100200"),
			("(+48) 500 100 200", "PL", "+48500100200"),
			("22 123 45 67", "PL", "+48221234567"),
			# One the numbering plan doesn't know is kept, as writing it otherwise could change it
			("555-0100", "PL", "555-0100"),
			("0 22 123 45 67", "PL", "0 22 123 45 67"),
			("500100200", "DE", "500100200"),
			("030 1234567", "DE", "+49301234567"),
			# A number with a code of its own keeps it
			("+49 30 1234567", "PL", "+49301234567"),
			# E.164 has no place for an extension
			("500100200#12", "PL", "500100200#12"),
			# Without a country, only a number that gives its code can be read
			("500100200", None, "500100200"),
			("+48 500 100 200", None, "+48500100200"),
			(None, "PL", ""),
		):
			with self.subTest(typed=typed, region=region):
				self.assertEqual(international_phone(typed, region), international)

	def test_a_number_gets_its_country_code_on_the_address_contact_and_sales_order(self):
		sync, _name = self.run_step(billing_phone="500 100 200")
		sales_order = frappe.new_doc("Sales Order")

		sync.set_customer_in_sales_order(sales_order)

		self.assertEqual(frappe.db.get_value("Address", sync.billing_address, "phone"), "+48500100200")
		self.assertEqual(frappe.db.get_value("Contact", sync.contact, "phone"), "+48500100200")
		self.assertEqual(
			(sales_order.contact_phone, sales_order.contact_mobile), ("+48500100200", "+48500100200")
		)

	def test_an_address_stored_without_the_country_code_is_used_again(self):
		ann = self.make_customer("Ann", "Ann Smith", "Guest-5")
		self.make_contact(ann, "Ann", "Smith", "ann@example.com")
		address = self.make_address(ann, "Order Street 1", phone="500100200")

		sync, _name = self.run_step(billing_phone="+48 500 100 200")

		self.assertEqual((sync.billing_address, sync.shipping_address), (address, address))
		# The sync never edits an Address, so it keeps the number as it was stored
		self.assertEqual(frappe.db.get_value("Address", address, "phone"), "500100200")

	def test_an_order_without_an_email_finds_the_contact_of_its_number_however_written(self):
		ann = self.make_customer("Ann", "Ann Smith", "ann")
		contact = (
			frappe.get_doc(
				{
					"doctype": "Contact",
					"first_name": "Ann",
					"last_name": "Smith",
					"phone_nos": [{"phone": "500100200", "is_primary_phone": 1}],
					"links": [{"link_doctype": "Customer", "link_name": ann}],
				}
			)
			.insert()
			.name
		)

		sync, name = self.run_step(
			customer_id=7,
			account={"username": "ann", "role": "customer"},
			billing_email="",
			billing_phone="+48 500 100 200",
		)

		self.assertEqual((name, sync.contact), (ann, contact))

	def test_a_phone_typed_with_a_dash_is_cleaned_on_the_address_and_contact(self):
		sync, _name = self.run_step(billing_phone="+48 \u2013 500-100-200")

		self.assertEqual(frappe.db.get_value("Address", sync.billing_address, "phone"), "+48500100200")
		self.assertEqual(frappe.db.get_value("Contact", sync.contact, "phone"), "+48500100200")
		self.assertEqual(sync.phone_issues, [])

	def test_a_phone_erpnext_can_not_take_is_left_out_and_noted(self):
		typed = "+48 500 100 200 / +48 600 100 200"

		sync, _name = self.run_step(billing_phone=typed)

		self.assertFalse(frappe.db.get_value("Address", sync.billing_address, "phone"))
		contact = frappe.get_doc("Contact", sync.contact)
		self.assertEqual((contact.email_id, contact.phone_nos), ("ann@example.com", []))
		self.assertEqual(len(sync.phone_issues), 1)
		self.assertIn(typed, sync.phone_issues[0])

	def test_a_shipping_phone_erpnext_can_not_take_gives_way_to_the_billing_one(self):
		typed = "+48 500 100 200 / +48 600 100 200"

		sync, _name = self.run_step(
			shipping_first_name="Bob",
			shipping_last_name="Smith",
			shipping_address_1="Gift Street 2",
			shipping_phone=typed,
		)

		self.assertEqual(frappe.db.get_value("Address", sync.shipping_address, "phone"), "555-0100")
		self.assertEqual(len(sync.phone_issues), 1)
		self.assertIn(typed, sync.phone_issues[0])

	def test_a_phone_field_without_a_number_is_left_out_unnoted(self):
		sync, _name = self.run_step(billing_phone="brak")

		self.assertFalse(frappe.db.get_value("Address", sync.billing_address, "phone"))
		self.assertEqual(sync.phone_issues, [])
