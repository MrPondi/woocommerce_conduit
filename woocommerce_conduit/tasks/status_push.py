"""
The status pushes that are owed. A person's change that gives a Sales Order a status the map pushes marks it
(woocommerce_status_push_due, by order_status.enqueue_status_push_from_hook), and the push clears it once it is
done, or the shop gave the order another status, which wins. Every 10 minutes the Sales Orders still marked are
pushed again:

- a push that failed (the shop down, a timeout) or was lost (a job dropped, a worker stopped),
- the cancel of a Sales Order that has stayed cancelled for CANCELLED_PUSH_DELAY, without an amendment, which
  the hook leaves for this pass.

Only the database is read for them: the shop is called by the push job, and only for a Sales Order that has a
status to push. A push still failing after STATUS_PUSH_DAYS is flagged on its Sales Order for a person.
"""

from datetime import datetime, timedelta

import frappe
from frappe import _
from frappe.utils import get_datetime, now_datetime
from frappe.utils.background_jobs import is_job_enqueued

from woocommerce_conduit.integrations import skip_while_off
from woocommerce_conduit.tasks.order_status import (
	CANCELLED_PUSH_DELAY,
	clear_status_push_due,
	enqueue_status_push,
	flag_sales_order_issue,
	get_status_push_job_id,
	get_status_to_push,
)
from woocommerce_conduit.tasks.sync_sales_orders import has_replacement, is_order_sync_paused

# How long after its last change in ERPNext a Sales Order's push is tried. The shop may have moved on by then.
STATUS_PUSH_DAYS = 7
# A push this pass enqueued is tried again about once an hour rather than at every pass, as each failure writes
# an Error Log. A little less than an hour, so a pass that runs a little early doesn't put it off.
RETRY_INTERVAL = timedelta(minutes=55)
# When this pass last enqueued the push of a Sales Order, by its name
TRIED_KEY = "woocommerce_status_push_tried::{}"


def push_due_statuses() -> None:
	"""
	Scheduler, every 10 minutes: push the statuses still owed (see the module)
	"""
	if skip_while_off("the retry of status pushes"):
		return
	now = now_datetime()
	for row in frappe.get_all(
		"Sales Order",
		filters={"woocommerce_status_push_due": 1, "docstatus": ("in", (1, 2))},
		fields=["name", "docstatus", "modified"],
		order_by="modified asc",
	):
		modified = get_datetime(row.modified)
		if modified < now - timedelta(days=STATUS_PUSH_DAYS):
			give_up_status_push(row.name)
		# Cancelled to be amended, maybe
		elif row.docstatus == 2 and modified > now - CANCELLED_PUSH_DELAY:
			continue
		else:
			retry_status_push(row.name, now)


def retry_status_push(sales_order_name: str, now: datetime) -> None:
	"""
	Enqueue the push of a Sales Order's status, unless its push is queued or running, or this pass enqueued
	one less than RETRY_INTERVAL ago. A Sales Order with nothing to push any more, or whose cancel isn't its
	order's, is noted as owing nothing, without calling the shop.
	"""
	if is_job_enqueued(get_status_push_job_id(sales_order_name)):
		return
	key = TRIED_KEY.format(sales_order_name)
	if frappe.cache.get_value(key, expires=True):
		return

	sales_order = frappe.get_doc("Sales Order", sales_order_name)
	# Its jobs would end at once. It is pushed once the pause ends, while the push is still tried.
	if is_order_sync_paused(sales_order.woocommerce_server):
		return
	if not get_status_to_push(sales_order) or (sales_order.docstatus == 2 and has_replacement(sales_order)):
		clear_status_push_due(sales_order)
		return

	frappe.cache.set_value(key, str(now), expires_in_sec=int(RETRY_INTERVAL.total_seconds()))
	enqueue_status_push(sales_order_name)


def give_up_status_push(sales_order_name: str) -> None:
	"""
	Stop trying the push of a Sales Order changed STATUS_PUSH_DAYS ago, and flag it for a person, who sets
	the order's status in the shop if it is still right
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
		)
	clear_status_push_due(sales_order)
