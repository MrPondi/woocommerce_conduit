"""
What the live tests share: a test case for the live tests' shop (live_tests/run.sh), which they are skipped
without, and a client that makes the shop's records without the code under test.
"""

import os
import unittest
import uuid

import frappe
import requests
from frappe.tests import IntegrationTestCase
from woocommerce import API

from woocommerce_conduit.tests.live.site import COMPANY
from woocommerce_conduit.woocommerce.woocommerce_api import (
	clear_api_clients,
	generate_woocommerce_record_name_from_domain_and_id,
	parse_domain_from_url,
)

SHOP_URL = os.environ.get("WOOCOMMERCE_TEST_URL")
# The name live_tests/shop/setup.sh gives the shop. The tests write to no other.
SHOP_NAME = "Conduit Test Shop"
# Names what this run makes in the shop
RUN_ID = uuid.uuid4().hex[:8]


def check_test_shop():
	"""
	Refuse a shop that isn't the live tests' own, as the tests write to it
	"""
	name = requests.get(f"{SHOP_URL}/wp-json/", params={"_fields": "name"}, timeout=40).json().get("name")
	if name != SHOP_NAME:
		raise RuntimeError(f"{SHOP_URL} is {name!r}, not the live tests' shop {SHOP_NAME!r}")


def get_shop_client() -> API:
	return API(
		url=SHOP_URL,
		consumer_key=os.environ["WOOCOMMERCE_TEST_CONSUMER_KEY"],
		consumer_secret=os.environ["WOOCOMMERCE_TEST_CONSUMER_SECRET"],
		version="wc/v3",
		timeout=40,
	)


def make_server(**values):
	"""
	The WooCommerce Server of the shop, enabled, which checks the credentials as it saves
	"""
	company = frappe.get_cached_doc("Company", COMPANY)
	server = frappe.get_doc(
		{
			"doctype": "WooCommerce Server",
			"woocommerce_server_url": SHOP_URL,
			"api_consumer_key": os.environ["WOOCOMMERCE_TEST_CONSUMER_KEY"],
			"api_consumer_secret": os.environ["WOOCOMMERCE_TEST_CONSUMER_SECRET"],
			"enabled": 1,
			"creation_user": "Administrator",
			"company": COMPANY,
			"item_group": "Products",
			"warehouse": company.default_warehouse
			or frappe.db.get_value("Warehouse", {"company": COMPANY, "warehouse_name": "Stores"}),
			"freight_and_forwarding_account": frappe.db.get_value(
				"Account", {"company": COMPANY, "account_name": "Freight and Forwarding Charges"}
			),
			"sales_taxes_and_charges_template": frappe.db.get_value(
				"Sales Taxes and Charges Template", {"company": COMPANY, "is_default": 1}
			),
			**values,
		}
	)
	server.insert()
	return server


@unittest.skipUnless(SHOP_URL, "Needs the live tests' shop: live_tests/run.sh")
class LiveShopTestCase(IntegrationTestCase):
	"""
	A test against the live tests' shop, with a WooCommerce Server of it. What a test makes in the shop it
	deletes after (`make`), and the site's records roll back with the class.
	"""

	@classmethod
	def setUpClass(cls):
		super().setUpClass()
		check_test_shop()
		cls.shop = get_shop_client()
		cls.server = make_server()
		cls.addClassCleanup(clear_api_clients)

	def make(self, endpoint: str, values: dict) -> dict:
		"""
		Make a record in the shop through `endpoint`, and delete it for good after the test
		"""
		response = self.shop.post(endpoint, values)
		self.assertEqual(response.status_code, 201, response.text)
		record = response.json()
		self.addCleanup(self.shop.delete, f"{endpoint}/{record['id']}", params={"force": "true"})
		return record

	def make_product(self, **values) -> dict:
		return self.make(
			"products",
			{"name": f"Live {RUN_ID}", "type": "simple", "regular_price": "100.00", **values},
		)

	def record_name(self, record_id: int) -> str:
		"""
		The name of a shop's record in the WooCommerce Product and Order doctypes
		"""
		return generate_woocommerce_record_name_from_domain_and_id(parse_domain_from_url(SHOP_URL), record_id)
