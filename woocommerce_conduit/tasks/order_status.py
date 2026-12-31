from collections.abc import Callable
from datetime import timedelta
from typing import TYPE_CHECKING

import frappe
from frappe import _
from frappe.query_builder.functions import Coalesce
from frappe.utils import cint, cstr, flt, now, now_datetime
from pypika.terms import ExistsCriterion

from woocommerce_conduit.integrations import skip_while_off
from woocommerce_conduit.tasks.sync import (
	enqueue_after_commit_unless_queued,
	enqueue_unless_queued,
	is_transient_error,
)
from woocommerce_conduit.woocommerce.doctype.woocommerce_server_order_status.woocommerce_server_order_status import (
	ACTION_CANCEL,
	ACTION_CLOSE,
	ACTION_HOLD,
	ACTION_SKIP,
	CANCELLED_STATUS,
	DEFAULT_STATUSES,
	ENDING_ACTIONS,
	HELD_STATUS,
	TRASH_STATUS,
	normalise_status,
)

if TYPE_CHECKING:
	from woocommerce_conduit.tasks.sync_sales_orders import SyncedOrder
	from woocommerce_conduit.woocommerce.doctype.woocommerce_order.woocommerce_order import WooCommerceOrder
	from woocommerce_conduit.woocommerce.doctype.woocommerce_server.woocommerce_server import (
		WooCommerceServer,
	)

# The job that pushes the status of a Sales Order, by name, as the sync imports this module
STATUS_PUSH_METHOD = "woocommerce_conduit.tasks.sync_sales_orders.push_order_status"
# How long a Sales Order stays cancelled before its cancel is pushed. A person cancels a Sales Order to amend it
# as often as for good, and a cancelled order in the shop restocks its goods and tells the customer, so the
# push waits for an amendment that may come (status_push.push_due_statuses).
CANCELLED_PUSH_DELAY = timedelta(minutes=30)


# The fields of a Sales Order's flag, which only the app writes (keep_sync_issue)
SYNC_ISSUE_FIELDS = (
	"woocommerce_sync_issue",
	"woocommerce_finance_issue",
	"woocommerce_sync_issue_checked_by",
	"woocommerce_sync_issue_checked_on",
)


@frappe.whitelist(methods=["POST"])
def mark_sync_issue_checked(sales_order: str, sync_issue: str) -> dict:
	"""
	Mark the WooCommerce sync issue flagged on a Sales Order as dealt with, from its form, keeping who did it
	and when. The flag stays, to read, but the counts of flagged Sales Orders leave it out until the sync
	flags something new (flag_sync_issue), which clears the mark. Its finance flags are dealt with too, so a
	later flag that isn't one doesn't hold the invoice again (has_open_finance_issue). `sync_issue` is the
	flag as the person read it: one flagged since (a flag doesn't change `modified`, so an open form doesn't
	know of it) is refused, so nobody marks a flag they haven't seen.
	"""
	doc = frappe.get_doc("Sales Order", sales_order)
	doc.check_permission("write")
	if not doc.woocommerce_sync_issue:
		frappe.throw(_("Sales Order {0} has no WooCommerce sync issue").format(sales_order))
	if cstr(sync_issue) != cstr(doc.woocommerce_sync_issue):
		frappe.throw(
			_(
				"The WooCommerce sync issue of Sales Order {0} changed since you opened it. Reload it to read it"
				" before you mark it as dealt with."
			).format(sales_order),
			frappe.TimestampMismatchError,
		)

	if not doc.woocommerce_sync_issue_checked_on:
		# Modified, so a form opened before can't save the flag back unmarked
		doc.db_set(
			{
				"woocommerce_sync_issue_checked_by": frappe.session.user,
				"woocommerce_sync_issue_checked_on": now(),
				"woocommerce_finance_issue": 0,
			}
		)
		doc.add_comment("Info", _("Marked the WooCommerce sync issue as dealt with"))
	return {
		"woocommerce_sync_issue_checked_by": doc.woocommerce_sync_issue_checked_by,
		"woocommerce_sync_issue_checked_on": doc.woocommerce_sync_issue_checked_on,
	}


def has_open_finance_issue(sales_order) -> bool:
	"""
	Whether a Sales Order (a document, or a dict of its fields) has a flag that may make its invoice wrong, its
	buyer, tax ID, lines, prices, VAT or totals, that no person has marked dealt with yet. Apps that invoice it
	by themselves (polish_payments) wait for these, and not for the flags that don't touch the invoice, such as
	a phone number the courier can't be given.
	A dict must hold `woocommerce_finance_issue` and `woocommerce_sync_issue_checked_on`: without the first it
	reads as no finance flag, so a caller that fetches only some fields fetches those.
	"""
	return bool(
		cint(sales_order.get("woocommerce_finance_issue"))
		and not sales_order.get("woocommerce_sync_issue_checked_on")
	)


# The Number Card of the flags waiting for a person, which prestige_garden's Operations workspace reads by name
SYNC_ISSUES_CARD = "WooCommerce Sync Issues"
# Set on a cancelled Sales Order whose order is back in the shop and which the sync couldn't amend, while the
# order stays back (update_sales_order): the card counts its flag then
BACK_IN_SHOP_FIELD = "woocommerce_back_in_shop"


def get_open_sync_issues() -> list[str]:
	"""
	The Sales Orders whose flag waits for a person (no woocommerce_sync_issue_checked_on): those not cancelled,
	and a cancelled one that is the newest Sales Order of its order, as find_sales_order finds it, while its order
	is back in the shop and the sync couldn't amend it (BACK_IN_SHOP_FIELD): that is flagged there, and no other
	Sales Order shows it. A cancelled one whose order the shop cancelled too keeps its old flags to read, uncounted.
	"""
	so = frappe.qb.DocType("Sales Order")
	other = frappe.qb.DocType("Sales Order").as_("other")
	replaced = (
		frappe.qb.from_(other)
		.select(other.name)
		.where(other.woocommerce_server == so.woocommerce_server)
		.where(other.woocommerce_id == so.woocommerce_id)
		.where((other.docstatus < 2) | (other.creation > so.creation))
	)
	newest_cancelled = (
		(so.docstatus == 2)
		& (so[BACK_IN_SHOP_FIELD] == 1)
		& (Coalesce(so.woocommerce_server, "") != "")
		& (Coalesce(so.woocommerce_id, "") != "")
		& ExistsCriterion(replaced).negate()
	)
	return (
		frappe.qb.from_(so)
		.select(so.name)
		.where(Coalesce(so.woocommerce_sync_issue, "") != "")
		.where(so.woocommerce_sync_issue_checked_on.isnull())
		.where((so.docstatus < 2) | newest_cancelled)
		.orderby(so.creation)
		.run(pluck=True)
	)


@frappe.whitelist()
def count_sync_issues(filters: str | dict | list | None = None) -> dict:
	"""
	The Number Card SYNC_ISSUES_CARD: the Sales Orders whose flag waits for a person (get_open_sync_issues),
	opened as a list. While none is cancelled the list has the card's filters, which a person can change. Of none
	it opens nothing: the desk would keep the list's filters, and show no Sales Orders the next time.
	"""
	frappe.has_permission("Sales Order", "read", throw=True)
	names = get_open_sync_issues()
	if not names:
		return {"value": 0, "fieldtype": "Int", "route": None, "route_options": {}}
	cancelled = frappe.get_all(
		"Sales Order", filters={"name": ["in", names], "docstatus": 2}, limit=1, pluck="name"
	)
	if cancelled:
		route_options = {"name": ["in", names]}
	else:
		route_options = {
			"woocommerce_sync_issue": ["is", "set"],
			"woocommerce_sync_issue_checked_on": ["is", "not set"],
			"docstatus": ["!=", 2],
		}
	return {
		"value": len(names),
		"fieldtype": "Int",
		"route": ["List", "Sales Order"],
		"route_options": route_options,
	}


def keep_sync_issue(doc, method=None) -> None:
	"""
	Intended to be triggered by the validate and before_update_after_submit of a Sales Order. Only the app
	writes its flag, without a save and without changing `modified` (flag_sales_order_issue), so a form opened
	before a flag would pass Frappe's check that it is the latest and write its old values back, the flag's
	fields being allowed on submit: a finance flag would no longer hold the invoice. So a save keeps what is
	stored, unless the sync makes it (created_by_sync), which flags a new Sales Order before its submit.
	"""
	if doc.flags.get("created_by_sync"):
		return
	stored = doc.get_doc_before_save()
	if not stored:
		return
	for fieldname in SYNC_ISSUE_FIELDS:
		doc.set(fieldname, stored.get(fieldname))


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
	The WooCommerce status to set now for the status the Sales Order has (get_owed_status). None also while its
	server doesn't push status changes (pushes_statuses).
	"""
	if not (sales_order.woocommerce_server and sales_order.woocommerce_id):
		return None
	if not pushes_statuses(sales_order.woocommerce_server):
		return None
	return get_owed_status(sales_order)


def pushes_statuses(woocommerce_server: str) -> bool:
	"""
	Whether a server pushes the status changes of Sales Orders now. A push owed while it doesn't waits for it
	(status_push.py), as a paused one does.
	"""
	server = frappe.get_cached_doc("WooCommerce Server", woocommerce_server)
	return bool(server.enabled and server.enabled_order_status)


def get_owed_status(sales_order) -> str | None:
	"""
	The WooCommerce status that the status the Sales Order has now is pushed as, whether its server pushes now
	or not. None when the map doesn't push this status, or the WooCommerce Order has that status already, or
	is on hold: a person's stop, which only the shop lifts (HELD_STATUS), or is cancelled and this Sales Order
	is an amendment, which a person goes on with in the shop (is_amendment_of_cancelled_order).
	"""
	if not (sales_order.woocommerce_server and sales_order.woocommerce_id):
		return None
	# A status would take the order out of the trash, and one that was deleted has nothing to take it. One on
	# hold waits for a person in the shop.
	if normalise_status(sales_order.woocommerce_status) in (TRASH_STATUS, HELD_STATUS):
		return None

	server = frappe.get_cached_doc("WooCommerce Server", sales_order.woocommerce_server)
	if is_amendment_of_cancelled_order(sales_order, server):
		return None
	row = server.get_push_row(sales_order.status)
	if not row or row.woocommerce_status == normalise_status(sales_order.woocommerce_status):
		return None
	return row.woocommerce_status


def is_amendment_of_cancelled_order(sales_order, server) -> bool:
	"""
	Whether the Sales Order amends one whose order is cancelled in the shop: its cancel was pushed (it stayed
	cancelled for CANCELLED_PUSH_DELAY), or the shop cancelled the order first. Amend copies the status the
	cancelled Sales Order last saw. The shop has restocked the goods and told the customer, so ERPNext never
	makes the order active again: a person does it in the shop, whose status the next pull brings.
	"""
	if not sales_order.get("amended_from"):
		return False
	row = server.get_push_row("Cancelled")
	cancelled = {CANCELLED_STATUS, row.woocommerce_status if row else CANCELLED_STATUS}
	return normalise_status(sales_order.woocommerce_status) in cancelled


def has_status_changed(doc) -> bool:
	"""
	Whether the save or db_set that runs the Sales Order's on_change gave it another status or docstatus.
	Frappe's db_set loads the document as it was before, unless it was saved already, so ERPNext's own status
	changes (set_status, update_status) count, and its writes of what was paid, billed or delivered don't.
	"""
	before = doc.get_doc_before_save()
	return not before or before.status != doc.status or before.docstatus != doc.docstatus


def enqueue_status_push_from_hook(doc, method=None):
	"""
	Intended to be triggered by the on_change of a Sales Order. That includes the status changes that
	ERPNext makes itself when a Delivery Note or Sales Invoice is submitted. Only a change of its status
	(has_status_changed) owes a push: a payment, which ERPNext writes on the Sales Order too, doesn't push its
	status over one the shop has.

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
	if not has_status_changed(doc) or not get_status_to_push(doc) or skip_while_off("the status push"):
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
	Note that the status of the Sales Order is to be pushed, owed from now, as each status change owes a push
	of its own: a cancel waits CANCELLED_PUSH_DELAY from it. Written without the Sales Order's hooks, as its
	on_change hook writes it, and without changing its modified.
	"""
	since = now_datetime()
	frappe.db.set_value(
		"Sales Order",
		sales_order.name,
		{"woocommerce_status_push_due": 1, "woocommerce_status_push_due_since": since},
		update_modified=False,
	)
	sales_order.woocommerce_status_push_due = 1
	sales_order.woocommerce_status_push_due_since = since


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
		{"woocommerce_status_push_due": 0, "woocommerce_status_push_due_since": None},
		update_modified=False,
	)
	sales_order.woocommerce_status_push_due = 0
	sales_order.woocommerce_status_push_due_since = None


def reset_status_push_due(doc, method=None) -> None:
	"""
	Intended to be triggered by the before_insert of a Sales Order. An amendment copies every field of the
	Sales Order it amends, no-copy ones included, and owes none of its pushes, nor is it a cancelled Sales Order
	whose order is back in the shop (BACK_IN_SHOP_FIELD).
	"""
	doc.woocommerce_status_push_due = 0
	doc.woocommerce_status_push_due_since = None
	doc.woocommerce_back_in_shop = 0


def flag_amendment_of_cancelled_order(doc, method=None) -> None:
	"""
	Intended to be triggered by the before_insert of a Sales Order. A person's amendment of a Sales Order whose
	order is cancelled in the shop pushes no status (is_amendment_of_cancelled_order), and is flagged so the
	person sets the order's status in the shop if it goes on. The sync's own amendment, of an order that came
	back, takes the order's status at once.
	"""
	if doc.flags.get("created_by_sync") or not (doc.get("woocommerce_server") and doc.get("woocommerce_id")):
		return
	server = frappe.get_cached_doc("WooCommerce Server", doc.woocommerce_server)
	if not is_amendment_of_cancelled_order(doc, server):
		return
	message = _(
		"Its order is cancelled in WooCommerce, as the Sales Order it amends was. ERPNext doesn't change that: "
		"set the order's status in the shop if it goes on."
	)
	if issues := add_issue(doc.get("woocommerce_sync_issue"), message):
		doc.woocommerce_sync_issue = issues
		# The shop may have given the money back, so the invoice waits for a person
		doc.woocommerce_finance_issue = 1
		doc.woocommerce_sync_issue_checked_by = None
		doc.woocommerce_sync_issue_checked_on = None


def add_issue(flagged: str | None, message: str) -> str | None:
	"""
	The issues flagged on a Sales Order with a new one, or None when it is flagged already
	"""
	flagged = cstr(flagged)
	if message in flagged:
		return None
	return f"{flagged}; {message}" if flagged else message


def get_flag_values(flagged: str | None, message: str, *, finance: bool) -> dict | None:
	"""
	The fields of a Sales Order flagged with a new issue, or None when it is flagged with it already. A new one
	clears the mark of a person who dealt with the flag (mark_sync_issue_checked), as they haven't seen it. A
	finance one, which may make the invoice wrong (has_open_finance_issue), holds the invoice; one that isn't
	leaves the kind as it was, so it never holds the invoice for a finance flag a person dealt with. `finance`
	has no default, so every flag says its kind.
	"""
	issues = add_issue(flagged, message)
	if not issues:
		return None
	values = {
		"woocommerce_sync_issue": issues,
		"woocommerce_sync_issue_checked_by": None,
		"woocommerce_sync_issue_checked_on": None,
	}
	if finance:
		values["woocommerce_finance_issue"] = 1
	return values


def flag_sales_order_issue(sales_order, message: str, *, finance: bool) -> None:
	"""
	Add an issue to those flagged on a Sales Order before, so a later step doesn't hide one a person still has
	to look at (get_flag_values); one flagged already keeps the mark of who dealt with it.
	"""
	if values := get_flag_values(sales_order.woocommerce_sync_issue, message, finance=finance):
		sales_order.db_set(values, update_modified=False)


def get_made_from(sales_order_name: str) -> list[str]:
	"""
	The submitted documents made from a Sales Order, besides its invoices, deliveries and payments, as `Doctype
	name`: Frappe won't cancel a Sales Order that a submitted document links to
	"""
	# Imported here, as the tax ID guards import the Customer lookups, which the order sync imports with this
	from woocommerce_conduit.tasks.customer_tax_id import get_linked_documents

	return get_linked_documents(
		sales_order_name,
		submitted_only=True,
		leave_out=("Sales Invoice", "Delivery Note", "Payment Entry", "Journal Entry"),
	)


def get_open_stock_reservations(sales_order_name: str) -> list[str]:
	"""
	The submitted Stock Reservation Entries of a Sales Order that still hold stock, which ERPNext won't close it
	with (`validate_no_reserved_stock`). Those delivered in full are left as they are.
	"""
	sre = frappe.qb.DocType("Stock Reservation Entry")
	return (
		frappe.qb.from_(sre)
		.select(sre.name)
		.where(
			(sre.docstatus == 1)
			& (sre.voucher_type == "Sales Order")
			& (sre.voucher_no == sales_order_name)
			& (sre.delivered_qty + sre.transferred_qty + sre.consumed_qty < sre.reserved_qty)
		)
		.orderby(sre.creation)
		.run(pluck=True)
	)


class SalesOrderStatusMixin:
	"""
	What a WooCommerce status does to the Sales Order of an order that was synced before
	"""

	sales_order: SyncedOrder
	woocommerce_order: WooCommerceOrder
	get_wc_server: Callable[[], WooCommerceServer]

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

	def run_status_actions(self, status: str, actions: frozenset[str], active: bool = False) -> None:
		"""
		Do what the order's new `status` ticks (apply_status_actions) as a step the pull doesn't depend on
		(run_flagged): the new status and what else the pull writes stay, and a step that fails (a cancel that
		something linked to the Sales Order refuses, a close that reserved stock refuses, a credit limit on a
		resume) is flagged for a person, who does it by hand, rather than rolled back with the pull and tried
		by nothing again, as the Sales Order has seen the status by then
		"""
		ok = self.run_flagged(
			lambda: self.apply_status_actions(actions, active),
			# The error goes in {0}, filled in by run_flagged
			_("Its status in WooCommerce is now {0}, but the Sales Order could not follow it: {1}").format(
				status, "{0}"
			),
			finance=True,
		)
		if not ok:
			# A cancel or close that failed may have changed the document before it was refused
			self.sales_order.reload()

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
		self.run_status_actions(TRASH_STATUS, row.get_actions() if row else frozenset())

	def came_back(self, active: bool) -> bool:
		"""
		Whether the order is back in WooCommerce after its status cancelled or closed the Sales Order: the
		status it has now is active (is_active_status), and the one the Sales Order last saw ended it. Say it
		was restored from the trash, or paid on a retry after it failed, also when it went on to completed,
		which makes no Sales Orders: the Order Import leaves out orders that have one.
		"""
		if not active or not self.sales_order.woocommerce_status:
			return False
		row = self.get_wc_server().get_order_status_row(self.sales_order.woocommerce_status)
		return bool(row and row.get_actions() & ENDING_ACTIONS)

	def flag_sync_issue(self, message: str, *, finance: bool) -> None:
		"""
		Add an issue to those flagged on the Sales Order before (flag_sales_order_issue). `finance` says whether
		it may make the invoice wrong (has_open_finance_issue).
		"""
		flag_sales_order_issue(self.sales_order, message, finance=finance)

	def run_flagged(self, step, message: str, *, finance: bool) -> bool:
		"""
		Run a step that the Sales Order doesn't depend on. When it fails its changes are rolled back, and it
		is logged and flagged on the Sales Order (`message` gets the error), instead of failing the sync and
		with it the Sales Order. Returns whether the step went through. An error that says the job can't go on
		now (is_transient_error: a deadlock, a lock wait or a lock that timed out, a job out of time, a lost
		connection) isn't the Sales Order's to flag: it fails the job, before anything of the pull is committed,
		and the pull is done again whole.
		"""
		savepoint = "woocommerce_sync_step"
		frappe.db.savepoint(savepoint)
		try:
			step()
		except Exception as error:
			if is_transient_error(error):
				raise
			frappe.db.rollback(save_point=savepoint)
			frappe.log_error(
				"WooCommerce Error",
				f"{frappe.get_traceback()}\n\nSales Order: {self.sales_order.name}",
			)
			self.flag_sync_issue(message.format(error), finance=finance)
			return False
		return True

	def hold_sales_order(self) -> None:
		if self.sales_order.docstatus == 1 and self.sales_order.status not in ("On Hold", "Closed"):
			self.sales_order.update_status("On Hold")

	def resume_sales_order(self) -> None:
		if self.sales_order.docstatus == 1 and self.sales_order.status == "On Hold":
			self.sales_order.update_status("Draft")

	def close_sales_order(self) -> None:
		"""
		Close the Sales Order, once its Stock Reservation Entries that still hold stock are cancelled: ERPNext
		refuses to close one that reserves stock, and an order the shop is done with reserves none
		"""
		sales_order = self.sales_order
		if sales_order.docstatus != 1 or sales_order.status == "Closed":
			return
		if reservations := get_open_stock_reservations(sales_order.name):
			sales_order.cancel_stock_reservation_entries(sre_list=reservations, notify=False)
		sales_order.update_status("Closed")

	def reopen_sales_order(self, status: str) -> None:
		"""
		Reopen the closed Sales Order of an order that is back in WooCommerce, as ERPNext's Re-open does. It
		is flagged for a person, as an order is closed when it was paid, invoiced or delivered, or refunded.
		"""
		if self.sales_order.docstatus == 1 and self.sales_order.status == "Closed":
			self.sales_order.update_status("Draft")
			# An order is closed when it was paid, invoiced, delivered or refunded
			self.flag_sync_issue(
				_("Back in WooCommerce as {0}, so it was reopened").format(status), finance=True
			)

	def cancel_sales_order(self) -> None:
		"""
		Cancel the Sales Order of an order cancelled in the shop, when nothing of it was invoiced, paid or
		delivered. An invoice is a person's, made when its payment was processed, so the sync neither cancels
		nor deletes one: a Sales Order with any invoice, a draft included, a payment or a delivery is closed and
		flagged instead, for a person to decide about the money and the goods. ERPNext won't cancel a closed one,
		nor one that a draft invoice bills. Nor one that a submitted document was made from (a Pick List, a
		Material Request, a Purchase Order, a Work Order, a Payment Request: get_made_from), which is closed and
		flagged as well. Another app's document that links it, polish_payments' proforma say, is that app's to
		cancel in the Sales Order's on_cancel; if it doesn't, the cancel fails and is flagged (run_status_actions).
		"""
		sales_order = self.sales_order
		if sales_order.docstatus != 1:
			return
		if sales_order.status == "Closed":
			self.flag_sync_issue(
				_("Cancelled in WooCommerce, but the Sales Order is closed. It stays closed."), finance=True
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
				_("Cancelled in WooCommerce, but it was already invoiced, paid or delivered. It is closed."),
				finance=True,
			)
			return
		if made_from := get_made_from(sales_order.name):
			self.close_sales_order()
			self.flag_sync_issue(
				_("Cancelled in WooCommerce, but {0} were made from it. It is closed.").format(
					", ".join(made_from)
				),
				finance=True,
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
