# Copyright (c) 2026, Karol Parzonka and Contributors
# See license.txt

from unittest.mock import MagicMock, patch

import frappe
from frappe import _dict
from frappe.tests import IntegrationTestCase

from woocommerce_conduit.tasks import stock_update
from woocommerce_conduit.tasks.product_push import PushResult
from woocommerce_conduit.tasks.stock_update import (
	PENDING_ITEMS_FLAG,
	apply_stock_value_hooks,
	enqueue_stock_update,
	forget_pending_stock_updates,
	get_reservation,
	get_warehouses_with_descendants,
	get_woocommerce_stock_values,
	push_pending_stock_updates,
	update_stock_levels_for_all_enabled_items_in_background,
	update_stock_levels_for_woocommerce_item,
	update_stock_levels_from_ledger,
	update_stock_levels_of_items,
	update_stock_levels_on_woocommerce_site,
)
from woocommerce_conduit.tests import integrations_switch

BINS = [
	_dict(warehouse="Stores", actual_qty=7.6, reserved_qty=2),
	_dict(warehouse="Shop Floor", actual_qty=3, reserved_qty=0),
	_dict(warehouse="Elsewhere", actual_qty=40, reserved_qty=0),
]


def make_server(**values):
	return _dict(
		{
			"name": "one.example.com",
			"enabled": 1,
			"enable_stock_level_synchronisation": 1,
			"warehouses": [_dict(warehouse="Stores"), _dict(warehouse="Shop Floor")],
			"subtract_reserved_stock": 0,
			"push_zero_stock_for_disabled_items": 0,
			**values,
		}
	)


def add_backorders(item, wc_server, bins, stock_values):
	# An extension in the way a supplier app would write one
	if stock_values["stock_quantity"] <= 0:
		return {**stock_values, "backorders": "notify"}
	return None


def stock_values(server, bins=BINS, item_disabled=False, conversion_factor=1.0):
	# The warehouses aren't groups, so they stand for themselves
	with patch.object(
		stock_update,
		"get_warehouses_with_descendants",
		side_effect=lambda rows: {row.warehouse for row in rows or []},
	):
		return get_woocommerce_stock_values(
			server, bins, item_disabled=item_disabled, conversion_factor=conversion_factor
		)


class TestStockValues(IntegrationTestCase):
	def test_the_stock_of_the_servers_warehouses_is_rounded_down(self):
		self.assertEqual(stock_values(make_server()), {"manage_stock": 1, "stock_quantity": 10})

	def test_reserved_stock_can_be_subtracted(self):
		values = stock_values(make_server(subtract_reserved_stock=1))

		self.assertEqual(values["stock_quantity"], 8)

	def test_the_quantity_is_never_negative(self):
		bins = [_dict(warehouse="Stores", actual_qty=1, reserved_qty=3)]

		values = stock_values(make_server(subtract_reserved_stock=1), bins=bins)

		self.assertEqual(values["stock_quantity"], 0)

	def test_a_disabled_item_has_no_stock(self):
		self.assertEqual(stock_values(make_server(), item_disabled=True)["stock_quantity"], 0)

	def test_stock_in_sales_units_is_whole_units(self):
		bins = [_dict(warehouse="Stores", actual_qty=52900, reserved_qty=0)]
		self.assertEqual(stock_values(make_server(), bins=bins, conversion_factor=1000)["stock_quantity"], 52)

		# Not 29.999...
		bins = [_dict(warehouse="Stores", actual_qty=3, reserved_qty=0)]
		self.assertEqual(stock_values(make_server(), bins=bins, conversion_factor=0.1)["stock_quantity"], 30)

	def test_the_shops_backorder_setting_is_left_alone(self):
		self.assertNotIn("backorders", stock_values(make_server(), bins=BINS[2:]))


class TestWarehouses(IntegrationTestCase):
	def test_a_group_counts_with_the_warehouses_under_it(self):
		# As ERPNext's get_child_warehouses has them: the warehouses under it, and itself
		tree = {"All Stores": ["Stores", "Shop Floor", "All Stores"], "Elsewhere": ["Elsewhere"]}
		rows = [_dict(warehouse="All Stores"), _dict(warehouse="Elsewhere"), _dict(warehouse=None)]

		with patch.object(stock_update, "get_child_warehouses", side_effect=lambda name: tree[name]):
			warehouses = get_warehouses_with_descendants(rows)

		self.assertEqual(warehouses, {"All Stores", "Stores", "Shop Floor", "Elsewhere"})


class TestStockValueHooks(IntegrationTestCase):
	def apply(self, values):
		with patch(
			"frappe.get_hooks",
			return_value=["woocommerce_conduit.tasks.test_stock_update.add_backorders"],
		):
			return apply_stock_value_hooks(_dict(), make_server(), [], values)

	def test_a_hook_can_change_the_values(self):
		values = self.apply({"manage_stock": 1, "stock_quantity": 0})

		self.assertEqual(values, {"manage_stock": 1, "stock_quantity": 0, "backorders": "notify"})

	def test_a_hook_returning_none_keeps_the_values(self):
		values = self.apply({"manage_stock": 1, "stock_quantity": 5})

		self.assertEqual(values, {"manage_stock": 1, "stock_quantity": 5})


class TestStockPush(IntegrationTestCase):
	def push(self, item, server, hooks=(), sales_units=None, result=None, include_missing=False):
		"""
		Push one Item's stock, and return what it returned and the mock of push_to_products
		"""
		with (
			patch.object(stock_update, "get_sales_units", return_value=sales_units or {}),
			patch("frappe.get_doc", return_value=item),
			patch("frappe.get_all", return_value=BINS),
			patch("frappe.get_cached_doc", return_value=server),
			patch("frappe.get_hooks", return_value=list(hooks)),
			patch.object(stock_update, "get_warehouses_with_descendants", return_value={"Stores"}),
			patch.object(
				stock_update, "push_to_products", return_value=result or PushResult(written=1)
			) as push_to_products,
		):
			returned = update_stock_levels_on_woocommerce_site("MUG-1", include_missing=include_missing)
		return returned, push_to_products

	@staticmethod
	def pushed_values(push_to_products) -> dict:
		push_to_products.assert_called_once()
		return push_to_products.call_args.args[1]

	@staticmethod
	def make_item(**values):
		return _dict(
			{
				"name": "MUG-1",
				"is_stock_item": 1,
				"has_variants": 0,
				"disabled": 0,
				"woocommerce_servers": [
					_dict(woocommerce_server="one.example.com", woocommerce_id="12", enable_sync=1)
				],
				**values,
			}
		)

	def test_the_stock_is_pushed_to_the_linked_product_as_a_batch_is(self):
		returned, push_to_products = self.push(self.make_item(), make_server())

		self.assertTrue(returned)
		push_to_products.assert_called_once_with(
			"one.example.com",
			{"12": {"manage_stock": 1, "stock_quantity": 7}},
			"WooCommerce Error: Stock Sync",
		)

	def test_the_stock_goes_in_the_sales_uom_when_the_server_syncs_in_it(self):
		unit = _dict(uom="Box", stock_uom="Nos", factor=4)

		_returned, push_to_products = self.push(
			self.make_item(), make_server(sync_in_sales_uom=1), sales_units={"MUG-1": unit}
		)

		# 7.6 in the warehouse are 1.9 boxes
		self.assertEqual(
			self.pushed_values(push_to_products), {"12": {"manage_stock": 1, "stock_quantity": 1}}
		)

	def test_a_product_that_failed_is_said(self):
		# push_to_products logged why
		with self.assertRaisesRegex(frappe.ValidationError, "one.example.com~12"):
			self.push(self.make_item(), make_server(), result=PushResult(failed=["one.example.com~12"]))

	def test_a_product_the_shop_no_longer_has_fails_no_job_and_is_said_on_the_form(self):
		# Its link is marked (mark_missing_products), which the Number Card counts
		missing = PushResult(missing=["one.example.com~12"])
		returned, _push_to_products = self.push(self.make_item(), make_server(), result=missing)
		self.assertTrue(returned)

		with self.assertRaisesRegex(frappe.ValidationError, "no product one.example.com~12"):
			self.push(self.make_item(), make_server(), result=missing, include_missing=True)

	def test_a_template_is_skipped(self):
		returned, push_to_products = self.push(self.make_item(has_variants=1), make_server())

		self.assertFalse(returned)
		push_to_products.assert_not_called()

	def test_a_connection_left_out_of_the_sync_is_skipped(self):
		item = self.make_item(
			woocommerce_servers=[
				_dict(woocommerce_server="one.example.com", woocommerce_id="12", enable_sync=0)
			]
		)

		_returned, push_to_products = self.push(item, make_server())

		push_to_products.assert_not_called()

	def test_a_server_without_stock_sync_is_skipped(self):
		_returned, push_to_products = self.push(
			self.make_item(), make_server(enable_stock_level_synchronisation=0)
		)

		push_to_products.assert_not_called()

	def test_a_disabled_item_is_only_pushed_when_the_server_asks(self):
		_returned, push_to_products = self.push(self.make_item(disabled=1), make_server())
		push_to_products.assert_not_called()

		_returned, push_to_products = self.push(
			self.make_item(disabled=1), make_server(push_zero_stock_for_disabled_items=1)
		)
		self.assertEqual(
			self.pushed_values(push_to_products),
			{"12": {"manage_stock": 1, "stock_quantity": 0, "backorders": "no"}},
		)

	def test_the_values_adjusted_by_a_hook_are_pushed(self):
		hook = MagicMock(side_effect=lambda **kwargs: {**kwargs["stock_values"], "backorders": "notify"})
		with patch("frappe.get_attr", return_value=hook):
			_returned, push_to_products = self.push(
				self.make_item(), make_server(), hooks=["supplier_app.stock.adjust_woocommerce_stock"]
			)

		self.assertEqual(
			self.pushed_values(push_to_products),
			{"12": {"manage_stock": 1, "stock_quantity": 7, "backorders": "notify"}},
		)

	def test_a_disabled_item_takes_no_backorders_whatever_a_hook_says(self):
		hook = MagicMock(return_value={"manage_stock": 1, "stock_quantity": 5, "backorders": "yes"})
		with patch("frappe.get_attr", return_value=hook):
			_returned, push_to_products = self.push(
				self.make_item(disabled=1),
				make_server(push_zero_stock_for_disabled_items=1),
				hooks=["supplier_app.stock.adjust_woocommerce_stock"],
			)

		self.assertEqual(
			self.pushed_values(push_to_products),
			{"12": {"manage_stock": 1, "stock_quantity": 0, "backorders": "no"}},
		)
		hook.assert_not_called()


def sales_order(docstatus=1, status="To Deliver and Bill", lines=(("MUG-1", "Stores", 1),), before=None):
	"""
	A Sales Order as its on_change sees it, with the one it was before the change
	"""
	doc = _dict(
		doctype="Sales Order",
		docstatus=docstatus,
		status=status,
		items=[_dict(item_code=code, warehouse=warehouse, stock_qty=qty) for code, warehouse, qty in lines],
	)
	doc.get_doc_before_save = lambda: before
	return doc


def draft(before=None):
	return sales_order(docstatus=0, status="Draft", before=before)


class TestReservation(IntegrationTestCase):
	def test_what_a_submitted_sales_order_reserves(self):
		order = sales_order(lines=(("MUG-1", "Stores", 2), ("CUP-1", "Stores", 1)))
		self.assertEqual(
			get_reservation(order),
			("To Deliver and Bill", [("CUP-1", "Stores", 1.0), ("MUG-1", "Stores", 2.0)]),
		)
		# The order of the lines doesn't matter
		self.assertEqual(
			get_reservation(order),
			get_reservation(sales_order(lines=(("CUP-1", "Stores", 1), ("MUG-1", "Stores", 2)))),
		)

	def test_a_draft_a_cancelled_one_and_none_reserve_nothing(self):
		self.assertIsNone(get_reservation(draft()))
		self.assertIsNone(get_reservation(sales_order(docstatus=2, status="Cancelled")))
		self.assertIsNone(get_reservation(None))

	def test_a_change_of_status_quantity_or_warehouse_is_a_change(self):
		order = get_reservation(sales_order(lines=(("MUG-1", "Stores", 2),)))
		for changed in (
			sales_order(status="Closed", lines=(("MUG-1", "Stores", 2),)),
			sales_order(lines=(("MUG-1", "Stores", 3),)),
			sales_order(lines=(("MUG-1", "Shop Floor", 2),)),
			sales_order(lines=(("MUG-1", "Stores", 2), ("CUP-1", "Stores", 1))),
		):
			with self.subTest(changed=get_reservation(changed)):
				self.assertNotEqual(get_reservation(changed), order)


class TestStockHook(IntegrationTestCase):
	def tearDown(self):
		forget_pending_stock_updates()

	def run_hook(
		self, *docs, linked=("CUP-1", "MUG-1"), reserved_stock_counts=False, enabled=True, live=True
	):
		"""
		Run the hooks for the documents and then what runs after the commit, and return the push jobs
		"""
		with (
			patch.object(frappe, "in_test", False),
			integrations_switch(1 if live else 0),
			patch.object(stock_update, "stock_sync_is_enabled", return_value=enabled),
			patch.object(stock_update, "reserved_stock_is_subtracted", return_value=reserved_stock_counts),
			patch.object(frappe.db, "after_commit") as after_commit,
			patch.object(frappe.db, "after_rollback"),
			patch.object(
				stock_update,
				"get_linked_items",
				side_effect=lambda codes: sorted(set(codes or ()) & set(linked)),
			),
			patch.object(stock_update, "enqueue_unless_queued") as enqueue,
			patch("frappe.enqueue") as batch_enqueue,
		):
			for doc in docs:
				if doc.doctype == "Stock Ledger Entry":
					update_stock_levels_from_ledger(doc)
				else:
					update_stock_levels_for_woocommerce_item(doc)
			push_pending_stock_updates()
		self.after_commit, self.batch_enqueue = after_commit, batch_enqueue
		return enqueue

	@staticmethod
	def pushed(enqueue) -> list[str]:
		return [call.kwargs["item_code"] for call in enqueue.call_args_list]

	@staticmethod
	def ledger(item_code):
		return _dict(doctype="Stock Ledger Entry", item_code=item_code)

	def test_each_item_of_a_transaction_is_pushed_once_after_commit(self):
		# A transfer moves MUG-1 out of one warehouse and into another, then CUP-1 is delivered
		enqueue = self.run_hook(self.ledger("MUG-1"), self.ledger("MUG-1"), self.ledger("CUP-1"))

		self.assertEqual(self.pushed(enqueue), ["CUP-1", "MUG-1"])
		self.after_commit.add.assert_called_once_with(push_pending_stock_updates)
		self.assertEqual(enqueue.call_args.kwargs["job_id"], "woocommerce_stock_update::MUG-1")

	def test_a_transaction_of_many_items_pushes_them_a_hundred_a_job(self):
		# A Stock Reconciliation of 250 linked Items, and one that isn't linked
		item_codes = [f"ITEM-{i:03}" for i in range(250)]

		enqueue = self.run_hook(*(self.ledger(code) for code in [*item_codes, "BOLT-1"]), linked=item_codes)

		enqueue.assert_not_called()
		jobs = [call.kwargs for call in self.batch_enqueue.call_args_list]
		self.assertEqual([len(job["item_codes"]) for job in jobs], [100, 100, 50])
		self.assertEqual(sorted(code for job in jobs for code in job["item_codes"]), item_codes)
		# On the queue of the single pushes, not behind the order syncs of the long one
		self.assertEqual({job["queue"] for job in jobs}, {"default"})

	def test_a_transaction_of_a_few_items_pushes_each_in_a_job_of_its_own(self):
		item_codes = [f"ITEM-{i:03}" for i in range(stock_update.MAX_ITEMS_PUSHED_ALONE)]

		enqueue = self.run_hook(*(self.ledger(code) for code in item_codes), linked=item_codes)

		self.assertEqual(self.pushed(enqueue), item_codes)
		self.batch_enqueue.assert_not_called()

	def test_an_item_that_is_not_linked_to_woocommerce_is_not_pushed(self):
		self.run_hook(self.ledger("BOLT-1")).assert_not_called()

	def test_nothing_is_pushed_while_stock_sync_is_off(self):
		self.run_hook(self.ledger("MUG-1"), enabled=False).assert_not_called()

	def test_nothing_is_pushed_while_integrations_are_off(self):
		self.run_hook(self.ledger("MUG-1"), live=False).assert_not_called()
		self.run_hook(sales_order(before=draft()), reserved_stock_counts=True, live=False).assert_not_called()

	def test_a_sales_order_only_counts_where_reserved_stock_is_subtracted(self):
		doc = sales_order(before=draft())

		self.run_hook(doc).assert_not_called()
		self.assertEqual(self.pushed(self.run_hook(doc, reserved_stock_counts=True)), ["MUG-1"])

	def run_sales_order(self, doc) -> list[str]:
		return self.pushed(self.run_hook(doc, reserved_stock_counts=True))

	def test_a_sales_order_submitted_or_cancelled_pushes_its_items(self):
		self.assertEqual(self.run_sales_order(sales_order(before=draft())), ["MUG-1"])
		cancelled = sales_order(docstatus=2, status="Cancelled", before=sales_order())
		self.assertEqual(self.run_sales_order(cancelled), ["MUG-1"])

	def test_a_sales_order_closed_or_reopened_pushes_its_items(self):
		# ERPNext writes the status with db_set, which runs on_change, and moves the reserved quantity
		for before, after in (("To Deliver and Bill", "Closed"), ("Closed", "To Deliver and Bill")):
			with self.subTest(after):
				doc = sales_order(status=after, before=sales_order(status=before))
				self.assertEqual(self.run_sales_order(doc), ["MUG-1"])

	def test_a_sales_order_whose_lines_change_pushes_the_items_before_and_after(self):
		# Update Items replaced the mug with a cup, and changed nothing else
		doc = sales_order(lines=[("CUP-1", "Stores", 2)], before=sales_order())
		self.assertEqual(self.run_sales_order(doc), ["CUP-1", "MUG-1"])
		# More of the same, or from another warehouse
		for lines in ([("MUG-1", "Stores", 3)], [("MUG-1", "Shop Floor", 1)]):
			with self.subTest(lines):
				self.assertEqual(
					self.run_sales_order(sales_order(lines=lines, before=sales_order())), ["MUG-1"]
				)

	def test_a_sales_order_change_that_reserves_nothing_new_pushes_nothing(self):
		# Paid, say, or its sync fields written: the status and lines are as they were
		self.run_hook(sales_order(before=sales_order()), reserved_stock_counts=True).assert_not_called()
		# A draft reserves nothing
		self.run_hook(draft(before=draft()), reserved_stock_counts=True).assert_not_called()
		self.run_hook(draft(), reserved_stock_counts=True).assert_not_called()

	def test_each_item_of_a_sales_order_is_pushed_once_with_its_movements(self):
		# A delivery moves the stock and the Sales Order's status in one transaction
		doc = sales_order(status="To Bill", before=sales_order())
		self.assertEqual(
			self.pushed(self.run_hook(doc, self.ledger("MUG-1"), reserved_stock_counts=True)), ["MUG-1"]
		)

	def test_other_apps_can_request_a_push_after_commit(self):
		with (
			patch.object(frappe.db, "after_commit") as after_commit,
			patch.object(frappe.db, "after_rollback"),
		):
			enqueue_stock_update("MUG-1")

		after_commit.add.assert_called_once_with(push_pending_stock_updates)
		self.assertEqual(frappe.flags[PENDING_ITEMS_FLAG], {"MUG-1"})

	def test_a_rollback_drops_the_items(self):
		with (
			patch.object(frappe.db, "after_commit"),
			patch.object(frappe.db, "after_rollback") as after_rollback,
		):
			enqueue_stock_update("MUG-1")
		after_rollback.add.assert_called_once_with(forget_pending_stock_updates)
		forget_pending_stock_updates()

		self.assertNotIn(PENDING_ITEMS_FLAG, frappe.flags)


class TestDailyStockPush(IntegrationTestCase):
	def test_the_items_are_pushed_a_hundred_a_job(self):
		item_codes = [f"ITEM-{i:03}" for i in range(250)]
		with (
			patch.object(stock_update, "stock_sync_is_enabled", return_value=True),
			patch("frappe.get_all", return_value=item_codes),
			patch("frappe.enqueue") as enqueue,
		):
			update_stock_levels_for_all_enabled_items_in_background()

		self.assertEqual([len(call.kwargs["item_codes"]) for call in enqueue.call_args_list], [100, 100, 50])

	def push(self, items: dict, servers: dict):
		"""
		Run a job of the daily push for these Items, and return the calls of push_to_products
		"""

		def get_doc(doctype, name):
			if name not in items:
				raise frappe.DoesNotExistError
			return items[name]

		with (
			patch.object(stock_update, "get_sales_units", return_value={}),
			patch("frappe.get_doc", side_effect=get_doc),
			patch("frappe.get_all", return_value=BINS),
			patch("frappe.get_cached_doc", side_effect=lambda doctype, name: servers[name]),
			patch("frappe.get_hooks", return_value=[]),
			patch.object(stock_update, "get_warehouses_with_descendants", return_value={"Stores"}),
			patch.object(
				stock_update, "push_to_products", return_value=PushResult(written=1)
			) as push_to_products,
			patch.object(frappe, "log_error") as log_error,
		):
			update_stock_levels_of_items([*items, "GONE-1"])
		self.log_error = log_error
		return push_to_products.call_args_list

	def test_a_job_pushes_the_stock_of_its_items_to_each_server_in_batches(self):
		mug = TestStockPush.make_item()
		cup = TestStockPush.make_item(
			name="CUP-1",
			woocommerce_servers=[
				_dict(woocommerce_server="one.example.com", woocommerce_id="13", enable_sync=1),
				_dict(woocommerce_server="two.example.com", woocommerce_id="7", enable_sync=1),
			],
		)
		servers = {"one.example.com": make_server(), "two.example.com": make_server(name="two.example.com")}

		calls = self.push({"MUG-1": mug, "CUP-1": cup}, servers)

		values = {"manage_stock": 1, "stock_quantity": 7}
		self.assertEqual(
			[call.args for call in calls],
			[
				("one.example.com", {"12": values, "13": values}, "WooCommerce Error: Stock Sync"),
				("two.example.com", {"7": values}, "WooCommerce Error: Stock Sync"),
			],
		)
		# The Item that was deleted since the job was made
		self.log_error.assert_called_once()
		self.assertIn("GONE-1", self.log_error.call_args.args[1])

	def test_a_server_without_stock_sync_is_not_pushed_to(self):
		servers = {"one.example.com": make_server(enable_stock_level_synchronisation=0)}

		self.assertEqual(self.push({"MUG-1": TestStockPush.make_item()}, servers), [])
