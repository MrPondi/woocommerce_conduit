import frappe
from frappe.utils import flt

from woocommerce_conduit.tests.live.shop import RUN_ID, LiveShopTestCase


class TestShop(LiveShopTestCase):
	def test_a_wrong_key_is_refused(self):
		server = frappe.get_doc("WooCommerce Server", self.server.name)
		server.api_consumer_secret = "cs_" + "0" * 40
		with self.assertRaisesRegex(frappe.ValidationError, "credentials are not valid"):
			server.test_api_credentials()

	def test_the_server_reads_the_shops_tax_classes(self):
		tax_classes, error = self.server.fetch_tax_classes()
		self.assertIsNone(error)
		self.assertEqual(set(tax_classes), {"standard", "obnizona-stawka", "zerowa-stawka"})

	def test_a_product_loads_as_the_shop_has_it(self):
		record = self.make_product(sku=f"LIVE-{RUN_ID}", regular_price="1234.50")
		# With a dot, though the shop shows prices with a decimal comma
		self.assertEqual(record["regular_price"], "1234.50")

		product = frappe.get_doc("WooCommerce Product", self.record_name(record["id"]))
		self.assertEqual(product.woocommerce_name, record["name"])
		self.assertEqual(product.sku, f"LIVE-{RUN_ID}")
		self.assertEqual(flt(product.regular_price), 1234.5)
