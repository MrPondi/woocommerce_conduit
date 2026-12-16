from unittest.mock import MagicMock, patch

import frappe
import pymysql
from erpnext.stock import get_item_details
from frappe import _dict
from frappe.tests import IntegrationTestCase
from frappe.utils.file_lock import LockTimeoutError
from rq.job import JobStatus
from rq.timeouts import JobTimeoutException

from woocommerce_conduit import hooks
from woocommerce_conduit.tasks import sync
from woocommerce_conduit.tasks.sync import (
	ITEM_PRICE_WRITES,
	enqueue_after_commit_unless_queued,
	enqueue_unless_queued,
	is_queued_or_running,
	is_transient_error,
	item_price_updates_ticked,
	logs_its_errors,
	warn_of_price_updates,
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


class TestPriceUpdateWarning(IntegrationTestCase):
	def read_settings(self, **values):
		"""
		item_price_updates_ticked with the Stock Settings in the database as given, the rest unticked
		"""
		with patch.object(
			frappe.db, "get_single_value", side_effect=lambda doctype, fieldname: values.get(fieldname, 0)
		):
			return item_price_updates_ticked()

	def test_updates_need_both_settings(self):
		self.assertTrue(
			self.read_settings(auto_insert_price_list_rate_if_missing=1, update_existing_price_list_rate=1)
		)
		self.assertFalse(self.read_settings(update_existing_price_list_rate=1))
		self.assertFalse(self.read_settings(auto_insert_price_list_rate_if_missing=1))

	def test_erpnext_updates_nothing_without_auto_insert(self):
		# Update existing Price List Rate alone writes nothing, as item_price_updates_ticked assumes
		settings = tick_item_price_writes(self)
		settings.auto_insert_price_list_rate_if_missing = 0
		line = _dict(price_list="Shop", rate=80, currency="PLN", item_code="MUG", stock_uom="Nos")
		with patch.object(get_item_details, "get_item_prices_to_auto_update") as get_prices:
			get_item_details.insert_item_price(line)
		get_prices.assert_not_called()

	def test_read_from_the_database_while_the_sync_unticks_them(self):
		with (
			patch.object(frappe.db, "get_single_value", return_value=1),
			without_item_price_writes(),
		):
			self.assertTrue(item_price_updates_ticked())

	def save_settings(self, before: dict, after: dict, servers=("shop.example.com",)):
		"""
		Run the Stock Settings hook on a save that changes these values, the shops that push prices given, and
		return what it said. Nothing is saved.
		"""
		doc = frappe.get_doc("Stock Settings")
		doc.update(before)
		doc._doc_before_save = frappe.copy_doc(doc)
		doc.update(after)
		get_all = frappe.get_all
		with (
			patch.object(
				frappe,
				"get_all",
				side_effect=lambda doctype, *args, **kwargs: (
					[_dict(name=name) for name in servers]
					if doctype == "WooCommerce Server"
					else get_all(doctype, *args, **kwargs)
				),
			) as get_servers,
			patch.object(frappe, "msgprint") as msgprint,
		):
			warn_of_price_updates(doc)
		self.get_servers = get_servers
		return msgprint

	def test_ticking_update_warns(self):
		msgprint = self.save_settings(
			{"auto_insert_price_list_rate_if_missing": 1, "update_existing_price_list_rate": 0},
			{"update_existing_price_list_rate": 1},
		)
		msgprint.assert_called_once()
		self.assertEqual(
			self.get_servers.call_args.kwargs["filters"], {"enabled": 1, "enable_price_list_sync": 1}
		)

	def test_ticking_auto_insert_under_update_warns(self):
		# ERPNext's form hides Update existing under Auto insert, so ticking Auto insert brings it back
		msgprint = self.save_settings(
			{"auto_insert_price_list_rate_if_missing": 0, "update_existing_price_list_rate": 1},
			{"auto_insert_price_list_rate_if_missing": 1},
		)
		msgprint.assert_called_once()

	def test_no_warning_when_unchanged_unticked_or_no_shop_pushes_prices(self):
		ticked = {"auto_insert_price_list_rate_if_missing": 1, "update_existing_price_list_rate": 1}
		# Another setting saved: warned when they were ticked
		self.save_settings(ticked, {"allow_negative_stock": 1}).assert_not_called()
		# Unticked
		self.save_settings(ticked, {"update_existing_price_list_rate": 0}).assert_not_called()
		# No enabled shop pushes prices
		self.save_settings(
			{**ticked, "update_existing_price_list_rate": 0},
			{"update_existing_price_list_rate": 1},
			servers=(),
		).assert_not_called()

	def test_hook_is_registered(self):
		self.assertEqual(
			hooks.doc_events["Stock Settings"]["validate"],
			"woocommerce_conduit.tasks.sync.warn_of_price_updates",
		)


class TestEnqueueUnlessQueued(IntegrationTestCase):
	def enqueue(self, status, next_status=None):
		statuses = {"push::MUG-1": status, "push::MUG-1::next": next_status}
		with (
			patch.object(sync, "get_job_status", side_effect=statuses.get),
			patch("frappe.enqueue") as enqueue,
		):
			enqueue_unless_queued("app.method", job_id="push::MUG-1", item_code="MUG-1")
		return enqueue

	def test_a_waiting_job_takes_the_change_along(self):
		self.enqueue(JobStatus.QUEUED).assert_not_called()
		# Behind one that runs
		self.enqueue(JobStatus.STARTED, JobStatus.QUEUED).assert_not_called()

	def test_a_started_job_may_have_read_the_old_values(self):
		self.enqueue(JobStatus.STARTED).assert_called_once_with(
			"app.method", job_id="push::MUG-1::next", deduplicate=True, item_code="MUG-1"
		)

	def test_otherwise_the_job_goes_by_its_id(self):
		self.enqueue(None).assert_called_once_with(
			"app.method", job_id="push::MUG-1", deduplicate=True, item_code="MUG-1"
		)
		self.enqueue(JobStatus.FINISHED, JobStatus.FINISHED).assert_called_once_with(
			"app.method", job_id="push::MUG-1", deduplicate=True, item_code="MUG-1"
		)

	def test_a_change_while_the_job_behind_runs_gets_the_first_id_again(self):
		# The first job finished, and the one queued behind it has started, maybe after reading the values
		self.enqueue(JobStatus.FINISHED, JobStatus.STARTED).assert_called_once_with(
			"app.method", job_id="push::MUG-1", deduplicate=True, item_code="MUG-1"
		)

	def test_both_running_at_once_queues_one_without_an_id(self):
		# Two workers, one waiting for the other's lock: neither id is free
		self.enqueue(JobStatus.STARTED, JobStatus.STARTED).assert_called_once_with(
			"app.method", item_code="MUG-1"
		)

	def test_changes_while_a_job_runs_queue_one_job_behind_it(self):
		# Say three webhooks of a payment while the order's first sync runs
		statuses = {"push::MUG-1": JobStatus.STARTED}

		def enqueue(method, job_id=None, **kwargs):
			statuses[job_id] = JobStatus.QUEUED

		with (
			patch.object(sync, "get_job_status", side_effect=statuses.get),
			patch("frappe.enqueue", side_effect=enqueue) as frappe_enqueue,
		):
			for _change in range(3):
				enqueue_unless_queued("app.method", job_id="push::MUG-1", item_code="MUG-1")

		frappe_enqueue.assert_called_once()
		self.assertEqual(frappe_enqueue.call_args.kwargs["job_id"], "push::MUG-1::next")

	def test_a_job_behind_another_counts_as_queued_or_running(self):
		for running in ("push::MUG-1", "push::MUG-1::next"):
			with patch.object(sync, "is_job_enqueued", side_effect=lambda job_id: job_id == running):
				self.assertTrue(is_queued_or_running("push::MUG-1"))
		with patch.object(sync, "is_job_enqueued", return_value=False):
			self.assertFalse(is_queued_or_running("push::MUG-1"))


def fail_on_cron():
	raise ValueError("broken")


class TestCronEntryPoints(IntegrationTestCase):
	def test_an_error_is_logged_and_raised_again(self):
		# Frappe keeps no Scheduled Job Log of a Cron job type
		with patch.object(frappe, "log_error") as log_error, self.assertRaises(ValueError):
			logs_its_errors(fail_on_cron)()

		log_error.assert_called_once()
		self.assertIn("fail_on_cron", log_error.call_args.args[0])
		self.assertIn("broken", log_error.call_args.args[1])
		# The scheduler rolls the job back
		self.assertTrue(log_error.call_args.kwargs["defer_insert"])

	def test_a_job_that_works_logs_nothing(self):
		with patch.object(frappe, "log_error") as log_error:
			self.assertEqual(logs_its_errors(lambda: 7)(), 7)
		log_error.assert_not_called()

	def test_every_cron_entry_point_logs_its_errors(self):
		for methods in hooks.scheduler_events["cron"].values():
			for method in methods:
				with self.subTest(method):
					function = frappe.get_attr(method)
					# The wrapper's code, as functools.wraps gives it the wrapped function's name
					self.assertIs(function.__code__, logs_its_errors(fail_on_cron).__code__)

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


class TestTransientErrors(IntegrationTestCase):
	"""
	The errors that say a job can't go on now, which a step of the order sync mustn't take for the Sales
	Order's and flag (run_flagged): Frappe's job runner retries a deadlock and a lock wait timeout
	"""

	TRANSIENT = (
		frappe.QueryDeadlockError("Deadlock found"),
		frappe.QueryTimeoutError("Lock wait timeout exceeded"),
		pymysql.OperationalError(1213, "Deadlock found when trying to get lock"),
		pymysql.OperationalError(1205, "Lock wait timeout exceeded"),
		pymysql.OperationalError(2013, "Lost connection to MySQL server during query"),
		pymysql.OperationalError(2006, "MySQL server has gone away"),
		pymysql.InterfaceError(0, ""),
		LockTimeoutError("woocommerce_order~12"),
		JobTimeoutException("Task exceeded maximum timeout value"),
		frappe.DocumentLockedError("Sales Order is locked"),
	)
	NOT_TRANSIENT = (
		frappe.ValidationError("Item MUG-1 has no price"),
		frappe.LinkValidationError("Could not find Customer"),
		pymysql.IntegrityError(1062, "Duplicate entry"),
		ValueError("broken"),
	)

	def test_what_cant_go_on_now_is_told_from_what_is_wrong(self):
		for error in self.TRANSIENT:
			with self.subTest(error=repr(error)):
				self.assertTrue(is_transient_error(error))
		for error in self.NOT_TRANSIENT:
			with self.subTest(error=repr(error)):
				self.assertFalse(is_transient_error(error))

	def run_flagged(self, error: Exception) -> MagicMock:
		from woocommerce_conduit.tasks.sync_sales_orders import SynchroniseSalesOrder

		sync = SynchroniseSalesOrder()
		sync.sales_order = MagicMock(name="SO-1")
		sync.flag_sync_issue = MagicMock()

		def step():
			raise error

		with patch.object(frappe, "log_error"):
			result = sync.run_flagged(step, "The lines weren't updated: {0}", finance=True)
		self.assertFalse(result)
		return sync.flag_sync_issue

	def test_a_step_that_cant_go_on_now_fails_the_job_unflagged(self):
		for error in self.TRANSIENT:
			with self.subTest(error=repr(error)), self.assertRaises(type(error)):
				self.run_flagged(error)

	def test_a_step_that_fails_for_the_sales_order_is_flagged(self):
		flag = self.run_flagged(frappe.ValidationError("Item MUG-1 has no price"))
		flag.assert_called_once_with("The lines weren't updated: Item MUG-1 has no price", finance=True)
