import frappe
from frappe.utils import flt

from woocommerce_conduit.tasks.product_push import push_to_products
from woocommerce_conduit.tests.live.shop import RUN_ID, LiveShopTestCase

# A sale the shop has scheduled, far enough ahead that its cron doesn't end it during the run
DATED_SALE = {
	"sale_price": "80.00",
	"date_on_sale_from": "2030-01-01T00:00:00",
	"date_on_sale_to": "2030-01-31T23:59:59",
}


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

	def push_sale(self, record: dict, sale_price, error_title="Live test: sale") -> int:
		"""
		Push a sale without dates to the product, as the price push does: a rate, or 0 for none. Returns how
		many products were written.
		"""
		values = {
			"regular_price": 100.0,
			"sale_price": sale_price,
			"date_on_sale_from": None,
			"date_on_sale_to": None,
		}
		result = push_to_products(self.server.name, {str(record["id"]): values}, error_title)
		self.assertEqual(result.failed, [])
		return result.written

	def test_a_withdrawn_sale_leaves_no_dates(self):
		record = self.make_product(**DATED_SALE)
		self.assertEqual(record["date_on_sale_to"], DATED_SALE["date_on_sale_to"])

		self.assertEqual(self.push_sale(record, 0), 1)

		product = self.shop.get(f"products/{record['id']}").json()
		self.assertEqual(product["sale_price"], "")
		self.assertIsNone(product["date_on_sale_from"])
		self.assertIsNone(product["date_on_sale_to"])
		# The shop has what was pushed, so the next push writes nothing
		self.assertEqual(self.push_sale(record, 0), 0)

	def test_a_sale_without_dates_runs_at_once(self):
		record = self.make_product(**DATED_SALE)

		self.assertEqual(self.push_sale(record, 70.0), 1)

		product = self.shop.get(f"products/{record['id']}").json()
		self.assertEqual(flt(product["sale_price"]), 70.0)
		self.assertIsNone(product["date_on_sale_from"])
		self.assertIsNone(product["date_on_sale_to"])
		self.assertTrue(product["on_sale"])
		self.assertEqual(self.push_sale(record, 70.0), 0)
