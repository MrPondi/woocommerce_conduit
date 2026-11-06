from unittest.mock import patch

import frappe
from erpnext.stock import get_item_details
from frappe import _dict
from frappe.tests import IntegrationTestCase
from rq.job import JobStatus

from woocommerce_conduit.tasks import sync
from woocommerce_conduit.tasks.sync import (
	ITEM_PRICE_WRITES,
	enqueue_after_commit_unless_queued,
	enqueue_unless_queued,
	without_item_price_writes,
)


def tick_item_price_writes(test: IntegrationTestCase):
	"""
	Tick ERPNext's Item Price writes on the Stock Settings cached for this request, as the setup wizard does,
	and untick them when the test is done. Stock Settings are never saved: a rolled back save would leave its
	values in Redis.
	"""
	settings = frappe.get_cached_doc("Stock Settings")
	fieldnames = (*ITEM_PRICE_WRITES, "update_price_list_based_on")
	test.addCleanup(settings.update, {fieldname: settings.get(fieldname) for fieldname in fieldnames})
	settings.update({**dict.fromkeys(ITEM_PRICE_WRITES, 1), "update_price_list_based_on": "Rate"})
	return settings


def read_item_price_writes() -> list:
	"""
	The two settings, as ERPNext reads them: insert_item_price from the cached document, get_price_list_rate
	with get_cached_value
	"""
	return [
		frappe.get_cached_doc("Stock Settings").auto_insert_price_list_rate_if_missing,
		frappe.get_cached_value("Stock Settings", "Stock Settings", "update_existing_price_list_rate"),
	]


class TestItemPriceWrites(IntegrationTestCase):
	def setUp(self):
		tick_item_price_writes(self)

	def test_erpnext_writes_no_item_prices_meanwhile(self):
		with without_item_price_writes():
			self.assertEqual(read_item_price_writes(), [0, 0])
		self.assertEqual(read_item_price_writes(), [1, 1])

	def test_they_are_ticked_again_after_an_error(self):
		with self.assertRaises(frappe.ValidationError), without_item_price_writes():
			raise frappe.ValidationError
		self.assertEqual(read_item_price_writes(), [1, 1])

	def test_a_block_inside_another_leaves_them_off(self):
		with without_item_price_writes():
			with without_item_price_writes():
				pass
			self.assertEqual(read_item_price_writes(), [0, 0])
		self.assertEqual(read_item_price_writes(), [1, 1])

	def test_erpnext_reads_them_where_they_are_unticked(self):
		# A line of 80 whose Item has a price of 80 in the Price List: ERPNext looks for the Item's prices only
		# while it may write one, and writes nothing when the price is the same. If ERPNext ever reads the
		# setting from the database, it looks inside the block too, and this fails.
		line = _dict(price_list="Shop", rate=80, currency="PLN", item_code="MUG", stock_uom="Nos")
		get_value = frappe.db.get_value
		with (
			# The Price List's currency. ERPNext reads the System Settings with it too, for today's date.
			patch.object(
				frappe.db,
				"get_value",
				side_effect=lambda doctype, *args, **kwargs: (
					"PLN" if doctype == "Price List" else get_value(doctype, *args, **kwargs)
				),
			),
			patch.object(frappe, "has_permission", return_value=True),
			patch.object(
				get_item_details,
				"get_item_prices_to_auto_update",
				return_value=[_dict(name="IP-1", price_list_rate=80, valid_from=None, valid_upto=None)],
			) as get_prices,
		):
			with without_item_price_writes():
				get_item_details.insert_item_price(line)
			get_prices.assert_not_called()

			get_item_details.insert_item_price(line)
			get_prices.assert_called_once()


class TestEnqueueUnlessQueued(IntegrationTestCase):
	def enqueue(self, status):
		with (
			patch.object(sync, "get_job_status", return_value=status),
			patch("frappe.enqueue") as enqueue,
		):
			enqueue_unless_queued("app.method", job_id="push::MUG-1", item_code="MUG-1")
		return enqueue

	def test_a_waiting_job_takes_the_change_along(self):
		self.enqueue(JobStatus.QUEUED).assert_not_called()

	def test_a_started_job_may_have_read_the_old_values(self):
		self.enqueue(JobStatus.STARTED).assert_called_once_with("app.method", item_code="MUG-1")

	def test_otherwise_the_job_goes_by_its_id(self):
		self.enqueue(None).assert_called_once_with(
			"app.method", job_id="push::MUG-1", deduplicate=True, item_code="MUG-1"
		)

	def test_the_check_waits_for_the_commit(self):
		with (
			patch.object(frappe.db, "after_commit") as after_commit,
			patch.object(sync, "enqueue_unless_queued") as enqueue,
		):
			enqueue_after_commit_unless_queued("app.method", job_id="push::MUG-1", item_code="MUG-1")
			enqueue.assert_not_called()
			after_commit.add.call_args.args[0]()

		enqueue.assert_called_once_with("app.method", "push::MUG-1", item_code="MUG-1")


class TestUnescapeText(IntegrationTestCase):
	def test_escaped_text_reads_plain(self):
		self.assertEqual(sync.unescape_text("Sleeves &amp; Toploader"), "Sleeves & Toploader")
		self.assertEqual(sync.unescape_text("Pan&#8217;s &quot;best&quot;"), 'Pan\u2019s "best"')
		# Escaped twice, it is unescaped once
		self.assertEqual(sync.unescape_text("Tom &amp;amp; Jerry"), "Tom &amp; Jerry")

	def test_plain_text_is_left_alone(self):
		# html.unescape would read the &reg of Smith&regular, and the &copy without its semicolon
		for text in ("Smith&regular", "R&copy 2024", "AT&T", "Mug"):
			with self.subTest(text=text):
				self.assertEqual(sync.unescape_text(text), text)

	def test_anything_but_text_is_left_alone(self):
		for value in (None, 12, ["&amp;"], {"name": "&amp;"}):
			with self.subTest(value=value):
				self.assertEqual(sync.unescape_text(value), value)
