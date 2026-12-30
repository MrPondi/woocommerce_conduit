# Copyright (c) 2026, Karol Parzonka and Contributors
# See license.txt

import json
from datetime import date
from unittest.mock import MagicMock, patch
from urllib.parse import quote

import frappe
from frappe import _dict
from frappe.tests import IntegrationTestCase

from woocommerce_conduit import hooks
from woocommerce_conduit.tasks import product_push, sync, sync_item_prices
from woocommerce_conduit.tasks.product_push import PushResult
from woocommerce_conduit.tasks.sync_item_prices import (
	SynchroniseItemPrice,
	notify_items_without_price,
	pick_sale,
	run_item_price_sync,
	run_item_price_sync_in_background,
	send_items_without_price_notification,
	sync_item_price_to_woocommerce,
	update_item_price_for_woocommerce_item_from_hook,
)
from woocommerce_conduit.tests import integrations_switch
from woocommerce_conduit.woocommerce.doctype.woocommerce_product.woocommerce_product import (
	WooCommerceProduct,
)


def make_product(**values) -> WooCommerceProduct:
	with patch.object(WooCommerceProduct, "_init_api", return_value=[]):
		return frappe.get_doc(
			{"doctype": "WooCommerce Product", "name": "one.example.com~12", "type": "simple", **values}
		)  # type: ignore


class TestItemPriceHook(IntegrationTestCase):
	def run_hook(self, doc, enabled=True):
		with (
			patch.object(frappe, "in_test", False),
			integrations_switch(1),
			patch.object(sync_item_prices, "price_sync_is_enabled", return_value=enabled),
			patch.object(sync_item_prices, "enqueue_after_commit_unless_queued") as enqueue,
		):
			update_item_price_for_woocommerce_item_from_hook(doc)
		return enqueue

	@staticmethod
	def make_item_price(**flags):
		doc = frappe.new_doc("Item Price")
		doc.item_code = "MUG-1"
		doc.flags.update(flags)
		return doc

	def test_only_the_item_code_is_enqueued_after_commit(self):
		enqueue = self.run_hook(self.make_item_price())

		enqueue.assert_called_once()
		self.assertEqual(
			enqueue.call_args.kwargs, {"job_id": "woocommerce_price_sync::MUG-1", "item_code": "MUG-1"}
		)

	def test_a_price_pulled_from_woocommerce_is_not_pushed_back(self):
		self.run_hook(self.make_item_price(created_by_sync=True)).assert_not_called()

	def test_nothing_is_pushed_while_price_sync_is_off(self):
		self.run_hook(self.make_item_price(), enabled=False).assert_not_called()


class TestPricePush(IntegrationTestCase):
	def push(self, price_list_rate, product, sale=None, **server):
		server = _dict(
			{
				"name": "one.example.com",
				"price_list": "Standard Selling",
				"enable_sales_price_list_sync": 0,
				"sales_price_list": None,
				**server,
			}
		)
		sync = SynchroniseItemPrice(servers=[server])
		sync.wc_server = server
		sync.item_price_list = [
			_dict(woocommerce_server="one.example.com", woocommerce_id="12", price_list_rate=price_list_rate)
		]
		sync.sale_price_map = {"12": sale} if sale else {}

		with (
			patch.object(product_push, "load_products", return_value={"12": product}),
			patch.object(
				product_push,
				"send_updates",
				side_effect=lambda server, endpoint, updates, title: PushResult(written=len(updates)),
			) as send_updates,
		):
			sync.sync_items_with_woocommerce_products()
		return [update for call in send_updates.call_args_list for update in call.args[2]]

	def test_a_changed_price_is_written(self):
		updates = self.push(15.0, make_product(regular_price="12.00"))

		self.assertEqual(updates, [{"id": 12, "regular_price": "15.0"}])

	def test_an_unchanged_price_is_not_written(self):
		updates = self.push(12.0, make_product(regular_price="12.00"))

		self.assertEqual(updates, [])

	def test_only_the_changed_part_of_a_sale_is_written(self):
		product = make_product(
			regular_price="12.00", sale_price="9.00", date_on_sale_from=None, date_on_sale_to=None
		)
		sale = _dict(price_list_rate=9.0, valid_from=None, valid_upto="2026-11-30")

		updates = self.push(12.0, product, sale=sale, enable_sales_price_list_sync=1, sales_price_list="Sale")

		# The sale runs through its Valid Upto day, as WooCommerce ends it at the moment sent
		self.assertEqual(updates, [{"id": 12, "date_on_sale_to": "2026-11-30T23:59:59"}])

	def test_a_sale_ending_as_wp_admin_saved_it_is_not_written(self):
		product = make_product(
			regular_price="12.00",
			sale_price="9.00",
			date_on_sale_from="2026-11-02T00:00:00",
			date_on_sale_to="2026-11-30T23:59:59",
		)
		sale = _dict(price_list_rate=9.0, valid_from="2026-11-02", valid_upto="2026-11-30")

		updates = self.push(12.0, product, sale=sale, enable_sales_price_list_sync=1, sales_price_list="Sale")

		self.assertEqual(updates, [])

	def test_a_withdrawn_sale_is_cleared(self):
		product = make_product(regular_price="12.00", sale_price="9.00")

		updates = self.push(12.0, product, enable_sales_price_list_sync=1, sales_price_list="Sale")

		self.assertEqual(updates, [{"id": 12, "sale_price": ""}])

	def test_the_dates_of_a_withdrawn_sale_are_cleared_with_an_empty_string(self):
		# WooCommerce ignores a null date, and would keep the sale's end in the past
		product = make_product(
			regular_price="12.00",
			sale_price="9.00",
			date_on_sale_from="2026-11-02T00:00:00",
			date_on_sale_to="2026-11-30T23:59:59",
		)

		updates = self.push(12.0, product, enable_sales_price_list_sync=1, sales_price_list="Sale")

		self.assertEqual(
			updates, [{"id": 12, "sale_price": "", "date_on_sale_from": "", "date_on_sale_to": ""}]
		)

	def test_a_sale_without_dates_clears_those_of_the_sale_before(self):
		product = make_product(
			regular_price="12.00",
			sale_price="9.00",
			date_on_sale_from="2026-11-02T00:00:00",
			date_on_sale_to="2026-11-30T23:59:59",
		)
		sale = _dict(price_list_rate=8.0, valid_from=None, valid_upto=None)

		updates = self.push(12.0, product, sale=sale, enable_sales_price_list_sync=1, sales_price_list="Sale")

		self.assertEqual(
			updates, [{"id": 12, "sale_price": "8.0", "date_on_sale_from": "", "date_on_sale_to": ""}]
		)
		# Once the shop has none, nothing is written again
		product.update({"sale_price": "8.00", "date_on_sale_from": None, "date_on_sale_to": None})
		self.assertEqual(
			self.push(12.0, product, sale=sale, enable_sales_price_list_sync=1, sales_price_list="Sale"), []
		)


class TestPriceChoice(IntegrationTestCase):
	def test_the_regular_price_is_the_one_erpnext_would_charge(self):
		server = _dict(
			name="one.example.com", enabled=1, enable_price_list_sync=1, price_list="Standard Selling"
		)
		sync = SynchroniseItemPrice(servers=[server])
		sync.wc_server = server
		connections = [
			_dict(item_code="MUG-1", woocommerce_server="one.example.com", woocommerce_id="12"),
			_dict(item_code="CUP-1", woocommerce_server="one.example.com", woocommerce_id="13"),
		]
		with (
			patch.object(sync, "get_connections", return_value=connections),
			patch.object(sync_item_prices, "today", return_value="2026-11-01"),
			patch.object(
				sync_item_prices,
				"get_item_prices_for_stock_uom",
				return_value={"MUG-1": _dict(price_list_rate=15.0)},
			) as get_item_prices,
		):
			sync.get_erpnext_item_prices()

		pctx, item_codes = get_item_prices.call_args.args
		self.assertEqual(pctx, {"price_list": "Standard Selling", "transaction_date": "2026-11-01"})
		self.assertEqual(item_codes, ["MUG-1", "CUP-1"])
		# CUP-1 has no price in the list, so its product is left alone
		self.assertEqual(
			sync.item_price_list,
			[
				_dict(
					item_code="MUG-1",
					woocommerce_server="one.example.com",
					woocommerce_id="12",
					price_list_rate=15.0,
				)
			],
		)

	def test_an_item_that_sells_in_its_sales_uom_is_priced_in_it(self):
		server = _dict(
			name="one.example.com",
			enabled=1,
			enable_price_list_sync=1,
			price_list="Standard Selling",
			sync_in_sales_uom=1,
		)
		sync = SynchroniseItemPrice(servers=[server])
		sync.wc_server = server
		connections = [
			_dict(item_code="MUG-1", woocommerce_server="one.example.com", woocommerce_id="12"),
			_dict(item_code="CUP-1", woocommerce_server="one.example.com", woocommerce_id="13"),
		]
		unit = _dict(uom="Box", stock_uom="Nos", factor=12)
		with (
			patch.object(sync, "get_connections", return_value=connections),
			patch.object(sync_item_prices, "today", return_value="2026-11-01"),
			patch.object(sync_item_prices, "get_sales_units", return_value={"MUG-1": unit}),
			patch.object(
				sync_item_prices,
				"get_item_prices_for_stock_uom",
				return_value={"CUP-1": _dict(price_list_rate=3.0)},
			) as get_item_prices,
			patch.object(sync_item_prices, "get_price_list_rate_for", return_value=120.0) as get_rate,
		):
			sync.get_erpnext_item_prices()

		self.assertEqual(get_item_prices.call_args.args[1], ["CUP-1"])
		ctx, item_code = get_rate.call_args.args
		self.assertEqual(item_code, "MUG-1")
		self.assertEqual((ctx["uom"], ctx["conversion_factor"], ctx["qty"]), ("Box", 12, 1))
		self.assertEqual(
			{row.item_code: row.price_list_rate for row in sync.item_price_list},
			{"MUG-1": 120.0, "CUP-1": 3.0},
		)

	def test_the_items_without_a_price_are_noted_but_templates(self):
		server = _dict(
			name="one.example.com", enabled=1, enable_price_list_sync=1, price_list="Standard Selling"
		)
		sync = SynchroniseItemPrice(servers=[server])
		sync.wc_server = server
		connections = [
			_dict(item_code="MUG-1", woocommerce_id="12", has_variants=0),
			_dict(item_code="CUP-1", woocommerce_id="13", has_variants=0),
			# Linked to two products, named once
			_dict(item_code="CUP-1", woocommerce_id="14", has_variants=0),
			# A variable product takes its prices from its variations
			_dict(item_code="SHIRT", woocommerce_id="15", has_variants=1),
		]
		with (
			patch.object(sync, "get_connections", return_value=connections),
			patch.object(
				sync_item_prices,
				"get_item_prices_for_stock_uom",
				return_value={"MUG-1": _dict(price_list_rate=15.0)},
			),
		):
			sync.get_erpnext_item_prices()

		self.assertEqual(sync.items_without_price, ["CUP-1"])

	def test_a_price_of_zero_or_less_is_no_price(self):
		# WooCommerce would take the product off sale, so it is left out and named, as an Item without one
		server = _dict(
			name="one.example.com",
			enabled=1,
			enable_price_list_sync=1,
			price_list="Standard Selling",
			sync_in_sales_uom=1,
		)
		sync = SynchroniseItemPrice(servers=[server])
		sync.wc_server = server
		connections = [
			_dict(item_code=item_code, woocommerce_id=str(i), has_variants=0)
			for i, item_code in enumerate(["MUG-1", "CUP-1", "BOWL-1", "BOX-1"], start=12)
		]
		with (
			patch.object(sync, "get_connections", return_value=connections),
			patch.object(
				sync_item_prices,
				"get_sales_units",
				return_value={"BOX-1": _dict(uom="Box", stock_uom="Nos", factor=12)},
			),
			patch.object(
				sync_item_prices,
				"get_item_prices_for_stock_uom",
				return_value={
					"MUG-1": _dict(price_list_rate=15.0),
					"CUP-1": _dict(price_list_rate=0.0),
					"BOWL-1": _dict(price_list_rate=-1.0),
				},
			),
			patch.object(sync_item_prices, "get_price_list_rate_for", return_value=0.0),
		):
			sync.get_erpnext_item_prices()

		self.assertEqual([row.item_code for row in sync.item_price_list], ["MUG-1"])
		self.assertEqual(sync.items_without_price, ["BOWL-1", "BOX-1", "CUP-1"])

	def test_a_sale_of_the_stock_uom_goes_times_the_sales_uom(self):
		sync = SynchroniseItemPrice(servers=[_dict(name="one.example.com")])
		sync.sales_units = {"MUG-1": _dict(uom="Box", stock_uom="Nos", factor=12)}

		sync.wc_server = _dict(sales_price_list="Sale")
		with patch.object(frappe, "get_cached_value", return_value=1):
			# A list whose prices don't depend on the unit
			self.assertEqual(sync.get_sale_rate("MUG-1", _dict(price_list_rate=2.0, uom="")), 2.0)
		self.assertEqual(sync.get_sale_rate("MUG-1", _dict(price_list_rate=2.0, uom="")), 24.0)
		self.assertEqual(sync.get_sale_rate("MUG-1", _dict(price_list_rate=20.0, uom="Box")), 20.0)
		self.assertEqual(sync.get_sale_rate("CUP-1", _dict(price_list_rate=2.0, uom="")), 2.0)

	def test_the_running_sale_that_started_last_is_shown(self):
		rows = [
			_dict(name="old", valid_from=date(2026, 10, 1)),
			_dict(name="current", valid_from=date(2026, 10, 20)),
			_dict(name="next", valid_from=date(2026, 12, 1)),
		]
		self.assertEqual(pick_sale(rows, date(2026, 11, 1)).name, "current")

	def test_without_a_running_sale_the_next_one_is_scheduled(self):
		rows = [
			_dict(name="later", valid_from=date(2027, 1, 1)),
			_dict(name="next", valid_from=date(2026, 12, 1)),
		]
		self.assertEqual(pick_sale(rows, date(2026, 11, 1)).name, "next")

	def test_a_sale_without_a_start_is_running(self):
		self.assertEqual(pick_sale([_dict(name="always", valid_from=None)], date(2026, 11, 1)).name, "always")


class TestTemplatePrices(IntegrationTestCase):
	"""
	A variant without a price of its own is charged its template's by ERPNext, so the shop gets that
	"""

	SERVER = _dict(
		name="one.example.com",
		enabled=1,
		enable_price_list_sync=1,
		price_list="Standard Selling",
		enable_sales_price_list_sync=1,
		sales_price_list="_Test WC Sale",
		sync_prices_for_disabled_items=0,
	)

	def setUp(self):
		frappe.db.savepoint("template_prices")
		self.addCleanup(frappe.db.rollback, save_point="template_prices")
		if not frappe.db.exists("Price List", "_Test WC Sale"):
			frappe.get_doc(
				{"doctype": "Price List", "price_list_name": "_Test WC Sale", "selling": 1, "currency": "PLN"}
			).insert()
		self.make_item("_Test WC Shirt", has_variants=1, woocommerce_id="20")
		self.make_item("_Test WC Shirt-S", variant_of="_Test WC Shirt", woocommerce_id="21")
		self.make_item("_Test WC Shirt-M", variant_of="_Test WC Shirt", woocommerce_id="22")
		self.make_item("_Test WC Shirt-XL", variant_of="_Test WC Shirt", woocommerce_id="23", disabled=1)

	@staticmethod
	def make_item(item_code, woocommerce_id=None, **values):
		item = frappe.get_doc(
			{
				"doctype": "Item",
				"name": item_code,
				"item_code": item_code,
				"item_name": item_code,
				"stock_uom": "Nos",
				"item_group": "All Item Groups",
				**values,
			}
		)
		item.db_insert()
		if woocommerce_id:
			frappe.get_doc(
				{
					"doctype": "Item WooCommerce Server",
					"parent": item_code,
					"parenttype": "Item",
					"parentfield": "woocommerce_servers",
					"woocommerce_server": "one.example.com",
					"woocommerce_id": woocommerce_id,
					"enable_sync": 1,
				}
			).db_insert()

	@staticmethod
	def make_price(item_code, rate, price_list="Standard Selling", **values):
		frappe.get_doc(
			{
				"doctype": "Item Price",
				"item_code": item_code,
				"price_list": price_list,
				"price_list_rate": rate,
				"selling": 1,
				**values,
			}
		).db_insert()

	def get_prices(self, item_codes=None) -> SynchroniseItemPrice:
		sync = SynchroniseItemPrice(servers=[self.SERVER], item_codes=item_codes)
		sync.wc_server = self.SERVER
		sync.get_erpnext_item_prices()
		sync.get_erpnext_sale_prices()
		return sync

	def test_a_variant_without_a_price_takes_its_templates(self):
		self.make_price("_Test WC Shirt", 100.0)
		self.make_price("_Test WC Shirt-M", 120.0)

		sync = self.get_prices()

		self.assertEqual(
			{row.woocommerce_id: row.price_list_rate for row in sync.item_price_list},
			{"20": 100.0, "21": 100.0, "22": 120.0},
		)
		self.assertEqual(sync.items_without_price, [])

	def test_a_variant_without_a_sale_takes_its_templates(self):
		self.make_price("_Test WC Shirt", 100.0)
		self.make_price("_Test WC Shirt", 80.0, price_list="_Test WC Sale", valid_upto="2099-12-31")
		self.make_price("_Test WC Shirt-M", 90.0, price_list="_Test WC Sale")

		sync = self.get_prices()

		self.assertEqual(
			{woocommerce_id: sale.price_list_rate for woocommerce_id, sale in sync.sale_price_map.items()},
			{"20": 80.0, "21": 80.0, "22": 90.0},
		)
		# Only the Items asked for
		self.assertEqual(list(self.get_prices(["_Test WC Shirt-S"]).sale_price_map), ["21"])

	def test_a_family_without_prices_is_named_but_its_template(self):
		sync = self.get_prices()

		self.assertEqual(sync.item_price_list, [])
		self.assertEqual(sync.items_without_price, ["_Test WC Shirt-M", "_Test WC Shirt-S"])

	def test_an_order_counts_a_variant_priced_on_its_template_as_priced(self):
		# So the order sync doesn't pin the shop's price on the variant (add_missing_prices)
		from woocommerce_conduit.tasks.sync_items import has_item_price

		self.make_price("_Test WC Shirt", 100.0)

		self.assertFalse(has_item_price("_Test WC Shirt-S", "Standard Selling"))
		self.assertTrue(has_item_price("_Test WC Shirt-S", "Standard Selling", or_template=True))
		self.assertFalse(has_item_price("_Test WC Shirt-S", "_Test WC Sale", or_template=True))

	def test_a_templates_price_is_pushed_to_its_variants(self):
		with (
			patch.object(sync_item_prices, "skip_while_off", return_value=False),
			patch.object(SynchroniseItemPrice, "run", autospec=True) as run,
		):
			run_item_price_sync(item_code="_Test WC Shirt")

		self.assertEqual(
			sorted(run.call_args.args[0].item_codes),
			["_Test WC Shirt", "_Test WC Shirt-M", "_Test WC Shirt-S", "_Test WC Shirt-XL"],
		)

	def test_a_price_in_another_unit_goes_times_the_factor_unless_the_list_says_not(self):
		unit = _dict(uom="Box", stock_uom="Nos", factor=12)
		for not_dependant in (0, 1):
			with (
				self.subTest(price_not_uom_dependent=not_dependant),
				patch.object(frappe, "get_cached_value", return_value=not_dependant),
				patch.object(sync_item_prices, "get_sales_units", return_value={"_Test WC Shirt-S": unit}),
				patch.object(
					sync_item_prices, "get_price_list_rate_for", side_effect=[None, 5.0]
				) as get_rate,
			):
				sync = SynchroniseItemPrice(servers=[self.SERVER], item_codes=["_Test WC Shirt-S"])
				sync.wc_server = _dict(self.SERVER, sync_in_sales_uom=1)
				sync.get_erpnext_item_prices()

			# ERPNext's flag, under its own name, and the template's price when the variant has none
			self.assertEqual(
				[
					(call.args[0]["price_list_uom_dependant"], call.args[1])
					for call in get_rate.call_args_list
				],
				[(not_dependant, "_Test WC Shirt-S"), (not_dependant, "_Test WC Shirt")],
			)
			self.assertEqual([row.price_list_rate for row in sync.item_price_list], [5.0])


class TestDailyPricePush(IntegrationTestCase):
	def test_the_items_are_pushed_a_hundred_a_job(self):
		item_codes = [f"ITEM-{i:03}" for i in range(150)]
		with (
			patch.object(sync_item_prices, "price_sync_is_enabled", return_value=True),
			patch.object(sync_item_prices, "get_price_sync_servers", return_value=[]),
			patch("frappe.get_all", return_value=item_codes),
			patch("frappe.enqueue") as enqueue,
		):
			run_item_price_sync_in_background()

		self.assertEqual([len(call.kwargs["item_codes"]) for call in enqueue.call_args_list], [100, 50])

	def test_the_items_without_a_price_are_told_of_once_per_shop_before_the_jobs(self):
		servers = [_dict(name="one.example.com"), _dict(name="two.example.com")]
		with (
			patch.object(sync_item_prices, "price_sync_is_enabled", return_value=True),
			patch.object(sync_item_prices, "get_price_sync_servers", return_value=servers),
			patch.object(
				sync_item_prices,
				"notify_items_without_price",
				side_effect=[ValueError("broken"), None],
			) as notify,
			patch("frappe.get_all", return_value=["MUG-1"]),
			patch("frappe.enqueue") as enqueue,
			patch("frappe.log_error") as log_error,
		):
			run_item_price_sync_in_background()

		# A shop whose notice fails is logged, and neither the other shop nor the push is held up
		self.assertEqual([call.args for call in notify.call_args_list], [(servers[0],), (servers[1],)])
		log_error.assert_called_once()
		enqueue.assert_called_once()

	def test_one_item_and_a_job_are_pushed_alike(self):
		with patch.object(sync_item_prices, "SynchroniseItemPrice") as sync_class:
			run_item_price_sync(item_codes=["MUG-1", "CUP-1"])
			run_item_price_sync(item_code="MUG-1")

		self.assertEqual(
			[call.kwargs for call in sync_class.call_args_list],
			[
				{"item_codes": ["MUG-1", "CUP-1"], "include_missing": False},
				{"item_codes": ["MUG-1"], "include_missing": False},
			],
		)

	def test_a_product_the_item_form_could_not_push_to_is_said(self):
		failed = PushResult(failed=["one.example.com~12"])
		with (
			patch.object(sync_item_prices, "price_sync_is_enabled", return_value=True),
			patch("frappe.has_permission", return_value=True),
			patch.object(sync_item_prices, "run_item_price_sync", return_value=failed),
			self.assertRaisesRegex(frappe.ValidationError, "one.example.com~12"),
		):
			sync_item_price_to_woocommerce("MUG-1")

	def test_the_item_form_pushes_to_a_product_the_shop_had_no_more_and_says_it_still_has_none(self):
		missing = PushResult(missing=["one.example.com~12"])
		with (
			patch.object(sync_item_prices, "price_sync_is_enabled", return_value=True),
			patch("frappe.has_permission", return_value=True),
			patch.object(sync_item_prices, "run_item_price_sync", return_value=missing) as run,
			self.assertRaisesRegex(frappe.ValidationError, "no product one.example.com~12"),
		):
			sync_item_price_to_woocommerce("MUG-1")
		self.assertEqual(run.call_args.kwargs, {"item_code": "MUG-1", "include_missing": True})

	def push_from_the_form(self, variants: int):
		with (
			patch.object(sync_item_prices, "price_sync_is_enabled", return_value=True),
			patch("frappe.has_permission", return_value=True),
			patch.object(frappe.db, "count", return_value=variants),
			patch.object(sync_item_prices, "enqueue_unless_queued") as enqueue,
			patch.object(sync_item_prices, "run_item_price_sync", return_value=PushResult(written=1)) as run,
		):
			result = sync_item_price_to_woocommerce("MOWER")
		return result, enqueue, run

	def test_a_template_with_few_variants_is_pushed_in_the_request(self):
		result, enqueue, run = self.push_from_the_form(sync_item_prices.MAX_VARIANTS_PUSHED_IN_REQUEST)

		self.assertIsNone(result)
		enqueue.assert_not_called()
		run.assert_called_once_with(item_code="MOWER", include_missing=True)

	def test_a_template_with_many_variants_is_pushed_in_a_job_the_form_is_told_of(self):
		variants = sync_item_prices.MAX_VARIANTS_PUSHED_IN_REQUEST + 1
		result, enqueue, run = self.push_from_the_form(variants)

		self.assertEqual(result, {"queued": True, "variants": variants})
		run.assert_not_called()
		# The hook's job id, so a job of the hook still waiting takes it along
		enqueue.assert_called_once_with(
			"woocommerce_conduit.tasks.sync_item_prices.run_item_price_sync",
			"woocommerce_price_sync::MOWER",
			item_code="MOWER",
			include_missing=True,
		)

	def push(self, written: int):
		server = _dict(
			name="one.example.com",
			price_list="Standard Selling",
			enable_sales_price_list_sync=0,
		)
		sync = SynchroniseItemPrice(servers=[server])
		sync.wc_server = server
		sync.item_price_list = [
			_dict(woocommerce_server="one.example.com", woocommerce_id="12", price_list_rate=15.0),
			_dict(woocommerce_server="one.example.com", woocommerce_id="13", price_list_rate=20.0),
		]
		with (
			patch.object(
				sync_item_prices, "push_to_products", return_value=PushResult(written=written)
			) as push_to_products,
		):
			sync.sync_items_with_woocommerce_products()
		return push_to_products

	def test_the_prices_of_a_job_are_pushed_in_batches(self):
		push_to_products = self.push(written=2)

		push_to_products.assert_called_once_with(
			"one.example.com",
			{"12": {"regular_price": 15.0}, "13": {"regular_price": 20.0}},
			"WooCommerce Error: Price List Sync",
		)


class TestItemsWithoutPrice(IntegrationTestCase):
	server = _dict(name="one.example.com", enabled=1, enable_price_list_sync=1, price_list="Standard Selling")

	def notify(self, items_without_price: list[str]):
		def get_erpnext_item_prices(sync):
			sync.items_without_price = items_without_price

		with (
			patch.object(SynchroniseItemPrice, "get_erpnext_item_prices", get_erpnext_item_prices),
			patch.object(sync_item_prices, "send_items_without_price_notification") as send,
		):
			notify_items_without_price(self.server)
		return send

	def test_the_items_left_out_of_the_push_are_told_of(self):
		send = self.notify(["CUP-1"])

		send.assert_called_once_with(self.server, ["CUP-1"])

	def test_nothing_is_said_when_every_item_has_a_price(self):
		self.notify([]).assert_not_called()

	def send(self, item_codes: list[str]) -> dict:
		with (
			patch.object(sync, "get_notified_users", return_value=["admin@example.com"]),
			patch.object(sync, "enqueue_create_notification") as enqueue,
		):
			send_items_without_price_notification(self.server, item_codes)

		users, notification = enqueue.call_args.args
		self.assertEqual(users, ["admin@example.com"])
		return notification

	def test_the_notification_leads_to_the_items_and_sends_no_email(self):
		notification = self.send([f"ITEM-{i}" for i in range(1, 23)])

		self.assertEqual(notification["type"], "Alert")
		self.assertEqual(
			(notification["document_type"], notification["document_name"]),
			("WooCommerce Server", "one.example.com"),
		)
		self.assertIn("Standard Selling", notification["subject"])
		# The first 20 are named, the rest counted
		self.assertIn("ITEM-1, ITEM-2", notification["subject"])
		self.assertIn("ITEM-20 and 2 more", notification["subject"])
		self.assertEqual(
			notification["link"],
			"/app/item?name="
			+ quote(json.dumps(["in", [f"ITEM-{i}" for i in range(1, 23)]], separators=(",", ":"))),
		)

	def test_beyond_a_hundred_items_the_link_lists_the_shops_items(self):
		notification = self.send([f"ITEM-{i}" for i in range(101)])

		self.assertEqual(notification["link"], "/app/item?woocommerce_server=one.example.com")


class TestSchedule(IntegrationTestCase):
	def test_products_are_not_pulled_on_a_schedule(self):
		scheduled = [job for jobs in hooks.scheduler_events.values() for job in jobs]

		# Products come in with the orders that need them, or from the server's Import Products
		self.assertFalse([job for job in scheduled if "sync_items" in job])
		self.assertIn(
			"woocommerce_conduit.tasks.stock_update.update_stock_levels_for_all_enabled_items_in_background",
			hooks.scheduler_events["daily_long"],
		)
