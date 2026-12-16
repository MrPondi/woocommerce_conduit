"""
The status pushes that are owed. A person's change that gives a Sales Order a status the map pushes marks it
(woocommerce_status_push_due, by order_status.enqueue_status_push_from_hook), and the push clears it once it is
done, or the shop gave the order another status, which wins. Every 10 minutes the Sales Orders still marked are
pushed again:

- a push that failed (the shop down, a timeout) or was lost (a job dropped, a worker stopped),
- the cancel of a Sales Order that has stayed cancelled for CANCELLED_PUSH_DELAY, without an amendment, which
  the hook leaves for this pass.

Only the database is read for them: the shop is called by the push job, and only for a Sales Order that has a
status to push. A push that waits while it can't be tried (integrations off, the shop's order sync paused or
its status push off) is kept, and its clock (woocommerce_status_push_due_since) starts again once it can be. A
push still failing STATUS_PUSH_DAYS after that is flagged on its Sales Order for a person.
"""

from datetime import datetime, timedelta

import frappe
from frappe import _
from frappe.utils import get_datetime, now_datetime

from woocommerce_conduit.integrations import skip_while_off
from woocommerce_conduit.tasks.order_status import (
	CANCELLED_PUSH_DELAY,
	clear_status_push_due,
	enqueue_status_push,
	flag_sales_order_issue,
	get_owed_status,
	get_status_push_job_id,
	get_status_to_push,
	pushes_statuses,
)
from woocommerce_conduit.tasks.sync import is_queued_or_running, logs_its_errors
from woocommerce_conduit.tasks.sync_sales_orders import has_replacement, is_order_sync_paused

# How long a push is tried, from when it could first be. The shop may have moved on by then.
STATUS_PUSH_DAYS = 7
# A push this pass enqueued is tried again about once an hour rather than at every pass, as each failure writes
# an Error Log. A little less than an hour, so a pass that runs a little early doesn't put it off.
RETRY_INTERVAL = timedelta(minutes=55)
# When this pass last enqueued the push of a Sales Order, by its name
TRIED_KEY = "woocommerce_status_push_tried::{}"


@logs_its_errors
def push_due_statuses() -> None:
	"""
	Scheduler, every 10 minutes: push the statuses still owed (see the module)
	"""
	live = not skip_while_off("the retry of status pushes")
	now = now_datetime()
	for sales_order in frappe.get_all(
		"Sales Order",
		filters={"woocommerce_status_push_due": 1, "docstatus": ("in", (1, 2))},
		fields=[
			"name",
			"docstatus",
			"status",
			"amended_from",
			"woocommerce_server",
			"woocommerce_id",
			"woocommerce_status",
			"woocommerce_status_push_due",
			"woocommerce_status_push_due_since",
		],
		order_by="woocommerce_status_push_due_since asc",
	):
		retry_status_push(sales_order, live, now)


def retry_status_push(sales_order: frappe._dict, live: bool, now: datetime) -> None:
	"""
	Enqueue the push of a Sales Order's status, unless its push is queued or running, or this pass enqueued
	one less than RETRY_INTERVAL ago. In order:

	- One with nothing to push any more, or whose cancel isn't its order's, is noted as owing nothing, without
	  calling the shop.
	- One that can't be tried now (`live` off, its shop paused or not pushing statuses) waits, and its clock
	  with it.
	- One tried for STATUS_PUSH_DAYS is given up, and a cancel waits CANCELLED_PUSH_DELAY for an amendment.
	"""
	if (sales_order.docstatus == 2 and has_replacement(sales_order)) or not get_owed_status(sales_order):
		clear_status_push_due(sales_order)
		return

	server = sales_order.woocommerce_server
	since = sales_order.woocommerce_status_push_due_since
	# Its jobs would end at once. It is pushed once it can be, and tried for as long from then.
	if not (live and pushes_statuses(server) and not is_order_sync_paused(server)) or not since:
		wait_for_status_push(sales_order.name, now)
		return

	if is_queued_or_running(get_status_push_job_id(sales_order.name)):
		return
	since = get_datetime(since)
	if since < now - timedelta(days=STATUS_PUSH_DAYS):
		give_up_status_push(sales_order.name)
		return
	# Cancelled to be amended, maybe
	if sales_order.docstatus == 2 and since > now - CANCELLED_PUSH_DELAY:
		return

	key = TRIED_KEY.format(sales_order.name)
	if frappe.cache.get_value(key, expires=True):
		return
	frappe.cache.set_value(key, str(now), expires_in_sec=int(RETRY_INTERVAL.total_seconds()))
	enqueue_status_push(sales_order.name)


def wait_for_status_push(sales_order_name: str, now: datetime) -> None:
	"""
	Start the clock of a push again, as it can't be tried now: how long it is tried and how long a cancel
	waits count from when it can be
	"""
	frappe.db.set_value(
		"Sales Order",
		{"name": sales_order_name, "woocommerce_status_push_due": 1},
		"woocommerce_status_push_due_since",
		now,
		update_modified=False,
	)


def give_up_status_push(sales_order_name: str) -> None:
	"""
	Stop trying the push of a Sales Order owed for STATUS_PUSH_DAYS, and flag it for a person, who sets the
	order's status in the shop if it is still right
	"""
	sales_order = frappe.get_doc("Sales Order", sales_order_name)
	if status := get_status_to_push(sales_order):
		# The flag must not push it again
		sales_order.flags.created_by_sync = True
		flag_sales_order_issue(
			sales_order,
			_("Its status could not be pushed to WooCommerce as {0} within {1} days").format(
				status, STATUS_PUSH_DAYS
			),
			# The shop's status, which the invoice doesn't take
			finance=False,
		)
	clear_status_push_due(sales_order)
