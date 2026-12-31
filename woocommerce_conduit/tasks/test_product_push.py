# Copyright (c) 2026, Karol Parzonka and Contributors
# See license.txt

import re
from unittest.mock import MagicMock, patch

import frappe
from frappe.tests import IntegrationTestCase

from woocommerce_conduit.tasks import product_push
from woocommerce_conduit.tasks.product_push import push_to_products
from woocommerce_conduit.woocommerce.doctype.woocommerce_product.woocommerce_product import (
	WooCommerceProduct,
)

SERVER = "one.example.com"
ERROR_TITLE = "WooCommerce Error: Stock Sync"


def product(product_id: int, product_type="simple", parent_id=0, **values) -> dict:
	return {
		"id": product_id,
		"name": f"Product {product_id}",
		"type": product_type,
		"parent_id": parent_id,
		"date_created": "2026-10-01T10:00:00",
		"date_modified": "2026-10-02T10:00:00",
		"date_modified_gmt": "2026-10-02T09:00:00",
		"regular_price": "10.00",
		"manage_stock": True,
		"stock_quantity": 5,
		**values,
	}


def stock(quantity: int) -> dict:
	return {"manage_stock": 1, "stock_quantity": quantity}


class Shop:
	"""
	A shop with these products and the variations of each parent, which honours `include` and answers a
	batch per update as WooCommerce does, refusing the ids in `refused`. An endpoint in `failing` answers
	500. `requests` holds each request as (method, endpoint, its params or body).
	"""

	def __init__(self, products=(), variations=None, refused=(), failing=()):
		self.woocommerce_server = SERVER
		self.woocommerce_server_url = f"https://{SERVER}"
		self.products = {record["id"]: record for record in products}
		self.variations = {
			parent_id: {record["id"]: record for record in records}
			for parent_id, records in (variations or {}).items()
		}
		self.refused = set(refused)
		self.failing = set(failing)
		self.requests = []

	def records(self, endpoint: str) -> dict:
		if match := re.fullmatch(r"products/(\d+)/variations", endpoint):
			return self.variations.get(int(match[1]), {})
		return self.products

	def get(self, endpoint, params=None, **kwargs):
		params = dict(params or {})
		self.requests.append(("GET", endpoint, params))
		if endpoint in self.failing:
			return MagicMock(status_code=500, text="boom")
		records = self.records(endpoint)
		page = [dict(records[int(i)]) for i in params["include"].split(",") if int(i) in records]
		return MagicMock(status_code=200, headers={"x-wp-total": str(len(page))}, json=lambda: page)

	def post(self, endpoint, data, **kwargs):
		self.requests.append(("POST", endpoint, data))
		if endpoint in self.failing:
			return MagicMock(status_code=500, text="boom", request=MagicMock(url=endpoint, body=None))
		records = self.records(endpoint.removesuffix("/batch"))
		answers = []
		for update in data["update"]:
			if update["id"] in self.refused or update["id"] not in records:
				answers.append({"id": update["id"], "error": {"code": "woocommerce_rest_invalid_id"}})
			else:
				records[update["id"]].update(update)
				answers.append(dict(records[update["id"]]))
		return MagicMock(status_code=200, json=lambda: {"update": answers})

	def sent(self, method: str) -> list[tuple[str, list]]:
		return [
			(endpoint, body["update"] if method == "POST" else body["include"])
			for sent_method, endpoint, body in self.requests
			if sent_method == method
		]


class PushCase(IntegrationTestCase):
	def push(self, shop: Shop, values: dict, parents=None, on_their_own=()) -> int:
		"""
		Push the values to the shop's products. ERPNext knows the variations in `parents` by their parent,
		and the products in `on_their_own` are the ones that load_wc_product finds.
		"""

		def load_wc_product(name, meta_keys=None):
			product_id = int(name.split("~")[1])
			record = next((record for record in on_their_own if record["id"] == product_id), None)
			if not record:
				raise frappe.DoesNotExistError
			return frappe.get_doc(
				WooCommerceProduct.pre_init_document(dict(record), shop.woocommerce_server_url)
			)

		with (
			patch.object(WooCommerceProduct, "_init_api", return_value=[shop]),
			patch.object(product_push, "get_variation_parents", return_value=parents or {}),
			patch.object(product_push, "load_wc_product", side_effect=load_wc_product) as load,
			patch.object(frappe, "log_error") as log_error,
		):
			self.result = push_to_products(SERVER, values, ERROR_TITLE)
		self.load_wc_product, self.log_error = load, log_error
		return self.result.written

	def logged(self) -> list[str]:
		"""
		The messages of the Error Logs with the push's own title
		"""
		return [call.args[1] for call in self.log_error.call_args_list if call.args[0] == ERROR_TITLE]


class TestPushToProducts(PushCase):
	def test_only_what_differs_is_written_under_each_products_id(self):
		shop = Shop([product(12), product(13), product(14, stock_quantity=3)])

		written = self.push(shop, {"12": stock(5), "13": stock(7), "14": stock(0)})

		self.assertEqual(written, 2)
		self.assertEqual(shop.sent("GET"), [("products", "12,13,14")])
		self.assertEqual(
			shop.sent("POST"),
			[("products/batch", [{"id": 13, "stock_quantity": 7}, {"id": 14, "stock_quantity": 0}])],
		)
		# Only the fields a push writes are read
		fields = shop.requests[0][2]["_fields"].split(",")
		self.assertIn("stock_quantity", fields)
		self.assertNotIn("meta_data", fields)

	def test_variations_are_read_and_written_through_their_parent(self):
		shop = Shop(
			[product(12)],
			variations={7: [product(71, "variation", parent_id=7), product(72, "variation", parent_id=7)]},
		)

		self.push(shop, {"71": stock(4), "72": stock(5), "12": stock(9)}, parents={"71": "7", "72": "7"})

		self.assertEqual(shop.sent("GET"), [("products/7/variations", "71,72"), ("products", "12")])
		self.assertEqual(
			shop.sent("POST"),
			[
				("products/7/variations/batch", [{"id": 71, "stock_quantity": 4}]),
				("products/batch", [{"id": 12, "stock_quantity": 9}]),
			],
		)

	def test_a_product_its_list_leaves_out_is_read_on_its_own(self):
		# A variation whose Item isn't a variant: ERPNext doesn't know its parent
		variation = product(81, "variation", parent_id=8)
		shop = Shop(variations={8: [variation]})

		written = self.push(shop, {"81": stock(2), "82": stock(1)}, on_their_own=[variation])

		self.assertEqual(written, 1)
		self.assertEqual(
			[call.args[0] for call in self.load_wc_product.call_args_list],
			["one.example.com~81", "one.example.com~82"],
		)
		# A push reads no meta
		self.assertEqual([call.kwargs["meta_keys"] for call in self.load_wc_product.call_args_list], [(), ()])
		self.assertEqual(
			shop.sent("POST"), [("products/8/variations/batch", [{"id": 81, "stock_quantity": 2}])]
		)
		# The other one has been deleted, which isn't an error (TestMissingProducts)
		self.assertEqual(self.logged(), [])
		self.assertEqual(self.result.failed, [])
		self.assertEqual(self.result.missing, ["one.example.com~82"])

	def test_a_product_woocommerce_refuses_is_logged_and_the_others_are_written(self):
		shop = Shop([product(12), product(13)], refused={13})

		written = self.push(shop, {"12": stock(1), "13": stock(2)})

		self.assertEqual(written, 1)
		self.assertEqual(len(self.logged()), 1)
		self.assertIn("one.example.com~13", self.logged()[0])
		self.assertIn("woocommerce_rest_invalid_id", self.logged()[0])
		self.assertEqual(self.result.failed, ["one.example.com~13"])

	def test_a_failed_request_is_logged_and_the_next_one_still_goes(self):
		shop = Shop(
			[product(12)],
			variations={7: [product(71, "variation", parent_id=7)]},
			failing={"products/7/variations/batch"},
		)

		written = self.push(shop, {"71": stock(4), "12": stock(9)}, parents={"71": "7"})

		self.assertEqual(written, 1)
		self.assertEqual(
			[endpoint for endpoint, _updates in shop.sent("POST")],
			["products/7/variations/batch", "products/batch"],
		)
		self.assertEqual(len(self.logged()), 1)
		self.assertIn("one.example.com~71", self.logged()[0])
		self.assertEqual(self.result.failed, ["one.example.com~71"])

	def test_products_the_shop_wont_list_are_logged_once_and_not_asked_for_again(self):
		shop = Shop([product(12), product(13)], failing={"products"})

		written = self.push(shop, {"12": stock(1), "13": stock(2)})

		self.assertEqual(written, 0)
		self.assertEqual(len(shop.sent("GET")), 1)
		self.assertEqual(shop.sent("POST"), [])
		self.load_wc_product.assert_not_called()
		self.assertEqual(len(self.logged()), 1)
		self.assertIn("one.example.com~12, one.example.com~13", self.logged()[0])
		self.assertEqual(self.result.failed, ["one.example.com~12", "one.example.com~13"])

	def test_a_hundred_products_are_read_and_written_a_request(self):
		shop = Shop([product(product_id) for product_id in range(1, 251)])

		written = self.push(shop, {str(product_id): stock(0) for product_id in range(1, 251)})

		self.assertEqual(written, 250)
		self.assertEqual([len(ids.split(",")) for _endpoint, ids in shop.sent("GET")], [100, 100, 50])
		self.assertEqual([len(updates) for _endpoint, updates in shop.sent("POST")], [100, 100, 50])

	def test_nothing_is_sent_to_a_product_that_has_the_values(self):
		shop = Shop([product(12), product(13, "variable", regular_price="")])

		# A variable product's prices live on its variations
		written = self.push(shop, {"12": stock(5), "13": {"regular_price": 15.0}})

		self.assertEqual(written, 0)
		self.assertEqual(shop.sent("POST"), [])
		self.assertEqual(self.result.failed, [])

	def load(self, fields: list[str], **kwargs) -> tuple[Shop, dict, MagicMock]:
		"""
		Read a product and a variation of the shop with these fields, and return the shop, what was read and
		the mock of load_wc_product, which reads a variation as the Item sync does
		"""
		variation = product(71, "variation", parent_id=7, weight="2.5", categories=[])
		shop = Shop([product(12, weight="1.5")], variations={7: [variation]})
		with (
			patch.object(WooCommerceProduct, "_init_api", return_value=[shop]),
			patch.object(product_push, "get_variation_parents", return_value={"71": "7"}),
			patch.object(
				product_push,
				"load_wc_product",
				side_effect=lambda name, meta_keys=None: frappe.get_doc(
					WooCommerceProduct.pre_init_document(dict(variation), shop.woocommerce_server_url)
				),
			) as load_wc_product,
		):
			products = product_push.load_products(SERVER, ["12", "71"], ERROR_TITLE, fields=fields, **kwargs)
		return shop, products, load_wc_product

	def test_variations_are_read_through_their_parent_with_the_fields_it_gives_alike(self):
		shop, products, load_wc_product = self.load(["weight"])

		self.assertEqual(shop.sent("GET"), [("products", "12"), ("products/7/variations", "71")])
		fields = shop.requests[1][2]["_fields"].split(",")
		self.assertIn("weight", fields)
		self.assertNotIn("stock_quantity", fields)
		load_wc_product.assert_not_called()
		self.assertEqual(
			{key: product.weight for key, product in products.items()}, {"12": "1.5", "71": "2.5"}
		)

	def test_variations_are_read_on_their_own_for_a_field_their_parent_does_not_give_alike(self):
		# The parent's endpoint names a variation by its options, and leaves out its categories, for example
		for fields in (["weight", "woocommerce_name"], ["categories"], ["*"]):
			with self.subTest(fields=fields):
				shop, products, load_wc_product = self.load(fields)

				self.assertEqual(shop.sent("GET"), [("products", "12")])
				load_wc_product.assert_called_once_with("one.example.com~71", meta_keys=())
				self.assertEqual(set(products), {"12", "71"})

	def test_products_are_read_with_only_the_meta_asked_for(self):
		shop, _products, _load = self.load(["meta_data"], meta_keys=["_gtin"])

		self.assertEqual(
			[params["include_meta[0]"] for _method, _endpoint, params in shop.requests], ["_gtin"] * 2
		)
		# Read on its own, a variation gets the same keys
		_shop, _products, load_wc_product = self.load(["*"], meta_keys=["_gtin"])
		load_wc_product.assert_called_once_with("one.example.com~71", meta_keys=["_gtin"])


class TestMissingProducts(PushCase):
	"""
	A product the shop no longer has marks its links, which the automatic pushes then leave out, for a person to
	remove, and a push that finds it again unmarks them
	"""

	def setUp(self):
		frappe.db.savepoint("missing_products")
		self.addCleanup(frappe.db.rollback, save_point="missing_products")
		for item_code, woocommerce_id in (("_Test WC Mug", "12"), ("_Test WC Gone", "82")):
			item = frappe.get_doc(
				{
					"doctype": "Item",
					"name": item_code,
					"item_code": item_code,
					"item_name": item_code,
					"stock_uom": "Nos",
					"item_group": "All Item Groups",
					"is_stock_item": 1,
				}
			)
			item.append(
				"woocommerce_servers",
				{"woocommerce_server": SERVER, "woocommerce_id": woocommerce_id, "enable_sync": 1},
			)
			item.db_insert()
			item.woocommerce_servers[0].db_insert()

	@staticmethod
	def is_marked(item_code) -> bool:
		return bool(
			frappe.db.get_value(
				"Item WooCommerce Server", {"parent": item_code, "parenttype": "Item"}, "woocommerce_missing"
			)
		)

	@staticmethod
	def comments(item_code) -> list[str]:
		return frappe.get_all(
			"Comment",
			filters={"reference_doctype": "Item", "reference_name": item_code, "comment_type": "Info"},
			pluck="content",
		)

	def test_a_product_the_shop_no_longer_has_marks_its_links_once(self):
		shop = Shop([product(12)])

		for _push in range(2):
			self.push(shop, {"12": stock(1), "82": stock(1)})

			self.assertEqual(self.result.missing, [f"{SERVER}~82"])
			self.assertEqual(self.logged(), [])
		self.assertTrue(self.is_marked("_Test WC Gone"))
		self.assertFalse(self.is_marked("_Test WC Mug"))
		# Told once, on the Item
		self.assertEqual(len(self.comments("_Test WC Gone")), 1)
		self.assertIn("has no product 82", self.comments("_Test WC Gone")[0])

	def test_a_product_found_again_is_unmarked(self):
		frappe.db.set_value("Item WooCommerce Server", {"parent": "_Test WC Gone"}, "woocommerce_missing", 1)

		self.push(Shop([product(82)]), {"82": stock(1)})

		self.assertFalse(self.is_marked("_Test WC Gone"))
		self.assertEqual(self.result.missing, [])

	def test_the_automatic_pushes_leave_a_marked_link_out(self):
		from woocommerce_conduit.tasks import stock_update
		from woocommerce_conduit.tasks.sync_item_prices import SynchroniseItemPrice

		frappe.db.set_value("Item WooCommerce Server", {"parent": "_Test WC Gone"}, "woocommerce_missing", 1)
		server = frappe._dict(
			name=SERVER,
			enabled=1,
			enable_price_list_sync=1,
			price_list="Standard Selling",
			sync_prices_for_disabled_items=0,
			enable_stock_level_synchronisation=1,
			warehouses=[],
		)

		self.assertEqual(stock_update.get_linked_items({"_Test WC Mug", "_Test WC Gone"}), ["_Test WC Mug"])
		gone = frappe.get_doc("Item", "_Test WC Gone")
		with patch.object(frappe, "get_cached_doc", return_value=server):
			self.assertEqual(stock_update.get_stock_pushes(gone), [])
			# A person's push from the Item form tries it
			self.assertEqual(
				[push[1] for push in stock_update.get_stock_pushes(gone, include_missing=True)], ["82"]
			)
		for include_missing, linked in ((False, ["_Test WC Mug"]), (True, ["_Test WC Gone", "_Test WC Mug"])):
			sync = SynchroniseItemPrice(
				servers=[server],
				item_codes=["_Test WC Mug", "_Test WC Gone"],
				include_missing=include_missing,
			)
			sync.wc_server = server
			self.assertEqual(sorted(row.item_code for row in sync.get_connections()), linked)

	def test_a_person_is_told_the_shop_has_no_such_product(self):
		from woocommerce_conduit.tasks.product_push import PushResult, throw_unpushed

		with self.assertRaisesRegex(frappe.ValidationError, "has no product one.example.com~82"):
			throw_unpushed("_Test WC Gone", PushResult(missing=[f"{SERVER}~82"]), "{0} not pushed to {1}")
		throw_unpushed("_Test WC Mug", PushResult(written=1), "{0} not pushed to {1}")

	def test_a_link_to_another_product_is_no_longer_marked(self):
		frappe.db.set_value("Item WooCommerce Server", {"parent": "_Test WC Gone"}, "woocommerce_missing", 1)
		from woocommerce_conduit.tasks.sync_items import validate_unique_connections

		item = frappe.get_doc("Item", "_Test WC Gone")
		item._doc_before_save = frappe.get_doc("Item", "_Test WC Gone")
		validate_unique_connections(item)
		self.assertTrue(item.woocommerce_servers[0].woocommerce_missing)

		item.woocommerce_servers[0].woocommerce_id = "83"
		validate_unique_connections(item)
		self.assertFalse(item.woocommerce_servers[0].woocommerce_missing)

	def test_the_card_counts_the_items_and_opens_them(self):
		from woocommerce_conduit.tasks.product_push import MISSING_PRODUCTS_CARD, count_items_missing_in_shop

		before = count_items_missing_in_shop()["value"]
		frappe.db.set_value("Item WooCommerce Server", {"parent": "_Test WC Gone"}, "woocommerce_missing", 1)

		result = count_items_missing_in_shop()

		self.assertEqual(result["value"], before + 1)
		self.assertEqual(result["route"], ["List", "Item"])
		self.assertIn("_Test WC Gone", result["route_options"]["name"][1])
		# prestige_garden reads the card by its name, and calls its method
		card = frappe.get_doc("Number Card", MISSING_PRODUCTS_CARD)
		self.assertEqual(
			(card.type, card.method),
			("Custom", "woocommerce_conduit.tasks.product_push.count_items_missing_in_shop"),
		)

	def test_the_card_at_none_opens_an_empty_list(self):
		from woocommerce_conduit.tasks.product_push import count_items_missing_in_shop

		frappe.db.set_value("Item WooCommerce Server", {"woocommerce_missing": 1}, "woocommerce_missing", 0)
		result = count_items_missing_in_shop()
		self.assertEqual(result["value"], 0)
		self.assertEqual(frappe.get_all("Item", filters=result["route_options"]), [])

	def test_the_card_counts_only_for_who_may_read_items(self):
		from woocommerce_conduit.tasks.product_push import count_items_missing_in_shop

		frappe.set_user("Guest")
		try:
			with self.assertRaises(frappe.PermissionError):
				count_items_missing_in_shop()
		finally:
			frappe.set_user("Administrator")
