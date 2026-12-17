"""
The orders that should have a Sales Order and have none. The webhook and the hourly sync each enqueue an order's
sync once, when it changes, and nothing tries again when that sync fails (a Customer that can't be made, a
missing Fiscal Year, a job that is lost): the hourly sync's cursor has moved on by then. So every 15 minutes the
recent orders of the statuses whose row of the Order Status Map ticks Submit are listed, and those without a
Sales Order synced again, and so are the orders back in the shop whose newest Sales Order a status before
cancelled (find_came_back_orders), whose amendment may have failed. A person is told of those whose sync keeps
failing.
"""

from datetime import datetime, timedelta
from urllib.parse import quote

import frappe
from frappe import _
from frappe.desk.doctype.notification_log.notification_log import enqueue_create_notification
from frappe.utils import cint, cstr, escape_html, get_datetime, now_datetime

from woocommerce_conduit.integrations import skip_while_off
from woocommerce_conduit.tasks.deleted_orders import LOOKUP_BATCH_SIZE
from woocommerce_conduit.tasks.sync import (
	NOTIFICATION_TYPE,
	get_notified_users,
	is_queued_or_running,
	logs_its_errors,
)
from woocommerce_conduit.tasks.sync_sales_orders import (
	MAX_ORDERS_PER_SYNC,
	enqueue_sales_order_sync,
	get_order_sync_job_id,
	is_order_sync_paused,
)
from woocommerce_conduit.woocommerce.doctype.woocommerce_order.woocommerce_order import WooCommerceOrder
from woocommerce_conduit.woocommerce.doctype.woocommerce_server_order_status.woocommerce_server_order_status import (
	ACTION_SUBMIT,
	ENDING_ACTIONS,
	is_active_status,
	normalise_status,
)
from woocommerce_conduit.woocommerce.woocommerce_api import (
	get_domain_and_id_from_woocommerce_record_name,
	system_time_to_utc,
	to_wc_datetime,
)

# An order still without a Sales Order this long after a pass first found it without one is one whose sync
# keeps failing: the webhook, the hourly sync and four passes have had their go
NOTIFY_AFTER = timedelta(hours=1)
# Then it is tried about once an hour rather than at every pass, as each failure writes an Error Log. A little
# less than an hour, so a pass that runs a little early doesn't put it off by another 15 minutes.
STUCK_RETRY_INTERVAL = timedelta(minutes=55)
# How often an order back in the shop whose cancelled Sales Order the sync couldn't amend is tried again, after
# the first try of the pass that finds it: its pull flagged it on the Sales Order already, and each failure
# writes an Error Log
CAME_BACK_RETRY_INTERVAL = timedelta(days=1)
# What a pass knows of an order without a Sales Order, by its name
STATE_KEY = "woocommerce_unsynced_order::{}"
MAX_ORDERS_NAMED = 20


# The job of a pass, one at a time
RETRY_JOB_ID = "woocommerce_unsynced_order_retry"
# How long a pass may run: it reads up to MAX_ORDERS_PER_SYNC orders of each shop, 100 a request
RETRY_JOB_TIMEOUT = 1500


@logs_its_errors
def enqueue_unsynced_order_retry() -> None:
	"""
	Scheduler, every 15 minutes: a pass of retry_unsynced_orders on the long queue, as it may read thousands of
	orders, longer than a scheduled job of the default queue may run. A pass still queued or running is left
	to finish.
	"""
	if cint(frappe.db.get_single_value("WooCommerce Settings", "unsynced_order_days")) <= 0:
		return
	if skip_while_off("the retry of unsynced orders"):
		return
	frappe.enqueue(
		retry_unsynced_orders,
		queue="long",
		timeout=RETRY_JOB_TIMEOUT,
		job_id=RETRY_JOB_ID,
		deduplicate=True,
	)


def retry_unsynced_orders() -> None:
	"""
	Background job, every 15 minutes: sync again the orders of each enabled shop that should have a Sales Order
	and have none. A paused shop is left out, as its orders wait for the pause to end (sync_paused_orders), and
	so are the orders whose Sales Order a person deleted (leave_out_imported). A shop that can't be read is
	logged and the others go on.
	"""
	days = cint(frappe.db.get_single_value("WooCommerce Settings", "unsynced_order_days"))
	if days <= 0 or skip_while_off("the retry of unsynced orders"):
		return
	since = now_datetime() - timedelta(days=days)
	for woocommerce_server in frappe.get_all("WooCommerce Server", filters={"enabled": 1}, pluck="name"):
		if is_order_sync_paused(woocommerce_server):
			continue
		try:
			retry_unsynced_orders_of_server(woocommerce_server, since, days)
		except Exception:
			frappe.log_error(
				"WooCommerce Error", f"{frappe.get_traceback()}\n\nWooCommerce Server: {woocommerce_server}"
			)


def get_submit_statuses(woocommerce_server: str) -> list[str]:
	"""
	The WooCommerce statuses whose row of the server's Order Status Map ticks Submit: an order of one of them
	gets a Sales Order
	"""
	server = frappe.get_cached_doc("WooCommerce Server", woocommerce_server)
	return [
		row.woocommerce_status for row in server.sales_order_status_map if ACTION_SUBMIT in row.get_actions()
	]


def get_active_statuses(woocommerce_server: str) -> list[str]:
	"""
	The WooCommerce statuses of an order that is going on (is_active_status), which bring back an order whose
	Sales Order a status before cancelled (came_back)
	"""
	server = frappe.get_cached_doc("WooCommerce Server", woocommerce_server)
	return [row.woocommerce_status for row in server.sales_order_status_map if is_active_status(row)]


def retry_unsynced_orders_of_server(woocommerce_server: str, since: datetime, days: int) -> None:
	"""
	Sync again the orders of the shop modified after `since`, of ERPNext's clock, that have a status of a Sales
	Order and no Sales Order, and those in an active status whose newest Sales Order is cancelled by the one its
	order had before (find_came_back_orders): the sync amends it, and a failed amendment is flagged on the
	cancelled one, which only a sync tries again. An order whose sync is queued or running is left to it.
	"""
	# A map that makes no Sales Orders has none to amend either
	submit_statuses = get_submit_statuses(woocommerce_server)
	if not submit_statuses:
		forget_orders_not_listed(woocommerce_server, set())
		return
	statuses = list(dict.fromkeys([*submit_statuses, *get_active_statuses(woocommerce_server)]))
	records = WooCommerceOrder.get_list_of_records(
		{
			"doctype": "WooCommerce Order",
			"filters": [
				["WooCommerce Order", "date_modified_gmt", ">", to_wc_datetime(system_time_to_utc(since))],
				["WooCommerce Order", "status", "in", statuses],
			],
			"fields": ["name", "number", "status"],
			"page_length": MAX_ORDERS_PER_SYNC,
			"servers": [woocommerce_server],
			"strict": True,
		}
	)
	if not records:
		forget_orders_not_listed(woocommerce_server, set())
		return

	# Imported here, as the import imports the order sync, and the order sync this module
	from woocommerce_conduit.tasks.order_import import leave_out_imported

	# A cancelled Sales Order counts: the sync knows what to do with its order (find_sales_order). So does one a
	# person deleted, which stays deleted. An active status that makes no Sales Order (completed) is left to an
	# import.
	submitting = [
		record["name"] for record in records if normalise_status(record.get("status")) in submit_statuses
	]
	missing = set(leave_out_imported(woocommerce_server, submitting))
	came_back = find_came_back_orders(
		woocommerce_server, [record["name"] for record in records if record["name"] not in missing]
	)
	to_retry = missing | came_back
	stuck, stuck_back = [], []
	for record in records:
		name = record["name"]
		if name in to_retry and retry_order(name, days, came_back=name in came_back):
			(stuck_back if name in came_back else stuck).append(record)
	# A listing cut off at its limit may have left out orders that still fail
	if len(records) < MAX_ORDERS_PER_SYNC:
		forget_orders_not_listed(woocommerce_server, to_retry)
	if stuck:
		send_unsynced_orders_notification(woocommerce_server, stuck)
	if stuck_back:
		send_unsynced_orders_notification(woocommerce_server, stuck_back, came_back=True)


def find_came_back_orders(woocommerce_server: str, names: list[str]) -> set[str]:
	"""
	Those of these orders of the shop, listed in an active status, whose newest Sales Order is cancelled and
	last saw a status that cancels or closes (came_back): the sync amends it, and its amendment may have failed.
	One a person cancelled while the shop went on with the order saw an active status, and is left alone.
	"""
	ids = {cstr(get_domain_and_id_from_woocommerce_record_name(name)[1]): name for name in names}
	if not ids:
		return set()
	server = frappe.get_cached_doc("WooCommerce Server", woocommerce_server)
	newest = {}
	for start in range(0, len(ids), LOOKUP_BATCH_SIZE):
		for row in frappe.get_all(
			"Sales Order",
			filters={
				"woocommerce_server": woocommerce_server,
				"woocommerce_id": ["in", list(ids)[start : start + LOOKUP_BATCH_SIZE]],
			},
			fields=["woocommerce_id", "docstatus", "woocommerce_status", "creation"],
			order_by="creation desc",
		):
			# As find_sales_order: the newest that isn't cancelled, else the newest cancelled one
			current = newest.get(row.woocommerce_id)
			if current is None or (current.docstatus == 2 and row.docstatus < 2):
				newest[row.woocommerce_id] = row
	came_back = set()
	for woocommerce_id, row in newest.items():
		if row.docstatus != 2:
			continue
		status_row = server.get_order_status_row(row.woocommerce_status)
		if status_row and status_row.get_actions() & ENDING_ACTIONS:
			came_back.add(ids[woocommerce_id])
	return came_back


def forget_orders_not_listed(woocommerce_server: str, listed: set[str]) -> None:
	"""
	Drop what the passes know of the shop's orders that this pass didn't find without a Sales Order: those that
	have one now, and those the shop has given a status that makes none (cancelled, failed, in the trash) or that
	are older than the window. Nothing tries them any more, so they aren't failing, and the cards that read the
	passes' state (prestige_garden's "Orders Failing to Sync") no longer count them.
	"""
	prefix = STATE_KEY.format("")
	shop_prefix = STATE_KEY.format(f"{woocommerce_server}~")
	forgotten = []
	for key in frappe.cache.get_keys(shop_prefix):
		name = frappe.safe_decode(key).split("|", 1)[-1][len(prefix) :]
		if name not in listed:
			forgotten.append(STATE_KEY.format(name))
	if forgotten:
		frappe.cache.delete_value(forgotten)


def retry_order(woocommerce_order_name: str, days: int, came_back: bool = False) -> bool:
	"""
	Enqueue the sync of an order without a Sales Order, unless its sync is queued or running already. Once it has
	been without one for NOTIFY_AFTER, it is tried about once an hour. One back in the shop whose cancelled Sales
	Order the sync couldn't amend (`came_back`, find_came_back_orders) is tried when a pass first finds it, then
	once in CAME_BACK_RETRY_INTERVAL. Returns whether a person is to be told of it now: once, the first time it
	is found without one after NOTIFY_AFTER.

	What a pass knows of the order is kept in the cache while the passes find it without a Sales Order
	(forget_orders_not_listed), and at most for as long as it can be listed. If the cache is lost, the order is
	counted from the next pass again, and a person may be told of it twice.
	"""
	if is_queued_or_running(get_order_sync_job_id(woocommerce_order_name)):
		return False

	now = now_datetime()
	key = STATE_KEY.format(woocommerce_order_name)
	state = frappe.cache.get_value(key, expires=True) or {"first_missed": now}
	stuck = now - get_datetime(state["first_missed"]) >= NOTIFY_AFTER
	notify = stuck and not state.get("notified")
	if notify:
		state["notified"] = True

	tried = state.get("tried")
	if came_back:
		wait = tried and now - get_datetime(tried) < CAME_BACK_RETRY_INTERVAL
	else:
		wait = stuck and tried and now - get_datetime(tried) < STUCK_RETRY_INTERVAL
	if not wait:
		enqueue_sales_order_sync(woocommerce_order_name=woocommerce_order_name)
		state["tried"] = now

	frappe.cache.set_value(key, state, expires_in_sec=int(timedelta(days=days + 1).total_seconds()))
	return notify


def send_unsynced_orders_notification(
	woocommerce_server: str, records: list[dict], came_back: bool = False
) -> None:
	"""
	A notification in the desk's bell, without an email, naming the orders whose sync keeps failing. It leads to
	the order, whose form syncs it and shows the error, or to the shop's orders when there are several. Those
	`came_back` are back in the shop, and their Sales Order is cancelled, which the sync couldn't amend.
	"""
	numbers = [
		cstr(record.get("number") or get_domain_and_id_from_woocommerce_record_name(record["name"])[1])
		for record in records
	]
	named = ", ".join(f"#{escape_html(number)}" for number in numbers[:MAX_ORDERS_NAMED])
	if len(numbers) > MAX_ORDERS_NAMED:
		named += " " + _("and {0} more").format(len(numbers) - MAX_ORDERS_NAMED)
	if len(records) == 1:
		link = f"/app/woocommerce-order/{quote(records[0]['name'])}"
	else:
		link = f"/app/woocommerce-order?woocommerce_server={quote(woocommerce_server)}"
	enqueue_create_notification(
		get_notified_users(),
		{
			"type": NOTIFICATION_TYPE,
			"document_type": "WooCommerce Server",
			"document_name": woocommerce_server,
			"link": link,
			**get_notice_text(woocommerce_server, named, came_back),
		},
	)


def get_notice_text(woocommerce_server: str, named: str, came_back: bool) -> dict:
	"""
	The subject and text of send_unsynced_orders_notification
	"""
	if came_back:
		return {
			"subject": _("Orders of {0} back in the shop, whose Sales Order is cancelled: {1}").format(
				escape_html(woocommerce_server), named
			),
			"email_content": _(
				"They are going on in the shop again, but the sync couldn't amend their cancelled Sales Order,"
				" which is flagged with why. The sync tries again once a day, and Sync with Sales Order on the"
				" WooCommerce Order tries it at once."
			),
		}
	return {
		"subject": _("Orders of {0} without a Sales Order: {1}").format(
			escape_html(woocommerce_server), named
		),
		"email_content": _(
			"Their status makes a Sales Order, but their sync keeps failing. The Error Log says why. The sync"
			" tries them again every hour, and Create Sales Order on a WooCommerce Order tries it at once."
		),
	}
