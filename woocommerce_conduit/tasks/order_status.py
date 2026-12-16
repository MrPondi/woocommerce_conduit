from datetime import timedelta
from typing import TYPE_CHECKING

import frappe
from frappe import _
from frappe.utils import cstr, flt, now

from woocommerce_conduit.integrations import skip_while_off
from woocommerce_conduit.tasks.sync import enqueue_after_commit_unless_queued, enqueue_unless_queued
from woocommerce_conduit.woocommerce.doctype.woocommerce_server_order_status.woocommerce_server_order_status import (
	ACTION_CANCEL,
	ACTION_CLOSE,
	ACTION_HOLD,
	ACTION_SKIP,
	DEFAULT_STATUSES,
	ENDING_ACTIONS,
	HELD_STATUS,
	TRASH_STATUS,
	normalise_status,
)

if TYPE_CHECKING:
	from woocommerce_conduit.tasks.sync_sales_orders import SyncedOrder
	from woocommerce_conduit.woocommerce.doctype.woocommerce_order.woocommerce_order import WooCommerceOrder

# The job that pushes the status of a Sales Order, by name, as the sync imports this module
STATUS_PUSH_METHOD = "woocommerce_conduit.tasks.sync_sales_orders.push_order_status"
# How long a Sales Order stays cancelled before its cancel is pushed. A person cancels a Sales Order to amend it
# as often as for good, and a cancelled order in the shop restocks its goods and tells the customer, so the
# push waits for an amendment that may come (status_push.push_due_statuses).
CANCELLED_PUSH_DELAY = timedelta(minutes=30)


@frappe.whitelist(methods=["POST"])
def mark_sync_issue_checked(sales_order: str) -> dict:
	"""
	Mark the WooCommerce sync issue flagged on a Sales Order as dealt with, from its form, keeping who did it
	and when. The flag stays, to read, but the counts of flagged Sales Orders leave it out until the sync
	flags something new (flag_sync_issue), which clears the mark.
	"""
	doc = frappe.get_doc("Sales Order", sales_order)
	doc.check_permission("write")
	if not doc.woocommerce_sync_issue:
		frappe.throw(_("Sales Order {0} has no WooCommerce sync issue").format(sales_order))

	if not doc.woocommerce_sync_issue_checked_on:
		# Modified, so a form opened before can't save the flag back unmarked
		doc.db_set(
			{
				"woocommerce_sync_issue_checked_by": frappe.session.user,
				"woocommerce_sync_issue_checked_on": now(),
			}
		)
		doc.add_comment("Info", _("Marked the WooCommerce sync issue as dealt with"))
	return {
		"woocommerce_sync_issue_checked_by": doc.woocommerce_sync_issue_checked_by,
		"woocommerce_sync_issue_checked_on": doc.woocommerce_sync_issue_checked_on,
	}


def get_order_invoices(sales_order: str) -> list:
	"""
	The Sales Invoices that bill a Sales Order, as ERPNext links their items to it: drafts included and
	cancelled ones not, the newest first. People make them, and an Order Import, never the sync.
	"""
	return frappe.get_all(
		"Sales Invoice",
		filters=[["Sales Invoice Item", "sales_order", "=", sales_order], ["docstatus", "<", 2]],
		fields=["name", "docstatus", "is_return", "outstanding_amount", "grand_total", "rounded_total"],
		order_by="creation desc",
		distinct=True,
	)


def get_order_payment_entries(sales_order: str, invoices: list[str]) -> list[str]:
	"""
	The Payment Entries that pay a Sales Order or one of its invoices: drafts included and cancelled ones not
	"""
	references = [("Sales Order", [sales_order])]
	if invoices:
		references.append(("Sales Invoice", invoices))

	payment_entries = set()
	for reference_doctype, reference_names in references:
		payment_entries.update(
			frappe.get_all(
				"Payment Entry Reference",
				filters={
					"parenttype": "Payment Entry",
					"reference_doctype": reference_doctype,
					"reference_name": ["in", reference_names],
					"docstatus": ["<", 2],
				},
				pluck="parent",
			)
		)
	return sorted(payment_entries)


def get_statuses_to_sync() -> list[str]:
	"""
	The WooCommerce statuses that do something in ERPNext on at least one enabled server. Orders with
	another status are only fetched when they are asked for by name.
	"""
	statuses = set()
	for server_name in frappe.get_all("WooCommerce Server", filters={"enabled": 1}, pluck="name"):
		server = frappe.get_cached_doc("WooCommerce Server", server_name)
		statuses.update(
			row.woocommerce_status
			for row in server.sales_order_status_map
			if ACTION_SKIP not in row.get_actions()
		)
	return sorted(
		statuses or {slug for slug, _label, actions, _push in DEFAULT_STATUSES if ACTION_SKIP not in actions}
	)


def get_status_to_push(sales_order) -> str | None:
	"""
	The WooCommerce status to set for the status the Sales Order has now. None when the server doesn't push
	status changes, doesn't map this status, or the WooCommerce Order has that status already, or is on hold:
	a person's stop, which only the shop lifts (HELD_STATUS).
	"""
	if not (sales_order.woocommerce_server and sales_order.woocommerce_id):
		return None
	# A status would take the order out of the trash, and one that was deleted has nothing to take it. One on
	# hold waits for a person in the shop.
	if normalise_status(sales_order.woocommerce_status) in (TRASH_STATUS, HELD_STATUS):
		return None

	server = frappe.get_cached_doc("WooCommerce Server", sales_order.woocommerce_server)
	if not (server.enabled and server.enabled_order_status):
		return None

	row = server.get_push_row(sales_order.status)
	if not row or row.woocommerce_status == normalise_status(sales_order.woocommerce_status):
		return None
	return row.woocommerce_status


def enqueue_status_push_from_hook(doc, method=None):
	"""
	Intended to be triggered by the on_change of a Sales Order. That includes the status changes that
	ERPNext makes itself when a Delivery Note or Sales Invoice is submitted.

	The push is owed until it is done (woocommerce_status_push_due), so status_push.push_due_statuses tries
	again a push that failed or was lost. A cancelled Sales Order's waits there (CANCELLED_PUSH_DELAY), as it
	may be amended.
	"""
	if frappe.in_test or doc.docstatus == 0 or doc.flags.get("created_by_sync"):
		return
	# An Order Import's documents change the status of a Sales Order on ERPNext's own copy of it, without the
	# flag, and the shop's old orders mustn't be changed by them
	if frappe.flags.get("woocommerce_order_import"):
		return
	if not get_status_to_push(doc) or skip_while_off("the status push"):
		return

	mark_status_push_due(doc)
	if doc.docstatus == 2:
		return
	enqueue_status_push(doc.name, after_commit=True)


def get_status_push_job_id(sales_order_name: str) -> str:
	"""
	The id of the job that pushes the status of a Sales Order
	"""
	return f"woocommerce_order_status::{sales_order_name}"


def enqueue_status_push(sales_order_name: str, after_commit: bool = False) -> None:
	"""
	Push the status of a Sales Order in the background, unless a push of it is still waiting in the queue,
	which reads the status when it runs. One that has started may have read the status before it changed, so
	another is queued then (enqueue_unless_queued). `after_commit` waits for the transaction that changed it.
	"""
	enqueue = enqueue_after_commit_unless_queued if after_commit else enqueue_unless_queued
	enqueue(
		STATUS_PUSH_METHOD,
		get_status_push_job_id(sales_order_name),
		queue="long",
		timeout=300,
		sales_order_name=sales_order_name,
	)


def mark_status_push_due(sales_order) -> None:
	"""
	Note that the status of the Sales Order is to be pushed. Written without the Sales Order's hooks, as its
	on_change hook writes it, and without changing its modified, which says when it was cancelled
	(CANCELLED_PUSH_DELAY) and how long the push is tried (status_push.STATUS_PUSH_DAYS).
	"""
	frappe.db.set_value(
		"Sales Order", sales_order.name, "woocommerce_status_push_due", 1, update_modified=False
	)
	sales_order.woocommerce_status_push_due = 1


def clear_status_push_due(sales_order) -> None:
	"""
	Note that nothing is owed for the status the Sales Order had when it was read: it was pushed, or the shop
	gave the order another status, which wins, or there is nothing to push. Cleared only while the Sales Order
	still has that status, as a person may have given it another meanwhile, whose push is queued behind this
	one: that stays owed. Written as mark_status_push_due writes it, and only when the Sales Order was read with
	it: one marked since is cleared by the next pass (status_push.push_due_statuses) when there is nothing to push.
	"""
	if getattr(sales_order, "woocommerce_status_push_due", 0) != 1:
		return
	frappe.db.set_value(
		"Sales Order",
		{"name": sales_order.name, "docstatus": sales_order.docstatus, "status": sales_order.status},
		"woocommerce_status_push_due",
		0,
		update_modified=False,
	)
	sales_order.woocommerce_status_push_due = 0


def reset_status_push_due(doc, method=None) -> None:
	"""
	Intended to be triggered by the before_insert of a Sales Order. An amendment copies every field of the
	Sales Order it amends, no-copy ones included, and owes none of its pushes.
	"""
	doc.woocommerce_status_push_due = 0


def flag_sales_order_issue(sales_order, message: str) -> None:
	"""
	Add an issue to those flagged on a Sales Order before, so a later step doesn't hide one a person still has
	to look at. A new one clears the mark of a person who dealt with the flag (mark_sync_issue_checked), as they
	haven't seen it; one flagged already keeps it.
	"""
	flagged = cstr(sales_order.woocommerce_sync_issue)
	if message in flagged:
		return
	sales_order.db_set(
		{
			"woocommerce_sync_issue": f"{flagged}; {message}" if flagged else message,
			"woocommerce_sync_issue_checked_by": None,
			"woocommerce_sync_issue_checked_on": None,
		},
		update_modified=False,
	)


class SalesOrderStatusMixin:
	"""
	What a WooCommerce status does to the Sales Order of an order that was synced before
	"""

	sales_order: SyncedOrder
	woocommerce_order: WooCommerceOrder

	def apply_status_actions(self, actions: frozenset[str], active: bool = False) -> None:
		"""
		Do what the new status of the order ticks. An `active` status (is_active_status) that doesn't hold the
		order lifts a hold put on its Sales Order.
		"""
		# The status changes made here must not be pushed back to WooCommerce
		self.sales_order.flags.created_by_sync = True

		if ACTION_CANCEL in actions:
			self.cancel_sales_order()
		elif ACTION_CLOSE in actions:
			self.close_sales_order()
		elif ACTION_HOLD in actions:
			self.hold_sales_order()
		elif active:
			self.resume_sales_order()

	def sync_deleted_order(self) -> None:
		"""
		The shop deleted the order for good. Its Sales Order does what the `trash` row of the status map ticks,
		once, as the order usually went through the trash. Nothing else of an order that is gone can be synced.
		"""
		sales_order = self.sales_order
		if not sales_order or sales_order.docstatus == 2:
			return
		if normalise_status(sales_order.woocommerce_status) == TRASH_STATUS:
			return

		wc_server = frappe.get_cached_doc("WooCommerce Server", sales_order.woocommerce_server)
		row = wc_server.get_order_status_row(TRASH_STATUS)
		sales_order.flags.created_by_sync = True
		# The shop's change wins over a status still to be pushed, and there is nothing to push it to
		clear_status_push_due(sales_order)
		sales_order.db_set("woocommerce_status", TRASH_STATUS, update_modified=False)
		self.apply_status_actions(row.get_actions() if row else frozenset())

	def came_back(self, active: bool) -> bool:
		"""
		Whether the order is back in WooCommerce after its status cancelled or closed the Sales Order: the
		status it has now is active (is_active_status), and the one the Sales Order last saw ended it. Say it
		was restored from the trash, or paid on a retry after it failed, also when it went on to completed,
		which makes no Sales Orders: the Order Import leaves out orders that have one.
		"""
		if not active or not self.sales_order.woocommerce_status:
			return False
		wc_server = frappe.get_cached_doc("WooCommerce Server", self.woocommerce_order.woocommerce_server)
		row = wc_server.get_order_status_row(self.sales_order.woocommerce_status)
		return bool(row and row.get_actions() & ENDING_ACTIONS)

	def flag_sync_issue(self, message: str) -> None:
		"""
		Add an issue to those flagged on the Sales Order before (flag_sales_order_issue)
		"""
		flag_sales_order_issue(self.sales_order, message)

	def run_flagged(self, step, message: str) -> None:
		"""
		Run a step that the Sales Order doesn't depend on. When it fails its changes are rolled back, and it
		is logged and flagged on the Sales Order (`message` gets the error), instead of failing the sync and
		with it the Sales Order.
		"""
		savepoint = "woocommerce_sync_step"
		frappe.db.savepoint(savepoint)
		try:
			step()
		except Exception as error:
			frappe.db.rollback(save_point=savepoint)
			frappe.log_error(
				"WooCommerce Error",
				f"{frappe.get_traceback()}\n\nSales Order: {self.sales_order.name}",
			)
			self.flag_sync_issue(message.format(error))

	def hold_sales_order(self) -> None:
		if self.sales_order.docstatus == 1 and self.sales_order.status not in ("On Hold", "Closed"):
			self.sales_order.update_status("On Hold")

	def resume_sales_order(self) -> None:
		if self.sales_order.docstatus == 1 and self.sales_order.status == "On Hold":
			self.sales_order.update_status("Draft")

	def close_sales_order(self) -> None:
		if self.sales_order.docstatus == 1 and self.sales_order.status != "Closed":
			self.sales_order.update_status("Closed")

	def reopen_sales_order(self, status: str) -> None:
		"""
		Reopen the closed Sales Order of an order that is back in WooCommerce, as ERPNext's Re-open does. It
		is flagged for a person, as an order is closed when it was paid, invoiced or delivered, or refunded.
		"""
		if self.sales_order.docstatus == 1 and self.sales_order.status == "Closed":
			self.sales_order.update_status("Draft")
			self.flag_sync_issue(_("Back in WooCommerce as {0}, so it was reopened").format(status))

	def cancel_sales_order(self) -> None:
		"""
		Cancel the Sales Order of an order cancelled in the shop, when nothing of it was invoiced, paid or
		delivered. An invoice is a person's, made when its payment was processed, so the sync neither cancels
		nor deletes one: a Sales Order with any invoice, a draft included, a payment or a delivery is closed and
		flagged instead, for a person to decide about the money and the goods. ERPNext won't cancel a closed one,
		nor one that a draft invoice bills.
		"""
		sales_order = self.sales_order
		if sales_order.docstatus != 1:
			return
		if sales_order.status == "Closed":
			self.flag_sync_issue(
				_("Cancelled in WooCommerce, but the Sales Order is closed. It stays closed.")
			)
			return

		if (
			flt(sales_order.per_delivered) > 0
			or flt(sales_order.advance_paid) > 0
			or self.get_invoices()
			or self.get_payment_entries()
		):
			self.close_sales_order()
			self.flag_sync_issue(
				_("Cancelled in WooCommerce, but it was already invoiced, paid or delivered. It is closed.")
			)
			return
		sales_order.cancel()

	def get_invoices(self) -> list:
		return get_order_invoices(self.sales_order.name)

	def get_payment_entries(self) -> list[str]:
		return get_order_payment_entries(
			self.sales_order.name, [invoice.name for invoice in self.get_invoices()]
		)

	def amend_sales_order(self) -> None:
		"""
		Amend the cancelled Sales Order of an order that is back in WooCommerce, and carry on with the
		amendment. The sync only cancels a Sales Order that nothing was paid on or delivered, so the amendment
		is that order again. Like the form's Amend it copies every field, the WooCommerce ids of the lines and
		what was flagged among them.
		"""
		cancelled = self.sales_order
		amendment: SyncedOrder = frappe.copy_doc(cancelled)  # type: ignore
		amendment.amended_from = cancelled.name
		# copy_doc keeps it under tests
		amendment.docstatus = 0
		amendment.flags.ignore_mandatory = True
		amendment.flags.created_by_sync = True
		amendment.insert()
		amendment.submit()
		self.sales_order = amendment
