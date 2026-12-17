import json
import re
from collections import defaultdict
from contextlib import ExitStack
from datetime import datetime, timedelta

import frappe
import frappe.utils
from erpnext.selling.doctype.sales_order.sales_order import SalesOrder
from erpnext.selling.doctype.sales_order_item.sales_order_item import SalesOrderItem
from frappe import _
from frappe.utils import cint, cstr, get_datetime, now_datetime
from frappe.utils.data import map_trackers, now
from frappe.utils.synchronization import filelock

from woocommerce_conduit.exceptions import SyncDisabledError
from woocommerce_conduit.integrations import check_integrations_live, skip_while_off
from woocommerce_conduit.tasks.customer_tax_id import follow_tax_id_change, hold_tax_id_lock
from woocommerce_conduit.tasks.deleted_orders import is_deleted_order
from woocommerce_conduit.tasks.order_customer import SalesOrderCustomerMixin
from woocommerce_conduit.tasks.order_lines import SalesOrderLinesMixin, get_json_lines
from woocommerce_conduit.tasks.order_status import (
	BACK_IN_SHOP_FIELD,
	CANCELLED_PUSH_DELAY,
	SalesOrderStatusMixin,
	clear_status_push_due,
	get_status_to_push,
	get_statuses_to_sync,
	pushes_statuses,
)
from woocommerce_conduit.tasks.sync import (
	enqueue_unless_queued,
	is_transient_error,
	unescape_text,
	without_item_price_writes,
)
from woocommerce_conduit.woocommerce.doctype.woocommerce_order.woocommerce_order import WooCommerceOrder
from woocommerce_conduit.woocommerce.doctype.woocommerce_server.woocommerce_server import (
	WooCommerceServer,
)
from woocommerce_conduit.woocommerce.doctype.woocommerce_server_order_status.woocommerce_server_order_status import (
	ACTION_HOLD,
	ACTION_SUBMIT,
	ENDING_ACTIONS,
	is_active_status,
	normalise_status,
)
from woocommerce_conduit.woocommerce.doctype.woocommerce_settings.woocommerce_settings import (
	WooCommerceSettings,
)
from woocommerce_conduit.woocommerce.woocommerce_api import (
	generate_woocommerce_record_name_from_domain_and_id,
	get_domain_and_id_from_woocommerce_record_name,
	system_time_to_utc,
	to_wc_datetime,
)

# The most orders one sync looks at, fetched 100 per request
MAX_ORDERS_PER_SYNC = 10_000
# How far before its cursor a sync reads the orders again, so an order that the clocks of ERPNext and the shop,
# or a slow request, put on the edge of the last run's window isn't skipped. Reading an order again costs
# nothing, as its Sales Order's sync hash leaves it out (get_changed_order_names).
ORDER_SYNC_OVERLAP = timedelta(minutes=10)
# The field the title of the payment method is stored in is this long
PAYMENT_METHOD_LENGTH = 140
# The order attribution WooCommerce keeps in an order's meta (WooCommerce 8.5 and later), by the tracker of
# ERPNext's Sales Order it fills
ATTRIBUTION_META_KEYS = {
	"utm_source": "_wc_order_attribution_utm_source",
	"utm_medium": "_wc_order_attribution_utm_medium",
	"utm_campaign": "_wc_order_attribution_utm_campaign",
	"utm_content": "_wc_order_attribution_utm_content",
}
# The longest UTM value a Sales Order takes: the name of a UTM Source, Medium or Campaign, and utm_content
UTM_LENGTH = 140


class SyncedOrderItem(SalesOrderItem):
	woocommerce_id: int


class SyncedOrder(SalesOrder):
	from typing import TYPE_CHECKING

	if TYPE_CHECKING:
		from frappe.types import DF

		woocommerce_server: DF.Data
		woocommerce_id: DF.Data
		woocommerce_last_sync_hash: DF.Datetime
		woocommerce_status: DF.Data
		woocommerce_payment_method: DF.Data
		woocommerce_payment_method_id: DF.Data
		woocommerce_tax_id: DF.Data
		woocommerce_recipient_contact: DF.Link | None
		woocommerce_sync_issue: DF.SmallText
		woocommerce_finance_issue: DF.Check
		woocommerce_sync_issue_checked_by: DF.Link | None
		woocommerce_sync_issue_checked_on: DF.Datetime | None
		woocommerce_customer_note: DF.Data
		items: DF.Table[SyncedOrderItem]  # pyright: ignore[reportIncompatibleVariableOverride]


ORDER_SYNC_METHOD = "woocommerce_conduit.tasks.sync_sales_orders.run_sales_order_sync"


def get_order_sync_job_id(woocommerce_order_name: str) -> str:
	"""
	The id of the job that syncs an order, one at a time
	"""
	return f"woocommerce_order_sync::{woocommerce_order_name}"


def enqueue_sales_order_sync(woocommerce_order_name: str) -> None:
	"""
	Sync an order in the background. The job gets names and loads the documents itself. A job that is
	still waiting in the queue will pick up everything that changed, so a second one is dropped. One that has
	started may have read the order before it changed (a payment seconds after the order was placed, say), so
	another is queued behind it (enqueue_unless_queued): the order's lock runs them one after the other, and the
	sync hash makes the second cheap when nothing changed.
	"""
	if skip_while_off("the order sync"):
		return
	# Picked up again when the sync is unpaused
	if is_order_sync_paused(get_domain_and_id_from_woocommerce_record_name(woocommerce_order_name)[0]):
		return
	# A person deleted its Sales Order, which stays deleted: whatever the shop does with the order
	if is_deleted_order(woocommerce_order_name):
		return
	enqueue_unless_queued(
		ORDER_SYNC_METHOD,
		get_order_sync_job_id(woocommerce_order_name),
		queue="long",
		timeout=300,
		enqueue_after_commit=True,
		woocommerce_order_name=woocommerce_order_name,
	)


def sync_woocommerce_orders_modified_since(date_time_from=None):
	"""
	Sync the WooCommerce orders modified since date_time_from (by default since the last run). The cursor moves
	once the orders are listed and their jobs enqueued, not once they are synced: an order whose sync fails is
	tried again by retry_unsynced_orders.
	"""
	if skip_while_off("the hourly order sync"):
		return
	settings: WooCommerceSettings = frappe.get_cached_doc("WooCommerce Settings")  # type: ignore

	if not date_time_from:
		date_time_from = getattr(settings, "wc_last_sync_date_orders", None)

	retry_paused_order_syncs()

	# Taken before fetching, so an order that changes while this runs is found by the next run. If
	# WooCommerce can't be reached this raises and the cursor stays where it was.
	sync_started = now()
	for order_name in get_names_of_wc_orders(date_time_from=date_time_from, status=get_statuses_to_sync()):
		enqueue_sales_order_sync(woocommerce_order_name=order_name)

	frappe.db.set_single_value("WooCommerce Settings", "wc_last_sync_date_orders", sync_started)


def is_order_sync_paused(woocommerce_server: str | None) -> bool:
	"""
	Whether the orders of a server are left alone for now, while its Items are being set up
	"""
	return bool(
		woocommerce_server
		and frappe.get_cached_value("WooCommerce Server", woocommerce_server, "pause_order_sync")
	)


def get_paused_order_sync_job_id(woocommerce_server: str) -> str:
	return f"woocommerce_paused_orders::{woocommerce_server}"


def enqueue_paused_order_sync(woocommerce_server: str, since, after_commit: bool = False) -> None:
	"""
	Sync the orders of a server that changed since its order sync was paused, unless such a job is still
	waiting in the queue
	"""
	enqueue_unless_queued(
		"woocommerce_conduit.tasks.sync_sales_orders.sync_paused_orders",
		get_paused_order_sync_job_id(woocommerce_server),
		queue="long",
		timeout=1500,
		enqueue_after_commit=after_commit,
		woocommerce_server=woocommerce_server,
		since=since,
	)


def retry_paused_order_syncs() -> None:
	"""
	Enqueue again the sync of the orders changed while a server's order sync was paused, when the job its
	unpausing enqueued hasn't listed them: it failed (the shop was slow or unreachable), or its worker stopped.
	The server keeps the date of the pause until then.
	"""
	for server in frappe.get_all(
		"WooCommerce Server",
		filters={"enabled": 1, "pause_order_sync": 0, "order_sync_paused_since": ["is", "set"]},
		fields=["name", "order_sync_paused_since"],
	):
		enqueue_paused_order_sync(server.name, server.order_sync_paused_since)


def sync_paused_orders(woocommerce_server: str, since=None):
	"""
	Sync the orders of a server that changed while its order sync was paused. Enqueued when it is unpaused, and
	by the hourly sync until it has listed them: then the server's date of the pause is cleared.
	"""
	if skip_while_off("the sync of paused orders"):
		return
	# Paused again: the next unpausing lists them, from the date the server keeps
	if is_order_sync_paused(woocommerce_server):
		return
	# The date the server keeps is the one still to list from. A job of an older version, which cleared the
	# date when it was enqueued, has it only in `since`.
	since = frappe.db.get_value("WooCommerce Server", woocommerce_server, "order_sync_paused_since") or since
	# Without a date every order of the shop would be synced
	if not since:
		return
	for order_name in get_names_of_wc_orders(
		date_time_from=since, status=get_statuses_to_sync(), servers=[woocommerce_server]
	):
		enqueue_sales_order_sync(woocommerce_order_name=order_name)
	# Only the date listed from: a pause since keeps its own
	frappe.db.set_value(
		"WooCommerce Server",
		{"name": woocommerce_server, "pause_order_sync": 0, "order_sync_paused_since": since},
		"order_sync_paused_since",
		None,
		update_modified=False,
	)


@frappe.whitelist(methods=["POST"])
def sync_woocommerce_order(woocommerce_order_name: str):
	"""
	Sync one WooCommerce Order with its Sales Order, from the WooCommerce Order form
	"""
	frappe.has_permission("Sales Order", "create", throw=True)
	check_integrations_live()
	return run_sales_order_sync(woocommerce_order_name=woocommerce_order_name)


def run_sales_order_sync(woocommerce_order_name: str) -> tuple[SyncedOrder | None, WooCommerceOrder | None]:
	"""
	Synchronize a WooCommerce Order with its ERPNext Sales Order. The sync loads current copies of both itself.

	Returns:
	    tuple: (ERPNext Sales Order, WooCommerce Order) after synchronization
	"""
	sync = SynchroniseSalesOrder(woocommerce_order_name=woocommerce_order_name)
	sync.run()
	return sync.sales_order, sync.woocommerce_order


class SynchroniseSalesOrder(SalesOrderCustomerMixin, SalesOrderStatusMixin, SalesOrderLinesMixin):
	"""
	Class for managing synchronisation of a WooCommerce Order with an ERPNext Sales Order. It makes and keeps
	Sales Orders, and nothing else: invoices, payments and deliveries are made in ERPNext by people, as an
	invoice is only made when its payment is processed, and by a WooCommerce Order Import for orders first seen
	completed.
	"""

	# Notes, what a person should see though the order isn't wrong (a phone number ERPNext can't take, an Item
	# without a price), are flagged on the new Sales Order, so whoever ships the order sees them
	flag_notes = True
	# Whether a sync that may commit commits when it takes another lock (hold_lock), to read what the sync that
	# held it made. The sync makes nothing before it takes the buyer's lock.
	commits_on_lock = True
	# The locks held until the order's lock is let go, while run_locked runs
	held_locks: ExitStack | None = None
	# Their names, as a lock file isn't taken twice by one process: the second waits for the first
	held_lock_names: frozenset[str] | set[str] = frozenset()
	commit_on_lock = False

	def __init__(
		self,
		sales_order_name: str | None = None,
		woocommerce_order_name: str | None = None,
	) -> None:
		self.sales_order_name = sales_order_name
		self.woocommerce_order_name = woocommerce_order_name
		self.sales_order: SyncedOrder | None = None
		self.woocommerce_order: WooCommerceOrder | None = None
		# The shop deleted the order for good, so there is no WooCommerce Order to load
		self.deleted_in_woocommerce = False
		self.customer_issues: list[str] = []
		self.phone_issues: list[str] = []
		self.price_issues: list[str] = []

	def get_lock_name(self) -> str:
		"""
		One lock per WooCommerce Order, whichever side the sync starts from
		"""
		return "woocommerce_order_" + re.sub(r"[^\w.~-]", "_", self.get_record_name())

	def get_record_name(self) -> str:
		"""
		The name of the WooCommerce Order, also when the sync starts from its Sales Order
		"""
		record_name = self.woocommerce_order_name
		if not record_name:
			link = frappe.db.get_value(
				"Sales Order", self.sales_order_name, ["woocommerce_server", "woocommerce_id"], as_dict=True
			)
			if not link:
				frappe.throw(_("Sales Order {0} not found").format(self.sales_order_name))
			if not (link.woocommerce_server and link.woocommerce_id):
				frappe.throw(
					_("Sales Order {0} is not linked to a WooCommerce Order").format(self.sales_order_name)
				)
			record_name = generate_woocommerce_record_name_from_domain_and_id(
				link.woocommerce_server, link.woocommerce_id
			)
		return record_name

	def run(self):
		"""
		Run synchronisation
		"""
		self.run_locked(self.sync_wc_order_with_erpnext_order, commit=True)

	def push_status(self):
		"""
		Set the WooCommerce Order to the status that its Sales Order has now
		"""
		self.run_locked(self.push_status_to_woocommerce, commit=True)

	def run_locked(self, sync, while_paused: bool = False, commit: bool = False):
		"""
		Load both orders and sync them. The documents are loaded inside the lock, so the webhook, the hourly
		sync and the form can't all create the Sales Order of the same WooCommerce Order, or
		change it on top of each other. `while_paused` runs it also when the server's order sync is paused, as
		an Order Import does.

		`commit` is for a caller with nothing of its own to commit, a job or the form. Once it holds the lock, it
		commits first, so the sync reads what the one that held the lock before it committed: MariaDB's
		REPEATABLE READ would otherwise keep showing it the database as it was at its first read, which may have
		been before it waited for the lock. And it commits what the sync did before the lock is released, so the
		next one sees the Sales Order this one made, rather than make another. The database refuses a second
		one anyway (unique_order_index.py).
		"""
		# Asked for in the form, rather than by a job, which is skipped quietly
		if frappe.request:
			check_integrations_live()
		elif skip_while_off("the sync of WooCommerce orders"):
			return
		woocommerce_server = get_domain_and_id_from_woocommerce_record_name(self.get_record_name())[0]
		if not while_paused and is_order_sync_paused(woocommerce_server):
			# Asked for in the form, rather than by a job that was queued before the pause
			if frappe.request:
				frappe.throw(
					_("The order sync of WooCommerce Server {0} is paused").format(
						frappe.bold(woocommerce_server)
					)
				)
			return

		# Everything the sync makes or saves for the order is made in here: its Sales Order, an amendment, the
		# Order Import's invoice and Delivery Note. ERPNext writes no Item Prices from their lines.
		# The locks the sync takes besides (hold_lock) are let go after its last commit, before the order's
		with (
			filelock(self.get_lock_name(), timeout=120),
			without_item_price_writes(),
			ExitStack() as held_locks,
		):
			self.held_locks = held_locks
			self.held_lock_names = set()
			self.commit_on_lock = commit and self.commits_on_lock
			if commit:
				commit_order_sync()
			try:
				self.load_orders()
				self.get_corresponding_sales_order_or_woocommerce_order()
				sync()
				if commit:
					commit_order_sync()
			except Exception:
				error_message = (
					f"{frappe.get_traceback()}\n\n"
					f"Sales Order Data: \n{describe_doc(self.sales_order)}\n\n"
					f"WC Order Data \n{describe_doc(self.woocommerce_order)})"
				)
				frappe.log_error("WooCommerce Error", error_message)
				raise
			finally:
				self.held_locks = None
				self.held_lock_names = frozenset()

	def hold_lock(self, lock_name: str) -> None:
		"""
		Take another lock, held until the order's lock is let go, after the sync's last commit, so a sync that
		waits for it sees what this one made: a buyer's, so two orders of a new buyer synced at once don't make
		two Customers. A sync that may commit (a job's, the form's) commits once it holds it, as REPEATABLE READ
		would show it the database as of its first read, maybe before the sync that held the lock committed.
		Outside run_locked (the fill_order_tax_id patch, which runs alone) nothing is taken, and a lock held
		already isn't taken again.
		"""
		if self.held_locks is None or lock_name in self.held_lock_names:
			return
		self.held_locks.enter_context(filelock(lock_name, timeout=120))
		self.held_lock_names.add(lock_name)
		if self.commit_on_lock:
			commit_order_sync()

	def load_orders(self):
		if self.woocommerce_order_name:
			self.load_woocommerce_order(self.woocommerce_order_name)
		else:
			self.sales_order = frappe.get_doc("Sales Order", self.sales_order_name)  # type: ignore

	def load_woocommerce_order(self, woocommerce_order_name: str) -> None:
		"""
		Load the WooCommerce Order. One that the shop deleted for good (it says the id is invalid) is no error:
		its Sales Order is synced as that of an order in the trash.
		"""
		try:
			self.woocommerce_order = load_wc_order(woocommerce_order_name)
		except frappe.DoesNotExistError:
			self.deleted_in_woocommerce = True

	def get_corresponding_sales_order_or_woocommerce_order(self):
		"""
		If we have an ERPNext Sales Order, get the corresponding WooCommerce Order
		If we have a WooCommerce Order, get the corresponding ERPNext Sales Order

		Assumes that both exist, and that the Sales Order is linked to the WooCommerce Order
		"""
		if self.sales_order and not self.woocommerce_order:
			if not self.sales_order.woocommerce_server or not self.sales_order.woocommerce_id:
				frappe.throw(
					_("Sales Order {0} is not linked to a WooCommerce Order").format(self.sales_order.name)
				)

			# Validate that this Sales Order's WooCommerce Server has sync enabled
			wc_server: WooCommerceServer = frappe.get_cached_doc(
				"WooCommerce Server",
				self.sales_order.woocommerce_server,  # type: ignore
			)
			if not wc_server.enabled:
				raise SyncDisabledError(wc_server)

			self.load_woocommerce_order(
				generate_woocommerce_record_name_from_domain_and_id(
					self.sales_order.woocommerce_server, self.sales_order.woocommerce_id
				)
			)

		if not self.sales_order and (self.woocommerce_order or self.deleted_in_woocommerce):
			self.get_erpnext_sales_order()

	def get_erpnext_sales_order(self):
		"""
		Get the ERPNext Sales Order of the WooCommerce Order, found by its name, as the shop may have deleted it
		"""
		woocommerce_server, woocommerce_id = get_domain_and_id_from_woocommerce_record_name(
			self.get_record_name()
		)
		if name := find_sales_order(woocommerce_server, woocommerce_id):
			self.sales_order: SyncedOrder = frappe.get_doc("Sales Order", name)  # type: ignore

	def sync_wc_order_with_erpnext_order(self):
		"""
		Synchronise Sales Order between ERPNext and WooCommerce
		"""
		if self.deleted_in_woocommerce:
			self.sync_deleted_order()
			return
		if not self.woocommerce_order:
			return

		wc_server: WooCommerceServer = frappe.get_cached_doc(
			"WooCommerce Server", self.woocommerce_order.woocommerce_server
		)  # type: ignore
		status_row = wc_server.get_order_status_row(self.woocommerce_order.status)
		# A status that the map doesn't know leaves ERPNext as it is
		actions = status_row.get_actions() if status_row else frozenset()

		if not self.sales_order:
			# Only some statuses mean there is an order to keep. For the others nothing is made, and that
			# includes the Customer, Address and Contact that a Sales Order would need. An order first seen
			# completed is for a WooCommerce Order Import.
			if ACTION_SUBMIT not in actions:
				return
			# A person deleted its Sales Order, which stays deleted until they undo it
			if is_deleted_order(self.woocommerce_order.name):
				if frappe.request:
					frappe.throw(
						_(
							"The Sales Order of this order was deleted, so the sync doesn't make it again. Make Sales"
							" Order Again on its WooCommerce Deleted Order undoes it."
						)
					)
				return
			self.create_sales_order(actions)
		# WooCommerce only wins when it changed since the last pull or push
		elif wc_order_changed(
			self.woocommerce_order.woocommerce_date_modified, self.sales_order.woocommerce_last_sync_hash
		):
			self.update_sales_order(actions, active=is_active_status(status_row))

	def push_status_to_woocommerce(self):
		"""
		Set the WooCommerce Order to the status that the server maps the status of its Sales Order to, and note
		that nothing is owed any more (clear_status_push_due). The latest change wins:

		- The shop gave the order another status since the Sales Order last saw it, say a payment came in or a
		  person put it on hold: that wins, and the order is pulled instead, if it wasn't already.
		- WooCommerce changed something else, a note say: it is pulled, and the status pushed if it is owed.
		- A cancelled Sales Order is pushed only when its cancel has been owed for CANCELLED_PUSH_DELAY, and
		  never when the order has another Sales Order, its amendment say (has_replacement).
		- While the server doesn't push statuses, what is owed stays owed (status_push.py).
		"""
		# Deleting the order is the change WooCommerce made, and there is nothing to push it to
		if self.deleted_in_woocommerce:
			self.sync_deleted_order()
			return
		if not (self.sales_order and self.woocommerce_order):
			return
		if not pushes_statuses(self.sales_order.woocommerce_server):
			return
		if self.sales_order.docstatus == 2:
			if has_replacement(self.sales_order):
				clear_status_push_due(self.sales_order)
				return
			# Left for status_push.push_due_statuses
			since = self.sales_order.get("woocommerce_status_push_due_since")
			if not since or get_datetime(since) > now_datetime() - CANCELLED_PUSH_DELAY:
				return

		seen_status = normalise_status(self.sales_order.woocommerce_status)
		pulled = wc_order_changed(
			self.woocommerce_order.woocommerce_date_modified, self.sales_order.woocommerce_last_sync_hash
		)
		if pulled:
			self.sync_wc_order_with_erpnext_order()
			if not self.sales_order:
				return
		status = get_status_to_push(self.sales_order)
		# The pull of a cancelled Sales Order writes nothing, so the shop's status is compared as it was read
		if normalise_status(self.woocommerce_order.status) not in (seen_status, status):
			clear_status_push_due(self.sales_order)
			return
		if pulled and not self.sales_order.woocommerce_status_push_due:
			return

		if status:
			self.set_woocommerce_status(status)
		clear_status_push_due(self.sales_order)

	def set_woocommerce_status(self, status: str) -> None:
		"""
		Give the WooCommerce Order the status, and note it on the Sales Order
		"""
		if normalise_status(self.woocommerce_order.status) != status:
			self.woocommerce_order.status = status
			self.woocommerce_order.flags.ignore_permissions = True
			# The Sales Order has the status already, it needn't be pulled for it
			self.woocommerce_order.flags.created_by_sync = True
			self.woocommerce_order.save()

		# The date that WooCommerce gave back for the change is what the next pull compares with
		self.sales_order.db_set(
			{
				"woocommerce_status": status,
				"woocommerce_last_sync_hash": get_datetime(self.woocommerce_order.woocommerce_date_modified),
			},
			update_modified=False,
		)

	def insert_sales_order(self, new_sales_order: SyncedOrder, name: str | None) -> None:
		"""
		Insert the new Sales Order, named `name`, or by the naming series when None. The database keeps one per
		order that isn't cancelled (unique_order_index.py), and refuses another that a sync made meanwhile.
		"""
		try:
			new_sales_order.insert(set_name=name)
		except frappe.UniqueValidationError:
			if existing := find_sales_order(
				new_sales_order.woocommerce_server, new_sales_order.woocommerce_id
			):
				frappe.throw(
					_("WooCommerce order {0} has Sales Order {1} already").format(
						self.woocommerce_order.name, existing
					),
					frappe.UniqueValidationError,
				)
			raise

	def update_sales_order(self, actions: frozenset[str] = frozenset(), active: bool = False):
		"""
		Update the ERPNext Sales Order with fields from it's corresponding WooCommerce Order. A cancelled one
		is left as it is, unless the order came back (came_back): then it is amended, and a closed one opened
		again. `active` says the status is one of an order that is going on (is_active_status).
		"""
		if not self.woocommerce_order or not self.sales_order:
			return

		# Before anything is written: a sync that may commit commits when it takes a lock, and nothing of the
		# pull may be committed before all of it is done
		hold_tax_id_lock(self)

		# Asked before the new status is written over the one the Sales Order last saw
		came_back = self.came_back(active)
		if self.sales_order.docstatus == 2:
			# What is flagged on the cancelled Sales Order must not push its status back to WooCommerce
			self.sales_order.flags.created_by_sync = True
			if not came_back:
				# Its order isn't back in the shop, or no longer
				if self.sales_order.get(BACK_IN_SHOP_FIELD) == 1:
					self.sales_order.db_set(BACK_IN_SHOP_FIELD, 0, update_modified=False)
				return
			self.run_flagged(
				self.amend_sales_order,
				_("Back in WooCommerce, but the Sales Order could not be amended: {0}"),
				finance=True,
			)
			if self.sales_order.docstatus == 2:
				# The Sync Issues card counts its flag while the order is back (get_open_sync_issues)
				self.sales_order.db_set(BACK_IN_SHOP_FIELD, 1, update_modified=False)
				return

		wc_order_status = normalise_status(self.woocommerce_order.status)
		status_changed = normalise_status(self.sales_order.woocommerce_status) != wc_order_status
		values = {
			"woocommerce_status": wc_order_status,
			# Always note what was seen, so an unchanged WooCommerce Order isn't looked at again
			"woocommerce_last_sync_hash": get_datetime(self.woocommerce_order.woocommerce_date_modified),
		}
		if self.woocommerce_order.customer_note:
			values["woocommerce_customer_note"] = self.woocommerce_order.customer_note
		if payment_method := get_payment_method(self.woocommerce_order):
			values["woocommerce_payment_method"] = payment_method
		values["woocommerce_payment_method_id"] = get_payment_method_id(self.woocommerce_order)

		# Only the sync's own fields change, so they are written without a save of the submitted Sales
		# Order, which would validate it again and keep a Version of every pull
		self.sales_order.flags.created_by_sync = True
		self.sales_order.db_set(values, update_modified=False)

		# A tax ID added, changed or taken away in the shop
		follow_tax_id_change(self)

		if came_back and self.sales_order.status == "Closed":
			self.run_flagged(
				lambda: self.reopen_sales_order(wc_order_status),
				_("Back in WooCommerce, but the Sales Order could not be reopened: {0}"),
				finance=True,
			)

		# The lines of an order that is being cancelled or closed don't matter any more
		if self.sales_order.docstatus == 1 and not (status_changed and actions & ENDING_ACTIONS):
			self.run_flagged(
				self.update_sales_order_items, _("The lines could not be updated: {0}"), finance=True
			)
			self.sales_order.reload()

		# What a status means is done once, when it changes. Otherwise editing the note of an order would
		# undo a hold that was put on its Sales Order in ERPNext.
		if status_changed:
			# The shop's status is the latest change, and wins over one of the Sales Order still to be pushed
			clear_status_push_due(self.sales_order)
			self.run_status_actions(wc_order_status, actions, active)

	def create_sales_order(self, actions: frozenset[str]) -> None:
		"""
		Create an ERPNext Sales Order from the given WooCommerce Order
		"""
		if not self.woocommerce_order:
			return

		customer_docname = self.create_or_link_customer_and_address()
		if not customer_docname:
			frappe.log_error(
				"WooCommerce Sync",
				f"Failed to create/link customer for WC Order {self.woocommerce_order.woocommerce_id} ({self.woocommerce_order.name}). Aborting Sales Order creation.",
			)
			return
		self.create_missing_items()
		self.add_missing_prices()

		new_sales_order: SyncedOrder = frappe.new_doc("Sales Order")  # type: ignore
		self.set_customer_in_sales_order(new_sales_order)
		new_sales_order.woocommerce_id = self.woocommerce_order.woocommerce_id
		# The number the customer sees, which plugins can make differ from the id
		order_number = self.woocommerce_order.number or self.woocommerce_order.woocommerce_id
		new_sales_order.po_no = order_number
		if self.woocommerce_order.customer_note:
			new_sales_order.woocommerce_customer_note = self.woocommerce_order.customer_note

		new_sales_order.woocommerce_status = normalise_status(self.woocommerce_order.status)
		wc_server: WooCommerceServer = frappe.get_cached_doc(
			"WooCommerce Server", self.woocommerce_order.woocommerce_server
		)  # type: ignore

		new_sales_order.woocommerce_server = self.woocommerce_order.woocommerce_server
		if payment_method := get_payment_method(self.woocommerce_order):
			new_sales_order.woocommerce_payment_method = payment_method
		new_sales_order.woocommerce_payment_method_id = get_payment_method_id(self.woocommerce_order)
		new_sales_order.update(get_utm_values(self.woocommerce_order))
		created_date = str(self.woocommerce_order.woocommerce_date_created).split("T", 1)
		new_sales_order.transaction_date = created_date[0]
		delivery_after = 7 if wc_server.delivery_after_days is None else cint(wc_server.delivery_after_days)
		new_sales_order.delivery_date = frappe.utils.add_days(created_date[0], delivery_after)
		new_sales_order.company = wc_server.company
		new_sales_order.currency = self.woocommerce_order.currency

		if wc_server.enabled_shipping_methods and (
			shipping_lines := get_json_lines(self.woocommerce_order, "shipping_lines")
		):
			# A method without a rule is charged as WooCommerce charged it
			if shipping_rule := wc_server.get_shipping_rule(shipping_lines[0]):
				new_sales_order.shipping_rule = shipping_rule

		self.set_items_in_sales_order(new_sales_order)
		new_sales_order.woocommerce_last_sync_hash = self.woocommerce_order.woocommerce_date_modified
		new_sales_order.flags.ignore_mandatory = True
		new_sales_order.flags.created_by_sync = True
		# Named here rather than by a hook or a Sales Order class, which could clash with other apps and would
		# name the Sales Orders made by hand too. None leaves it to the naming series.
		self.insert_sales_order(new_sales_order, get_sales_order_name(wc_server, order_number))

		# Kept, but flagged for a person to look at. The buyer, the lines and the totals may make the invoice
		# wrong, so they hold it (has_open_finance_issue). The notes don't: the courier's phone, and an Item
		# without a price, as the line has the rate the shop charged.
		notes = [*self.phone_issues, *self.price_issues]
		totals_issue = self.check_totals(new_sales_order)
		issues = [*self.customer_issues, *(notes if self.flag_notes else []), *self.line_issues]
		if totals_issue:
			issues.append(totals_issue)
		if issues:
			new_sales_order.woocommerce_sync_issue = "; ".join(issues)
			new_sales_order.woocommerce_finance_issue = int(
				bool(self.customer_issues or self.line_issues or totals_issue)
			)
		new_sales_order.submit()

		new_sales_order.reload()
		new_sales_order.flags.created_by_sync = True
		if notes and not self.flag_notes:
			# Told in a comment, which holds nothing back. The numbers are as the customer typed them.
			new_sales_order.add_comment(
				"Comment", "<br>".join(frappe.utils.escape_html(note) for note in notes)
			)

		self.sales_order = new_sales_order
		try:
			if ACTION_HOLD in actions:
				self.hold_sales_order()
		except Exception:
			# The Sales Order is made, so a hold that fails must not undo it
			error_message = f"{frappe.get_traceback()}\n\nSales Order Data{new_sales_order.as_dict()!s}"
			frappe.log_error("WooCommerce Error", error_message)


def commit_order_sync() -> None:
	"""
	Commit what the sync of an order did, while it holds the order's lock (run_locked). A test rolls back
	instead.
	"""
	if frappe.in_test:
		return
	frappe.db.commit()  # nosemgrep: frappe-manual-commit


def get_payment_method(wc_order) -> str | None:
	"""
	The title of the payment method of an order, or its id when the title doesn't fit. A Sales Order keeps it
	for the person who books its payment.
	"""
	title = wc_order.payment_method_title
	if title and len(title) < PAYMENT_METHOD_LENGTH:
		return title
	return wc_order.payment_method or None


def get_payment_method_id(wc_order) -> str:
	"""
	The id of the order's payment gateway (bacs, przelewy24), which stays when the shop renames the gateway.
	Empty for an order made in wp-admin without a payment method.
	"""
	return cstr(wc_order.payment_method).strip()[:PAYMENT_METHOD_LENGTH]


def get_utm_values(wc_order) -> dict:
	"""
	ERPNext's UTM fields of a new Sales Order, from the attribution WooCommerce keeps on the order: where the
	buyer came from. Frappe's own map_trackers finds the UTM Source, Medium and Campaign by their slug and makes
	those that are missing, as a web form does. A value too long for its field is left out, and anything that
	fails is logged and leaves them all out: attribution must never fail an order.
	"""
	try:
		meta = json.loads(wc_order.get("meta_data") or "[]")
	except ValueError:
		return {}
	if not isinstance(meta, list):
		return {}
	values = {row.get("key"): row.get("value") for row in meta if isinstance(row, dict)}
	trackers = {}
	for tracker, key in ATTRIBUTION_META_KEYS.items():
		value = values.get(key)
		# WordPress keeps the text sanitised and HTML-escaped
		value = unescape_text(value.strip()) if isinstance(value, str) else None
		if value and len(value) <= UTM_LENGTH:
			trackers[tracker] = value
	if not trackers:
		return {}

	savepoint = "woocommerce_utm"
	frappe.db.savepoint(savepoint)
	try:
		mapped = map_trackers(trackers, create=True)
	except Exception as error:
		if is_transient_error(error):
			raise
		frappe.db.rollback(save_point=savepoint)
		frappe.log_error(
			"WooCommerce Error",
			f"{frappe.get_traceback()}\n\nThe order attribution of {wc_order.get('name')}: {trackers}",
		)
		return {}
	# It gives a record it has just made as the document, and one it found by its name
	return {tracker: getattr(value, "name", value) for tracker, value in mapped.items()}


def push_order_status(sales_order_name: str) -> None:
	"""
	Background job: set the WooCommerce Order of a Sales Order to the status that the server maps the
	status of the Sales Order to
	"""
	SynchroniseSalesOrder(sales_order_name=sales_order_name).push_status()


def find_sales_order(woocommerce_server: str, woocommerce_id) -> str | None:
	"""
	The Sales Order of a WooCommerce Order: the newest that isn't cancelled, else the newest cancelled one.
	So an order that was cancelled and amended is found by its amendment, and one that was cancelled in
	ERPNext isn't made again.
	"""
	sales_orders = frappe.get_all(
		"Sales Order",
		# The id is text in the table. Compared as a number, MariaDB would read every row.
		filters={"woocommerce_server": woocommerce_server, "woocommerce_id": cstr(woocommerce_id)},
		fields=["name", "docstatus"],
		order_by="creation desc",
	)
	return next(
		(row.name for row in sales_orders if row.docstatus < 2),
		sales_orders[0].name if sales_orders else None,
	)


def has_replacement(sales_order) -> bool:
	"""
	Whether a cancelled Sales Order has an amendment, or its order another Sales Order (find_sales_order), so
	its cancel isn't the order's
	"""
	if frappe.db.exists("Sales Order", {"amended_from": sales_order.name}):
		return True
	return find_sales_order(sales_order.woocommerce_server, sales_order.woocommerce_id) != sales_order.name


def get_sales_order_name(wc_server, order_number) -> str | None:
	"""
	The name of a new Sales Order, when its server names them by order number: the server's prefix and the
	number. None for the naming series: when the server doesn't, or when the name is taken (by another shop's
	order or a Sales Order made by hand) or isn't one Frappe takes.
	"""
	order_number = cstr(order_number).strip()
	if not (wc_server.get("name_sales_orders_by_number") and order_number):
		return None
	name = cstr(wc_server.get("sales_order_prefix")).strip() + order_number
	if len(name) > 140 or "<" in name or ">" in name or frappe.db.exists("Sales Order", name):
		return None
	return name


def wc_order_changed(woocommerce_date_modified, last_sync_hash) -> bool:
	"""
	Whether WooCommerce changed the order since it was last pulled or pushed. The hash is the
	`date_modified` WooCommerce had then, so both sides come from WooCommerce and the clock of
	ERPNext (or when the Sales Order was last saved) plays no part.
	"""
	if not last_sync_hash:
		return True
	return get_datetime(woocommerce_date_modified) > get_datetime(last_sync_hash)


def load_wc_order(woocommerce_order_name: str) -> WooCommerceOrder:
	"""
	Load the full WooCommerce Order, as the list view only has the fields it asked for
	"""
	wc_order: WooCommerceOrder = frappe.get_doc(
		{"doctype": "WooCommerce Order", "name": woocommerce_order_name}
	)  # type: ignore
	wc_order.load_from_db()

	if not wc_order.woocommerce_server or not wc_order.woocommerce_id:
		raise ValueError(
			f"WooCommerce Order {wc_order.name} is missing required fields: "
			f"server={wc_order.woocommerce_server}, id={wc_order.woocommerce_id}"
		)
	return wc_order


def describe_doc(doc) -> str:
	"""
	A document for an error log, which must not fail on a document that is half loaded
	"""
	if not doc:
		return ""
	try:
		return str(doc.as_dict())
	except Exception:
		return str(doc)


def get_names_of_wc_orders(
	date_time_from: datetime | str | None = None,
	status: list[str] | None = None,
	servers: list[str] | None = None,
) -> list[str]:
	"""
	The names of the WooCommerce Orders on all enabled servers, or on `servers`, that were modified after
	`date_time_from`, with one of the statuses. Orders whose Sales Order has seen that change already are left
	out. The completed ones among them that have no Sales Order wait for a WooCommerce Order Import, as the sync
	makes none for them, and are brought up.

	`date_time_from` is of ERPNext's clock (the cursor, when a sync was paused), so it is sent in UTC, which
	WooCommerce compares with `date_modified_gmt`: the shop's timezone may not be ERPNext's. The orders are read
	from ORDER_SYNC_OVERLAP before it. Those of the overlap are brought up for an import too, as the last run may
	have missed them, but only once (notify_orders_to_import).

	Raises when WooCommerce can't be reached, so an unreachable shop isn't taken for one without orders.
	"""
	filters = []
	if date_time_from:
		since = system_time_to_utc(date_time_from)
		filters.append(
			["WooCommerce Order", "date_modified_gmt", ">", to_wc_datetime(since - ORDER_SYNC_OVERLAP)]
		)
	if status:
		filters.append(["WooCommerce Order", "status", "in", status])

	records = WooCommerceOrder.get_list_of_records(
		{
			"doctype": "WooCommerce Order",
			"filters": filters,
			# The status and number tell the orders that wait for an import
			"fields": ["name", "status", "number"],
			# Which change of an order was brought up for an import (was_brought_up)
			"extra_wc_fields": ["date_modified_gmt"],
			"page_length": MAX_ORDERS_PER_SYNC,
			"servers": servers,
			"strict": True,
		}
	)
	bring_up_orders_to_import(records)
	return get_changed_order_names(records)


def bring_up_orders_to_import(records: list[dict]) -> None:
	"""
	Tell of the listed orders that wait for an import. A failure is logged, as it mustn't hold up the sync.
	"""
	# Imported here, as the import imports this module
	from woocommerce_conduit.tasks.order_import import notify_orders_to_import

	try:
		notify_orders_to_import(records)
	except Exception:
		frappe.log_error("WooCommerce Error", frappe.get_traceback())


def get_changed_order_names(records: list[dict]) -> list[str]:
	"""
	The names of the orders that changed since their Sales Order last saw them (the sync hash). The webhook
	syncs most orders before the hourly sync lists them, and those needn't be loaded again.
	"""
	ids_by_server = defaultdict(set)
	for record in records:
		server, order_id = get_domain_and_id_from_woocommerce_record_name(record["name"])
		ids_by_server[server].add(cstr(order_id))

	last_seen = {}
	for server, order_ids in ids_by_server.items():
		for row in frappe.get_all(
			"Sales Order",
			filters={"woocommerce_server": server, "woocommerce_id": ["in", list(order_ids)]},
			fields=["woocommerce_id", "woocommerce_last_sync_hash"],
		):
			if not row.woocommerce_last_sync_hash:
				continue
			key = (server, row.woocommerce_id)
			last_seen[key] = max(
				last_seen.get(key) or row.woocommerce_last_sync_hash, row.woocommerce_last_sync_hash
			)

	names = []
	for record in records:
		server, order_id = get_domain_and_id_from_woocommerce_record_name(record["name"])
		date_modified = record.get("woocommerce_date_modified")
		if not date_modified or wc_order_changed(date_modified, last_seen.get((server, cstr(order_id)))):
			names.append(record["name"])
	return names
