import functools
import html
import re
from contextlib import contextmanager

import frappe
import pymysql
from erpnext.stock.get_item_details import get_conversion_factor
from frappe import _, _dict
from frappe.desk.doctype.notification_log.notification_log import enqueue_create_notification
from frappe.utils import flt
from frappe.utils.background_jobs import get_job_status, is_job_enqueued
from frappe.utils.file_lock import LockTimeoutError
from frappe.utils.user import get_users_with_role
from rq.job import JobStatus
from rq.timeouts import JobTimeoutException

# MariaDB's client errors of a connection that is gone: the server went away, or the connection was lost
LOST_CONNECTION_ERRORS = (2006, 2013)

# An HTML entity, as WordPress writes them: always with its semicolon
HTML_ENTITY = re.compile(r"&(?:#\d+|#[xX][0-9a-fA-F]+|[A-Za-z][A-Za-z0-9]*);")
# The Stock Settings with which ERPNext writes the rate of a line into the Price List of its document
ITEM_PRICE_WRITES = ("auto_insert_price_list_rate_if_missing", "update_existing_price_list_rate")
# The type of the syncs' notifications: shown in the desk's bell and sent by no email (Frappe's
# notification_skip_email_types), also to its own actor
NOTIFICATION_TYPE = "Alert"
# The most documents a notification names, the rest are counted
MAX_NAMED = 20
# Documents are looked up by this many ids or names at a time
LOOKUP_BATCH_SIZE = 1000


@contextmanager
def without_item_price_writes():
	"""
	Keep ERPNext from writing Item Prices meanwhile. With Stock Settings' Auto insert Item Price if missing,
	which the setup wizard ticks, a line whose Item has no price in its document's Price List adds one at the
	line's rate, and with Update existing Price List Rate the line's rate replaces the price. A synced line's
	rate is what the customer paid, after a sale or coupon, and its Price List is the shop's, so the price
	sync would send it to the shop as the regular price.

	ERPNext reads both from the cached Stock Settings (`insert_item_price`, `get_price_list_rate`). That is the
	request's or job's own copy, in frappe.local.cache, which Frappe pickled to Redis when it cached it and
	never writes back. So they are unticked on that copy, for this request or job alone, and ticked again
	after. Anything that drops the copy meanwhile (a save of Stock Settings, frappe.clear_cache,
	frappe.set_user) brings the site's values back. The copy is never saved.
	"""
	settings = frappe.get_cached_doc("Stock Settings")
	ticked = {fieldname: settings.get(fieldname) for fieldname in ITEM_PRICE_WRITES}
	settings.update(dict.fromkeys(ITEM_PRICE_WRITES, 0))
	try:
		yield
	finally:
		settings.update(ticked)


def item_price_updates_ticked() -> bool:
	"""
	Whether ERPNext writes the rate of a selling line over the Item's price in its document's Price List:
	Stock Settings' Update existing Price List Rate, which only works with Auto insert Item Price if missing
	(`insert_item_price`). Read from the database, as the cached copy is unticked while the sync holds an
	order's lock (`without_item_price_writes`).
	"""
	return all(frappe.db.get_single_value("Stock Settings", fieldname) for fieldname in ITEM_PRICE_WRITES)


def get_price_update_warning() -> str:
	"""
	What Update existing Price List Rate does to a shop's prices, for the WooCommerce Server form and the Stock
	Settings save
	"""
	return _(
		"Stock Settings' Update existing Price List Rate is ticked. The invoices, deliveries and returns people"
		" make from a shop's Sales Orders carry the shop's Price List, so each of their lines writes its rate"
		" over the Item's price there: what the customer paid, after a sale or coupon, or with Update Price"
		" List based on Price List Rate, the price at the time of the order. The price push then sends it to"
		" the shop as the regular price. Untick it in Stock Settings, unless every price in the shop's Price"
		" List should follow the last sale."
	)


def warn_of_price_updates(doc, method=None):
	"""
	Stock Settings validate: warn when Update existing Price List Rate starts taking effect while a shop's
	prices are pushed from its Price List (see get_price_update_warning). ERPNext writes nothing with it
	unless Auto insert Item Price if missing is ticked too, so ticking either one may start it.
	"""
	if not all(doc.get(fieldname) for fieldname in ITEM_PRICE_WRITES):
		return
	if not doc.is_new() and not any(doc.has_value_changed(fieldname) for fieldname in ITEM_PRICE_WRITES):
		return
	if not frappe.get_all("WooCommerce Server", filters={"enabled": 1, "enable_price_list_sync": 1}, limit=1):
		return
	frappe.msgprint(get_price_update_warning(), title=_("WooCommerce prices"), indicator="orange")


def unescape_text(value):
	"""
	Text as WordPress keeps it, HTML-escaped (`Sleeves &amp; Toploader`), as plain text. Only entities with
	their semicolon are decoded: html.unescape alone would also read the `&reg` of a plain `Smith&regular`.
	Anything but a string is returned as it is.
	"""
	if not isinstance(value, str) or "&" not in value:
		return value
	return HTML_ENTITY.sub(lambda match: html.unescape(match[0]), value)


def get_sales_units(item_codes) -> dict[str, _dict]:
	"""
	The Items among these that sell in another unit than they are stocked in: their Sales UOM (`uom`), their
	`stock_uom`, and how many Stock UOMs one Sales UOM holds (`factor`). The factor is ERPNext's own
	conversion: the UOMs of the Item or its template, else the UOM Conversion Factors.
	"""
	if not item_codes:
		return {}
	units = {}
	for item in frappe.get_all(
		"Item", filters={"name": ["in", list(item_codes)]}, fields=["name", "stock_uom", "sales_uom"]
	):
		if not item.sales_uom or item.sales_uom == item.stock_uom:
			continue
		factor = flt(get_conversion_factor(item.name, item.sales_uom).get("conversion_factor"))
		if factor > 0:
			units[item.name] = _dict(uom=item.sales_uom, stock_uom=item.stock_uom, factor=factor)
	return units


def get_job_ids(job_id: str) -> tuple[str, str]:
	"""
	The ids a job of `job_id` runs under (enqueue_unless_queued): its own, and that of the one queued behind it
	while it runs
	"""
	return job_id, f"{job_id}::next"


def is_transient_error(error: BaseException) -> bool:
	"""
	Whether an error says nothing of the document a step works on, but that the job can't go on now: a deadlock,
	which MariaDB answers by rolling the whole transaction back, a lock wait that timed out, a file lock or a
	document lock held by another process, a job out of time, or a lost connection. A step that catches its
	errors to flag or log them and carry on re-raises these, so the job fails with nothing half-written: Frappe's
	job runner runs it again after a deadlock or a lock wait timeout.
	"""
	if isinstance(
		error,
		(
			frappe.QueryDeadlockError,
			frappe.QueryTimeoutError,
			frappe.DocumentLockedError,
			frappe.RetryBackgroundJobError,
			LockTimeoutError,
			JobTimeoutException,
			pymysql.InterfaceError,
		),
	):
		return True
	if isinstance(error, pymysql.MySQLError):
		return (
			frappe.db.is_deadlocked(error)
			or frappe.db.is_timedout(error)
			or (bool(error.args) and error.args[0] in LOST_CONNECTION_ERRORS)
		)
	return False


def enqueue_unless_queued(method: str, job_id: str, **kwargs):
	"""
	Enqueue a job, unless one is still waiting in the queue: that one reads the values when it runs. A job that
	has started may have read them already, so it doesn't count, unlike with Frappe's `deduplicate`: the next
	job is queued behind it under the other of its two ids (get_job_ids), whichever isn't running. So one job of
	an id runs and at most one waits, however many changes come meanwhile, and the next change after a job
	started always gets one. Only when both ids run at once (two workers, one waiting for the other's lock) is
	another queued without an id.
	"""
	statuses = {job: get_job_status(job) for job in get_job_ids(job_id)}
	if JobStatus.QUEUED in statuses.values():
		return
	free = [job for job, status in statuses.items() if status != JobStatus.STARTED]
	if free:
		frappe.enqueue(method, job_id=free[0], deduplicate=True, **kwargs)
	else:
		frappe.enqueue(method, **kwargs)


def is_queued_or_running(job_id: str) -> bool:
	"""
	Whether a job enqueued through enqueue_unless_queued under `job_id` waits in the queue or runs, under
	either of its ids
	"""
	return any(is_job_enqueued(job) for job in get_job_ids(job_id))


def logs_its_errors(function):
	"""
	For an entry point the scheduler runs on a cron: Frappe keeps no Scheduled Job Log of a Cron job type, so an
	error it raises would be written nowhere. It goes to the Error Log, deferred, as the scheduler rolls the
	job's transaction back, and is raised again.
	"""

	@functools.wraps(function)
	def wrapper(*args, **kwargs):
		try:
			return function(*args, **kwargs)
		except Exception:
			frappe.log_error(
				f"WooCommerce Error: {function.__name__}", frappe.get_traceback(), defer_insert=True
			)
			raise

	return wrapper


def enqueue_after_commit_unless_queued(method: str, job_id: str, **kwargs):
	"""
	enqueue_unless_queued once the transaction is committed. A job that is still waiting then starts after
	the commit, so it reads what this transaction wrote.
	"""
	frappe.db.after_commit.add(lambda: enqueue_unless_queued(method, job_id, **kwargs))


def get_notified_users() -> list[str]:
	"""
	The emails of the enabled System Managers, who are told of what waits for a person, Administrator among
	them: on a site one person set up it is the only one. Frappe finds the users of a notification by their
	email.
	"""
	users = ["Administrator", *get_users_with_role("System Manager")]
	return frappe.get_all("User", filters={"name": ["in", users], "enabled": 1}, pluck="email")


def name_and_count(names: list[str], limit: int = MAX_NAMED) -> str:
	"""
	The first `limit` of these names, and how many more there are
	"""
	named = ", ".join(names[:limit])
	if len(names) > limit:
		named += " " + _("and {0} more").format(len(names) - limit)
	return named


def notify_system_managers(woocommerce_server: str, link: str, subject: str, email_content: str) -> None:
	"""
	A notification about a shop in the desk's bell, without an email, that leads to `link`. The subject is HTML.
	"""
	enqueue_create_notification(
		get_notified_users(),
		{
			"type": NOTIFICATION_TYPE,
			"document_type": "WooCommerce Server",
			"document_name": woocommerce_server,
			"link": link,
			"subject": subject,
			"email_content": email_content,
		},
	)
