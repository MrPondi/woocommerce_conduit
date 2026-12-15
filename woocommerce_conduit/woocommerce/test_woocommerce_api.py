import json
from contextlib import nullcontext
from datetime import UTC, datetime, timedelta
from email.utils import format_datetime
from http import HTTPStatus
from unittest.mock import MagicMock, patch

import frappe
import requests
from frappe import _dict
from frappe.tests import IntegrationTestCase
from woocommerce import API

from woocommerce_conduit.integrations import IntegrationsOffError
from woocommerce_conduit.tests import integrations_switch
from woocommerce_conduit.woocommerce import woocommerce_api
from woocommerce_conduit.woocommerce.doctype.woocommerce_order.woocommerce_order import WooCommerceOrder
from woocommerce_conduit.woocommerce.doctype.woocommerce_product.woocommerce_product import (
	WooCommerceProduct,
)
from woocommerce_conduit.woocommerce.woocommerce_api import (
	WooCommerceAPI,
	clear_api_clients,
	get_api_clients,
	get_servers_from_filters,
	map_frappe_filters_to_wc_params,
	parse_retry_after,
)

DATES = {"date_created": "2025-01-01T10:00:00", "date_modified": "2025-01-02T10:00:00"}
# The record fields WooCommerce orders by, by their `orderby`
WC_ORDERBY_FIELDS = {"id": "id", "date": "date_created", "modified": "date_modified"}


class PagedAPI:
	"""
	A server with `count` orders, or orders with these ids, which honours per_page, offset and the
	ordering like WooCommerce. An order is created an hour after the one with the id before it, and
	modified a day after it is created.
	"""

	def __init__(self, server: str, count: int = 0, ids: list[int] | None = None):
		self.woocommerce_server = server
		self.woocommerce_server_url = f"https://{server}"
		self.records = [self.record(i) for i in ids or range(1, count + 1)]
		self.requests = []

	@staticmethod
	def record(order_id: int) -> dict:
		created = datetime(2025, 1, 1) + timedelta(hours=order_id)
		return {
			"id": order_id,
			"date_created": created.isoformat(),
			"date_modified": (created + timedelta(days=1)).isoformat(),
			"total": order_id * 10,
		}

	def get(self, endpoint, params=None, **kwargs):
		params = dict(params or {})
		self.requests.append(params)
		records = self.records
		if orderby := params.get("orderby"):
			field = WC_ORDERBY_FIELDS[orderby]
			records = sorted(records, key=lambda record: record[field], reverse=params.get("order") == "desc")
		offset = params.get("offset", 0)
		page = records[offset : offset + params.get("per_page", 10)]
		return MagicMock(
			status_code=200,
			headers={"x-wp-total": str(len(self.records))},
			json=lambda: [dict(record) for record in page],
		)


class TestPaging(IntegrationTestCase):
	def get_list(self, apis: list[PagedAPI], **args) -> list[str]:
		with patch.object(WooCommerceOrder, "_init_api", return_value=apis):
			records = WooCommerceOrder.get_list_of_records({"fields": ["name"], **args})
		return [record["name"] for record in records]

	def test_a_page_never_has_more_records_than_asked_for(self):
		one, two = PagedAPI("one.example.com", 15), PagedAPI("two.example.com", 15)

		names = self.get_list([one, two], page_length=10)

		self.assertEqual(names, [f"one.example.com~{i}" for i in range(1, 11)])
		# The page was full after the first server
		self.assertEqual(two.requests, [])

	def test_a_server_before_the_offset_is_skipped_by_its_total(self):
		one, two = PagedAPI("one.example.com", 15), PagedAPI("two.example.com", 15)

		names = self.get_list([one, two], page_length=10, start=20)

		self.assertEqual(names, [f"two.example.com~{i}" for i in range(6, 16)])
		self.assertEqual(len(one.requests), 1)

	def test_a_page_runs_on_into_the_next_server(self):
		one, two = PagedAPI("one.example.com", 15), PagedAPI("two.example.com", 15)

		names = self.get_list([one, two], page_length=10, start=10)

		self.assertEqual(
			names,
			[f"one.example.com~{i}" for i in range(11, 16)] + [f"two.example.com~{i}" for i in range(1, 6)],
		)

	def test_more_than_one_request_holds_is_fetched_page_by_page(self):
		one = PagedAPI("one.example.com", 250)

		names = self.get_list([one], page_length=230)

		self.assertEqual(len(names), 230)
		self.assertEqual([params["per_page"] for params in one.requests], [100, 100, 30])
		self.assertEqual([params.get("offset") for params in one.requests], [None, 100, 200])

	def test_only_the_servers_asked_for_are_read(self):
		one, two = PagedAPI("one.example.com", 3), PagedAPI("two.example.com", 3)

		names = self.get_list([one, two], servers=["two.example.com"])

		self.assertEqual(names, [f"two.example.com~{i}" for i in range(1, 4)])
		self.assertEqual(one.requests, [])

	def test_an_ordered_list_of_several_servers_is_merged_before_it_is_cut_to_the_page(self):
		one = PagedAPI("one.example.com", ids=[1, 4, 5, 8])
		two = PagedAPI("two.example.com", ids=[2, 3, 6, 7])

		first = self.get_list([one, two], page_length=3, order_by="woocommerce_id asc")
		second = self.get_list([one, two], page_length=3, start=3, order_by="woocommerce_id asc")

		self.assertEqual(first, ["one.example.com~1", "two.example.com~2", "two.example.com~3"])
		self.assertEqual(second, ["one.example.com~4", "one.example.com~5", "two.example.com~6"])
		# Each server is read from its first record to the end of the page
		self.assertEqual(
			[(params["per_page"], params.get("offset")) for params in one.requests], [(3, None), (6, None)]
		)

	def test_the_default_order_of_the_list_view_is_merged(self):
		one = PagedAPI("one.example.com", ids=[1, 4, 5])
		two = PagedAPI("two.example.com", ids=[2, 3, 6])

		names = self.get_list([one, two], page_length=4, order_by="`tabWooCommerce Order`.`modified` desc")

		self.assertEqual(
			names, ["two.example.com~6", "one.example.com~5", "one.example.com~4", "two.example.com~3"]
		)
		self.assertEqual((one.requests[0]["orderby"], one.requests[0]["order"]), ("modified", "desc"))

	def test_a_field_woocommerce_cannot_order_by_is_merged_newest_first_and_ordered_on_the_page(self):
		one = PagedAPI("one.example.com", ids=[1, 4, 5])
		two = PagedAPI("two.example.com", ids=[2, 3, 6])

		names = self.get_list([one, two], page_length=4, order_by="total asc")

		# The four newest orders, ordered by their total
		self.assertEqual(
			names, ["two.example.com~3", "one.example.com~4", "one.example.com~5", "two.example.com~6"]
		)
		self.assertEqual((one.requests[0]["orderby"], one.requests[0]["order"]), ("date", "desc"))

	def test_one_server_is_read_from_the_offset_also_when_ordered(self):
		one = PagedAPI("one.example.com", 15)

		names = self.get_list([one], page_length=5, start=10, order_by="woocommerce_id asc")

		self.assertEqual(names, [f"one.example.com~{i}" for i in range(11, 16)])
		self.assertEqual([(params["per_page"], params["offset"]) for params in one.requests], [(5, 10)])


class TestVariations(IntegrationTestCase):
	def test_a_variation_has_its_image(self):
		record = WooCommerceProduct.pre_init_document(
			{"id": 9, "parent_id": 7, "image": {"src": "https://one.example.com/red.jpg"}, **DATES},
			woocommerce_server_url="https://one.example.com",
		)

		self.assertEqual(record["image"], "https://one.example.com/red.jpg")
		self.assertEqual(json.loads(record["images"]), [{"src": "https://one.example.com/red.jpg"}])


class TestLoading(IntegrationTestCase):
	def load(self, response):
		api = MagicMock(
			woocommerce_server="one.example.com", woocommerce_server_url="https://one.example.com"
		)
		api.get.return_value = response
		with (
			patch.object(WooCommerceOrder, "_init_api", return_value=[api]),
			patch.object(frappe, "log_error") as log_error,
		):
			try:
				frappe.get_doc("WooCommerce Order", "one.example.com~12")
			finally:
				self.log_error = log_error

	def test_a_missing_record_is_not_found_and_not_an_error(self):
		response = MagicMock(status_code=404)
		response.json.return_value = {
			"code": "woocommerce_rest_shop_order_invalid_id",
			"message": "Błędne id.",
		}
		with self.assertRaises(frappe.DoesNotExistError):
			self.load(response)
		self.log_error.assert_not_called()

	def test_a_404_that_does_not_say_the_id_is_invalid_is_an_error(self):
		# A shop whose REST API is off, and a web server that doesn't pass the request on to WordPress. Taken
		# for a deleted order, either would cancel its Sales Order.
		rest_off = MagicMock(status_code=404, text="no route", request=MagicMock(url="u", body=None))
		rest_off.json.return_value = {"code": "rest_no_route"}
		html = MagicMock(status_code=404, text="<html>", request=MagicMock(url="u", body=None))
		html.json.side_effect = ValueError("not JSON")
		for response in (rest_off, html):
			with self.assertRaises(frappe.ValidationError) as raised:
				self.load(response)
			self.assertNotIsInstance(raised.exception, frappe.DoesNotExistError)
			self.log_error.assert_called_once()

	def test_a_failed_request_is_logged_once(self):
		with self.assertRaises(frappe.ValidationError):
			self.load(MagicMock(status_code=500, text="boom", request=MagicMock(url="u", body=None)))
		self.log_error.assert_called_once()


class TestMetaParams(IntegrationTestCase):
	ALL = WooCommerceProduct.get_wc_fields()

	def test_meta_keys_ask_for_only_that_meta(self):
		params = WooCommerceProduct.get_wc_params(meta_keys=["_gtin", "_brand", "_gtin"])

		# As a PHP array, as products/{id} doesn't split a comma-separated list
		self.assertEqual(
			params, {"_fields": self.ALL, "include_meta[0]": "_brand", "include_meta[1]": "_gtin"}
		)
		self.assertIn("meta_data", self.ALL.split(","))

	def test_without_meta_keys_all_meta_is_asked_for_and_with_none_no_meta(self):
		self.assertEqual(WooCommerceProduct.get_wc_params(), {"_fields": self.ALL})
		without = WooCommerceProduct.get_wc_params(meta_keys=())
		self.assertEqual(without, {"_fields": self.ALL.replace(",meta_data", "")})
		self.assertNotIn("meta_data", without["_fields"].split(","))

	def test_meta_keys_change_nothing_when_the_meta_is_not_asked_for(self):
		self.assertEqual(
			WooCommerceProduct.get_wc_params(["stock_quantity"], meta_keys=["_gtin"]),
			WooCommerceProduct.get_wc_params(["stock_quantity"]),
		)

	def make_api(self, record):
		api = MagicMock(
			woocommerce_server="one.example.com", woocommerce_server_url="https://one.example.com"
		)
		api.get.return_value = MagicMock(status_code=200, headers={}, json=lambda: record)
		return api

	def test_a_record_is_loaded_with_only_the_meta_asked_for(self):
		api = self.make_api({"id": 12, **DATES, "meta_data": [{"key": "_gtin", "value": "590"}]})
		with patch.object(WooCommerceProduct, "_init_api", return_value=[api]):
			product = frappe.get_doc({"doctype": "WooCommerce Product", "name": "one.example.com~12"})
			product.load_from_db(meta_keys=["_gtin"])
			everything = frappe.get_doc("WooCommerce Product", "one.example.com~12")

		(with_keys, with_all) = api.get.call_args_list
		self.assertEqual(with_keys.args[0], "products/12")
		self.assertEqual(with_keys.kwargs["params"], {"_fields": self.ALL, "include_meta[0]": "_gtin"})
		self.assertEqual(json.loads(product.meta_data), [{"key": "_gtin", "value": "590"}])
		# The form reads all of it
		self.assertEqual(with_all.kwargs["params"], {"_fields": self.ALL})
		self.assertTrue(everything.meta_data)

	def test_records_are_read_with_only_the_meta_asked_for(self):
		api = self.make_api([{"id": 12, **DATES}])
		with patch.object(WooCommerceProduct, "_init_api", return_value=[api]):
			WooCommerceProduct.load_records("one.example.com", ["12"], ["*"], meta_keys=["_gtin"])
			WooCommerceProduct.load_records("one.example.com", ["12"], ["*"], meta_keys=[])

		(with_keys, without) = [call.kwargs["params"] for call in api.get.call_args_list]
		self.assertEqual((with_keys["include"], with_keys["include_meta[0]"]), ("12", "_gtin"))
		self.assertIn("meta_data", with_keys["_fields"].split(","))
		self.assertNotIn("include_meta[0]", without)
		self.assertNotIn("meta_data", without["_fields"].split(","))


class TestChanges(IntegrationTestCase):
	def test_values_are_compared_by_value(self):
		with patch.object(WooCommerceProduct, "_init_api", return_value=[]):
			product = frappe.get_doc(
				{
					"doctype": "WooCommerce Product",
					"name": "one.example.com~1",
					"regular_price": "10",
					"sale_price": "",
					"stock_quantity": 3,
					"date_on_sale_from": None,
				}
			)

		changes = product.get_changes(
			{"regular_price": 10.0, "sale_price": 0, "date_on_sale_from": "", "stock_quantity": 5}
		)

		self.assertEqual(changes, {"stock_quantity": 5})


class TestBatches(IntegrationTestCase):
	@staticmethod
	def make_api(**values) -> MagicMock:
		return MagicMock(
			woocommerce_server="one.example.com", woocommerce_server_url="https://one.example.com", **values
		)

	def test_records_are_read_by_id_a_hundred_a_request_with_only_the_fields_asked_for(self):
		def get(endpoint, params=None, **kwargs):
			records = [{"id": int(i), "parent_id": 7, **DATES} for i in params["include"].split(",")]
			return MagicMock(status_code=200, headers={}, json=lambda: records)

		api = self.make_api()
		api.get.side_effect = get
		ids = [str(i) for i in range(1, 151)]
		with patch.object(WooCommerceProduct, "_init_api", return_value=[api]):
			products = WooCommerceProduct.load_records(
				"one.example.com", ids, ["stock_quantity"], endpoint="products/7/variations"
			)

		self.assertEqual(list(products), ids)
		self.assertEqual(products["12"].name, "one.example.com~12")
		requests_sent = api.get.call_args_list
		self.assertEqual([call.args[0] for call in requests_sent], ["products/7/variations"] * 2)
		self.assertEqual([call.kwargs["params"]["per_page"] for call in requests_sent], [100, 50])
		self.assertEqual(requests_sent[1].kwargs["params"]["include"], ",".join(ids[100:]))
		self.assertEqual(
			requests_sent[0].kwargs["params"]["_fields"],
			"id,name,type,parent_id,date_created,date_modified,date_modified_gmt,stock_quantity",
		)

	def test_a_batch_is_answered_by_id(self):
		answers = [{"id": 12, "stock_quantity": 3}, {"id": 13, "error": {"code": "invalid_id"}}]
		api = self.make_api()
		api.post.return_value = MagicMock(status_code=200, json=lambda: {"update": answers})
		updates = [{"id": 12, "stock_quantity": 3}, {"id": 13, "stock_quantity": 1}]
		with patch.object(WooCommerceProduct, "_init_api", return_value=[api]):
			result = WooCommerceProduct.write_batch("one.example.com", "products/batch", updates)

		api.post.assert_called_once_with("products/batch", {"update": updates}, idempotent=True)
		self.assertEqual(result, {"12": answers[0], "13": answers[1]})

	def test_a_batch_the_shop_fails_raises_and_is_logged_once(self):
		api = self.make_api()
		api.post.return_value = MagicMock(status_code=500, text="boom", request=MagicMock(url="u", body=None))
		with (
			patch.object(WooCommerceProduct, "_init_api", return_value=[api]),
			patch.object(frappe, "log_error") as log_error,
		):
			with self.assertRaises(frappe.ValidationError):
				WooCommerceProduct.write_batch("one.example.com", "products/batch", [{"id": 12}])

		log_error.assert_called_once()

	def test_a_variation_is_written_in_a_batch_of_its_parent(self):
		with patch.object(WooCommerceProduct, "_init_api", return_value=[]):
			variation = frappe.get_doc(
				{"doctype": "WooCommerce Product", "name": "one.example.com~71", "parent_id": 7}
			)
			product = frappe.get_doc(
				{"doctype": "WooCommerce Product", "name": "one.example.com~12", "parent_id": 0}
			)

		self.assertEqual(variation.get_batch_endpoint(), "products/7/variations/batch")
		self.assertEqual(product.get_batch_endpoint(), "products/batch")

	def test_a_saved_order_writes_its_status_in_a_batch_of_one(self):
		api = self.make_api()
		answer = {"id": 5, "status": "completed", "date_modified": "2025-02-01T10:00:00"}
		api.post.return_value = MagicMock(status_code=200, json=lambda: {"update": [answer]})
		record = {"doctype": "WooCommerce Order", "name": "one.example.com~5", "status": "processing"}
		with patch.object(WooCommerceOrder, "_init_api", return_value=[api]):
			order = frappe.get_doc(record)
			order._doc_before_save = frappe.get_doc(record)
			order.update({"status": "completed", "customer_note": "Leave it at the door"})
			order.db_update()

		api.post.assert_called_once_with(
			"orders/batch", {"update": [{"id": 5, "status": "completed"}]}, idempotent=True
		)
		self.assertEqual(order.woocommerce_date_modified, "2025-02-01T10:00:00")


class TestApiClients(IntegrationTestCase):
	def test_clients_are_built_once_per_request(self):
		server = _dict(
			name="one.example.com", woocommerce_server_url="https://one.example.com", log_all_requests=0
		)
		clear_api_clients()
		try:
			with (
				patch.object(frappe, "get_all", return_value=[server]) as get_all,
				patch.object(woocommerce_api, "get_decrypted_password", return_value="secret"),
			):
				first, second = get_api_clients(), get_api_clients()
				clear_api_clients()
				third = get_api_clients()
		finally:
			clear_api_clients()

		self.assertIs(first, second)
		self.assertIsNot(first, third)
		self.assertEqual(get_all.call_count, 2)
		self.assertEqual(first[0].woocommerce_server, "one.example.com")


def make_response(status_code: int, text: str = "{}", headers: dict | None = None) -> MagicMock:
	return MagicMock(
		status_code=status_code,
		ok=status_code < 400,
		reason=HTTPStatus(status_code).phrase,
		text=text,
		elapsed=timedelta(seconds=0.25),
		headers=headers or {},
	)


def integrations_on():
	"""
	The site's integrations_live switch on, for a test that sends a request through the client to a mocked shop
	"""
	return integrations_switch(1)


class TestIntegrationsSwitch(IntegrationTestCase):
	def test_the_client_sends_nothing_while_the_switch_is_off(self):
		api = WooCommerceAPI("https://shop.example.com", "ck", "cs", woocommerce_server="shop.example.com")
		for value in (None, 0, ""):
			with (
				self.subTest(integrations_live=value),
				integrations_switch(value),
				patch.object(API, "_API__request") as sent,
				self.assertRaises(IntegrationsOffError) as refused,
			):
				api.get("orders/12")
			sent.assert_not_called()
			self.assertIn("Integrations are off on this site", str(refused.exception))

	def test_the_client_sends_with_the_switch_on(self):
		api = WooCommerceAPI("https://shop.example.com", "ck", "cs", woocommerce_server="shop.example.com")
		with integrations_on(), patch.object(API, "_API__request", return_value=make_response(200)) as sent:
			self.assertEqual(api.get("orders/12").status_code, 200)
		sent.assert_called_once()


class TestRequestLog(IntegrationTestCase):
	def request(self, response=None, error=None, **client) -> MagicMock:
		"""
		Make a GET with the client, and return the deferred_insert that the log went through
		"""
		api = WooCommerceAPI(
			"https://shop.example.com", "ck", "cs", woocommerce_server="shop.example.com", **client
		)
		with (
			patch.object(API, "_API__request", return_value=response, side_effect=error),
			patch.object(woocommerce_api, "deferred_insert") as deferred_insert,
			patch.object(frappe, "in_test", False),
			integrations_on(),
		):
			try:
				api.get("orders/12", params={"_fields": "id"})
			except ConnectionError:
				pass
		return deferred_insert

	def logged(self, deferred_insert: MagicMock) -> dict:
		deferred_insert.assert_called_once()
		doctype, records = deferred_insert.call_args.args
		self.assertEqual(doctype, "Integration Request")
		return records[0]

	def test_a_successful_request_is_not_logged(self):
		self.request(make_response(200)).assert_not_called()

	def test_a_failed_request_is_logged_against_its_server(self):
		log = self.logged(self.request(make_response(404, '{"code": "not_found"}')))

		self.assertEqual(log["status"], "Failed")
		self.assertEqual(log["integration_request_service"], "WooCommerce")
		self.assertEqual(log["request_description"], "GET orders/12 (0.25 s)")
		self.assertEqual(log["url"], "https://shop.example.com/wp-json/wc/v3/orders/12")
		self.assertEqual(log["error"], "404 Not Found")
		self.assertEqual(log["output"], '{"code": "not_found"}')
		self.assertEqual(
			(log["reference_doctype"], log["reference_docname"]), ("WooCommerce Server", "shop.example.com")
		)

	def test_a_request_that_raises_is_logged_with_its_traceback(self):
		log = self.logged(self.request(error=ConnectionError("unreachable")))

		self.assertEqual(log["status"], "Failed")
		self.assertIn("ConnectionError: unreachable", log["error"])
		self.assertIsNone(log["output"])

	def test_every_request_is_logged_when_the_server_asks_for_it(self):
		log = self.logged(self.request(make_response(200), log_all_requests=True))

		self.assertEqual(log["status"], "Completed")
		self.assertIsNone(log["error"])

	def test_a_long_response_is_cut_short(self):
		log = self.logged(
			self.request(make_response(400, "x" * (woocommerce_api.LOGGED_RESPONSE_LENGTH + 10)))
		)

		self.assertEqual(len(log["output"]), woocommerce_api.LOGGED_RESPONSE_LENGTH)


def get_order(api: WooCommerceAPI):
	return api.get("orders/12")


def post_refund(api: WooCommerceAPI):
	return api.post("orders/12/refunds", {"amount": "10.00"})


def post_batch(api: WooCommerceAPI):
	return api.post("products/batch", {"update": [{"id": 12, "stock_quantity": 3}]}, idempotent=True)


class TestRetries(IntegrationTestCase):
	def send(self, *answers, request=get_order, in_web_request: bool = False):
		"""
		Send a request that the shop answers with each of `answers` in turn, a response or an error, and
		return what the client returns. `tries` counts the requests sent, `waits` the seconds waited before
		each retry.
		"""
		api = WooCommerceAPI("https://shop.example.com", "ck", "cs", woocommerce_server="shop.example.com")
		with (
			patch.object(API, "_API__request", side_effect=answers) as sent,
			integrations_on(),
			patch.object(woocommerce_api, "sleep") as sleep,
			# Without the random part of the wait
			patch.object(woocommerce_api.random, "uniform", return_value=1),
			patch.object(frappe, "request", MagicMock(), create=True) if in_web_request else nullcontext(),
		):
			try:
				return request(api)
			finally:
				self.sent = sent
				self.tries = sent.call_count
				self.waits = [call.args[0] for call in sleep.call_args_list]

	def test_a_request_the_shop_turned_away_is_sent_again(self):
		response = self.send(make_response(429), make_response(200))

		self.assertEqual(response.status_code, 200)
		self.assertEqual(self.waits, [1])

	def test_a_failing_shop_is_tried_three_more_times_with_longer_waits(self):
		response = self.send(*[make_response(503)] * 5)

		self.assertEqual(response.status_code, 503)
		self.assertEqual(self.tries, 4)
		self.assertEqual(self.waits, [1, 2, 4])

	def test_the_wait_the_shop_asks_for_is_kept(self):
		self.send(make_response(429, headers={"Retry-After": "7"}), make_response(200))

		self.assertEqual(self.waits, [7])

	def test_the_shop_can_ask_to_wait_until_a_date(self):
		in_a_minute = format_datetime(datetime.now(UTC) + timedelta(minutes=1), usegmt=True)

		self.send(make_response(503, headers={"Retry-After": in_a_minute}), make_response(200))

		self.assertAlmostEqual(self.waits[0], 60, delta=2)

	def test_a_shop_that_asks_for_a_long_wait_is_not_waited_for(self):
		# As WordPress answers while it is being updated
		response = self.send(make_response(503, headers={"Retry-After": "600"}), make_response(200))

		self.assertEqual(response.status_code, 503)
		self.assertEqual(self.waits, [])

	def test_a_person_waiting_for_a_page_is_not_kept_waiting_as_long(self):
		answers = (make_response(429, headers={"Retry-After": "30"}), make_response(200))

		self.assertEqual(self.send(*answers).status_code, 200)
		self.assertEqual(self.send(*answers, in_web_request=True).status_code, 429)
		self.assertEqual(self.waits, [])

	def test_an_answer_another_try_would_not_change_is_kept(self):
		for status_code in (400, 401, 404):
			with self.subTest(status_code=status_code):
				response = self.send(make_response(status_code), make_response(200))

				self.assertEqual(response.status_code, status_code)
				self.assertEqual(self.tries, 1)

	def test_a_post_is_only_sent_again_when_the_shop_turned_it_away(self):
		# After a 5xx the shop may have made the refund already
		self.assertEqual(
			self.send(make_response(500), make_response(201), request=post_refund).status_code, 500
		)
		self.assertEqual(
			self.send(make_response(429), make_response(201), request=post_refund).status_code, 201
		)

	def test_a_batch_of_updates_is_sent_again_like_a_put(self):
		# It only sets values, so another try sets the same ones
		for answer in (make_response(500), requests.exceptions.ConnectionError("Connection reset by peer")):
			with self.subTest(answer=answer):
				response = self.send(answer, make_response(200), request=post_batch)

				self.assertEqual(response.status_code, 200)
				self.assertEqual(self.tries, 2)
		# requests doesn't know it
		self.assertNotIn("idempotent", self.sent.call_args.kwargs)

	def test_a_dropped_connection_is_tried_again(self):
		response = self.send(
			requests.exceptions.ConnectionError("Connection reset by peer"), make_response(200)
		)

		self.assertEqual(response.status_code, 200)
		self.assertEqual(self.waits, [1])

	def test_a_timeout_a_bad_certificate_or_a_post_that_lost_its_connection_is_not_tried_again(self):
		for error, request in (
			(requests.exceptions.ReadTimeout(), get_order),
			(requests.exceptions.ConnectTimeout(), get_order),
			(requests.exceptions.SSLError(), get_order),
			(requests.exceptions.ConnectionError(), post_refund),
		):
			with self.subTest(error=type(error).__name__, request=request.__name__):
				with self.assertRaises(type(error)):
					self.send(error, make_response(200), request=request)
				self.assertEqual(self.tries, 1)

	def test_each_failed_try_is_logged_as_sent_again(self):
		with (
			patch.object(woocommerce_api, "deferred_insert") as deferred_insert,
			patch.object(frappe, "in_test", False),
		):
			self.send(make_response(429), make_response(200))

		# The 200 isn't, as the server doesn't log every request
		deferred_insert.assert_called_once()
		log = deferred_insert.call_args.args[1][0]
		self.assertEqual(log["status"], "Failed")
		self.assertEqual(log["error"], "429 Too Many Requests\nSent again in 1.0 s")

	def test_retry_after_is_read_as_seconds_or_as_a_date(self):
		self.assertEqual(parse_retry_after("120"), 120)
		# A date that has passed means no wait
		self.assertEqual(parse_retry_after("Wed, 21 Oct 2015 07:28:00 GMT"), 0)
		self.assertIsNone(parse_retry_after(None))
		self.assertIsNone(parse_retry_after("soon"))


class TestFilters(IntegrationTestCase):
	def test_every_form_of_filter_is_understood(self):
		expected = {"status": ["processing"]}
		self.assertEqual(
			map_frappe_filters_to_wc_params({"status": "processing"}, "WooCommerce Order"), expected
		)
		self.assertEqual(
			map_frappe_filters_to_wc_params([["status", "=", "processing"]], "WooCommerce Order"), expected
		)
		self.assertEqual(
			map_frappe_filters_to_wc_params([["WooCommerce Order", "status", "=", "processing"]]), expected
		)

	def test_a_date_range_is_whole_days(self):
		filters = [["WooCommerce Order", "woocommerce_date_created", "Between", ["2026-10-01", "2026-10-31"]]]
		self.assertEqual(
			map_frappe_filters_to_wc_params(filters),
			{"after": "2026-10-01T00:00:00", "before": "2026-11-01T00:00:00"},
		)

	def test_the_fields_of_the_doctype_filter_by_date_too(self):
		filters = [["WooCommerce Order", "modified", ">", "2026-10-30 10:00:00.123456"]]
		self.assertEqual(map_frappe_filters_to_wc_params(filters), {"modified_after": "2026-10-30T10:00:00"})

	def test_names_are_asked_for_by_their_id(self):
		self.assertEqual(
			map_frappe_filters_to_wc_params([["WooCommerce Order", "name", "=", "one.example.com~12"]]),
			{"include": ["12"]},
		)
		self.assertEqual(
			map_frappe_filters_to_wc_params(
				[["WooCommerce Order", "name", "in", ["one.example.com~12", "one.example.com~13"]]]
			),
			{"include": "12,13"},
		)

	def test_a_filter_on_the_server_picks_the_servers(self):
		by_server = {"woocommerce_server": "two.example.com"}
		self.assertEqual(map_frappe_filters_to_wc_params(by_server, "WooCommerce Order"), {})
		self.assertEqual(get_servers_from_filters(by_server, "WooCommerce Order"), {"two.example.com"})
		self.assertEqual(
			get_servers_from_filters([["WooCommerce Order", "name", "=", "one.example.com~12"]]),
			{"one.example.com"},
		)
		self.assertIsNone(get_servers_from_filters([["WooCommerce Order", "status", "=", "processing"]]))

	def test_a_list_by_server_reads_only_that_server(self):
		one, two = PagedAPI("one.example.com", 3), PagedAPI("two.example.com", 3)
		with patch.object(WooCommerceOrder, "_init_api", return_value=[one, two]):
			WooCommerceOrder.get_list_of_records({"filters": {"woocommerce_server": "two.example.com"}})

		self.assertEqual(one.requests, [])
		self.assertEqual(len(two.requests), 1)
		self.assertNotIn("woocommerce_server", two.requests[0])

	def test_the_count_has_the_filters_of_the_list(self):
		one, two = PagedAPI("one.example.com", 3), PagedAPI("two.example.com", 5)
		with patch.object(WooCommerceOrder, "_init_api", return_value=[one, two]):
			count = WooCommerceOrder.get_count_of_records(
				{
					"filters": [
						["WooCommerce Order", "status", "=", "processing"],
						["WooCommerce Order", "woocommerce_server", "=", "two.example.com"],
					]
				}
			)

		self.assertEqual(count, 5)
		self.assertEqual(one.requests, [])
		self.assertEqual(two.requests[0]["status"], ["processing"])
