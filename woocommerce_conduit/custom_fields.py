import frappe

# The module of the fields, so uninstalling the app removes them
MODULE = "WooCommerce"

# A Customer's form shows its possible duplicates only when there are some (customer_duplicates.py)
HAS_POSSIBLE_DUPLICATES = (
	"eval:doc.__onload && doc.__onload.woocommerce_duplicates && doc.__onload.woocommerce_duplicates.length"
)
# A Customer's form shows its shops only when it has some: Frappe hides an empty read-only field only when a
# System Setting says so, and a Customer made by hand has none until a shop's order finds it
HAS_SHOPS = "eval:(doc.woocommerce_servers || []).length"


def _(text: str) -> str:
	"""Marks a label for translation. It is stored as it is, and Frappe translates it where it shows it."""
	return text


def get_customer_form_top() -> dict:
	"""
	Where the Customer's WooCommerce sections go: above ERPNext's first section, at the top of the tab it is on.
	From ERPNext 16.63 that is the Details tab, after an Overview tab that opens the form: at the top of the
	form they would be a tab of their own, and after the Overview tab below its dashboard, as Frappe moves a
	Section Break to the end of the section of the field it is inserted after (Meta.sort_fields). Before, the
	first section opened the form, and a field without insert_after goes to the top of it.
	"""
	if frappe.get_meta("Customer").has_field("details_tab"):
		return {"insert_after": "details_tab"}
	return {}


def get_custom_fields() -> dict[str, list[dict]]:
	"""
	The fields the app adds to ERPNext's doctypes, by doctype, each after the field it is inserted after. They
	are made on install and brought up to date after every migrate (install.py).
	"""
	return {
		# The shops an Item is linked to, on a tab of their own. No-copy, as each product is linked to one Item: a
		# Duplicate would be another Item of the same products, and ERPNext's Item Variant Settings, which list
		# every Item field that isn't no-copy, would copy a template's links over its variants' on every save
		# (install.remove_item_links_from_variant_fields).
		"Item": [
			{
				"fieldname": "woocommerce_tab",
				"label": _("WooCommerce"),
				"fieldtype": "Tab Break",
				"insert_after": "serial_no_series",
				"no_copy": 1,
				"module": MODULE,
			},
			{
				"fieldname": "woocommerce_servers",
				"fieldtype": "Table",
				"options": "Item WooCommerce Server",
				"insert_after": "woocommerce_tab",
				"no_copy": 1,
				"module": MODULE,
			},
		],
		# Above ERPNext's first section: the Customers that may be the same buyer, then the shops the Customer buys
		# in
		"Customer": [
			# The possible duplicates, in a section of their own so they take the whole width, shown only when
			# there are some. The others follow it, so only this one goes where get_customer_form_top says.
			{
				"fieldname": "woocommerce_duplicates_section",
				"fieldtype": "Section Break",
				**get_customer_form_top(),
				"depends_on": HAS_POSSIBLE_DUPLICATES,
				"print_hide": 1,
				"module": MODULE,
			},
			{
				"fieldname": "woocommerce_duplicates",
				"label": _("Possible Duplicates"),
				"fieldtype": "HTML",
				"insert_after": "woocommerce_duplicates_section",
				"depends_on": HAS_POSSIBLE_DUPLICATES,
				"print_hide": 1,
				"module": MODULE,
			},
			{
				"fieldname": "woocommerce_section",
				"fieldtype": "Section Break",
				"print_hide": 1,
				"insert_after": "woocommerce_duplicates",
				"module": MODULE,
			},
			# A row per shop and identifier, which the order sync finds the Customer by and adds (order_customer.py),
			# and which a merge moves to the Customer it keeps (customer_duplicates.py). No-copy, so a Duplicate
			# isn't another Customer of the same accounts.
			{
				"fieldname": "woocommerce_servers",
				"label": _("WooCommerce"),
				"fieldtype": "Table",
				"options": "Customer WooCommerce Server",
				"description": _(
					"The shops this Customer buys in, and how each knows it. The order sync adds them, and a merge"
					" moves those of the merged Customer here."
				),
				"read_only": 1,
				"no_copy": 1,
				"print_hide": 1,
				"depends_on": HAS_SHOPS,
				"insert_after": "woocommerce_section",
				"module": MODULE,
			},
		],
		# The person an order was shipped to for its buyer, a gift's recipient say, whose Contact is at the order's
		# shipping Address (order_customer.py)
		"Contact": [
			{
				"fieldname": "woocommerce_recipient",
				"label": _("Parcel Recipient"),
				"fieldtype": "Check",
				"description": _(
					"Someone an order was shipped to for its buyer. The duplicate review leaves this Contact out,"
					" and the order sync never takes it for a buyer."
				),
				"insert_after": "is_primary_contact",
				"module": MODULE,
			},
		],
		# The WooCommerce order a Sales Order was made from, and what the sync saw of it. All of them are no-copy:
		# a Duplicate (and Auto Repeat) leaves them out, as the copy is a new order, not the shop's, which would
		# otherwise be synced and found as the order's Sales Order. An amendment is the order's still, and Amend
		# copies them, the form's (`from_amend`) and `amend_sales_order` (`frappe.copy_doc`) alike.
		"Sales Order": [
			{
				"fieldname": "woocommerce_customer_note",
				"label": _("WooCommerce Customer Note"),
				"fieldtype": "Small Text",
				"read_only": 1,
				"allow_on_submit": 1,
				"no_copy": 1,
				"width": "100",
				"insert_after": "amended_from",
				"module": MODULE,
			},
			{
				"fieldname": "woocommerce_sync_issue",
				"label": _("WooCommerce Sync Issue"),
				"fieldtype": "Small Text",
				"depends_on": "eval:doc.woocommerce_sync_issue",
				"read_only": 1,
				"allow_on_submit": 1,
				"no_copy": 1,
				"insert_after": "woocommerce_customer_note",
				"module": MODULE,
			},
			# Whether a flag that may make the invoice wrong (its buyer, tax ID, lines, prices, VAT or totals) was
			# raised since a person last marked the flags dealt with: apps that invoice the Sales Order wait for
			# those only (order_status.has_open_finance_issue). Every flag says its kind (flag_sales_order_issue).
			{
				"fieldname": "woocommerce_finance_issue",
				"label": _("Sync Issue Holds the Invoice"),
				"fieldtype": "Check",
				"depends_on": "eval:doc.woocommerce_finance_issue",
				"read_only": 1,
				"allow_on_submit": 1,
				"no_copy": 1,
				"print_hide": 1,
				"insert_after": "woocommerce_sync_issue",
				"module": MODULE,
			},
			# Who marked the flag as dealt with, and when (mark_sync_issue_checked). A new flag clears them.
			{
				"fieldname": "woocommerce_sync_issue_checked_by",
				"label": _("Sync Issue Checked By"),
				"fieldtype": "Link",
				"options": "User",
				"depends_on": "eval:doc.woocommerce_sync_issue_checked_on",
				"read_only": 1,
				"allow_on_submit": 1,
				"no_copy": 1,
				"print_hide": 1,
				"insert_after": "woocommerce_finance_issue",
				"module": MODULE,
			},
			{
				"fieldname": "woocommerce_sync_issue_checked_on",
				"label": _("Sync Issue Checked On"),
				"fieldtype": "Datetime",
				"depends_on": "eval:doc.woocommerce_sync_issue_checked_on",
				"read_only": 1,
				"allow_on_submit": 1,
				"no_copy": 1,
				"print_hide": 1,
				"insert_after": "woocommerce_sync_issue_checked_by",
				"module": MODULE,
			},
			{
				"fieldname": "woocommerce_server",
				"label": _("WooCommerce Server"),
				"fieldtype": "Link",
				"options": "WooCommerce Server",
				"hidden": 1,
				"read_only": 1,
				"no_copy": 1,
				"print_hide": 1,
				"insert_after": "woocommerce_sync_issue_checked_on",
				"module": MODULE,
			},
			{
				"fieldname": "woocommerce_id",
				"label": _("WooCommerce ID"),
				"fieldtype": "Data",
				"hidden": 1,
				"read_only": 1,
				"search_index": 1,
				"no_copy": 1,
				"print_hide": 1,
				"insert_after": "woocommerce_server",
				"module": MODULE,
			},
			{
				"fieldname": "woocommerce_status",
				"label": _("WooCommerce Status"),
				"fieldtype": "Data",
				"hidden": 1,
				"read_only": 1,
				"allow_on_submit": 1,
				"no_copy": 1,
				"print_hide": 1,
				"insert_after": "woocommerce_id",
				"module": MODULE,
			},
			{
				"fieldname": "woocommerce_payment_method",
				"label": _("WooCommerce Payment Method"),
				"fieldtype": "Data",
				"read_only": 1,
				"allow_on_submit": 1,
				"no_copy": 1,
				"print_hide": 1,
				"insert_after": "woocommerce_status",
				"module": MODULE,
			},
			{
				# The gateway's id (bacs, przelewy24), which stays when the shop renames the gateway, for the apps
				# that book an order's payment by its gateway
				"fieldname": "woocommerce_payment_method_id",
				"label": _("WooCommerce Payment Method ID"),
				"fieldtype": "Data",
				"read_only": 1,
				"allow_on_submit": 1,
				"no_copy": 1,
				"print_hide": 1,
				"insert_after": "woocommerce_payment_method",
				"module": MODULE,
			},
			{
				# The tax ID the order was placed with (the Customer Field Map's tax_id row), empty when it has
				# none, for the apps that invoice it: an order without one is a private purchase, whatever the
				# Customer. The sync never puts such an order on a Customer with a tax ID (order_customer.py).
				"fieldname": "woocommerce_tax_id",
				"label": _("WooCommerce Tax ID"),
				"fieldtype": "Data",
				"description": _("The tax ID the order was placed with, empty when it has none"),
				"read_only": 1,
				"no_copy": 1,
				"print_hide": 1,
				"insert_after": "woocommerce_payment_method_id",
				"module": MODULE,
			},
			{
				# The Contact of the person the order is shipped to when it isn't the buyer, a gift's recipient
				# (set_recipient_contact), for the parcel's label. Empty when the order ships to the buyer. Not
				# no-copy, as ERPNext's mapper copies no such field to the Delivery Note, which has it too; a
				# Duplicate takes it with the shipping Address it belongs to.
				"fieldname": "woocommerce_recipient_contact",
				"label": _("Parcel Recipient"),
				"fieldtype": "Link",
				"options": "Contact",
				"depends_on": "eval:doc.woocommerce_recipient_contact",
				"read_only": 1,
				"no_copy": 0,
				"print_hide": 1,
				"insert_after": "woocommerce_tax_id",
				"module": MODULE,
			},
			{
				"fieldname": "woocommerce_last_sync_hash",
				"label": _("WooCommerce Last Sync Hash"),
				"fieldtype": "Datetime",
				"hidden": 1,
				"read_only": 1,
				"allow_on_submit": 1,
				"no_copy": 1,
				"print_hide": 1,
				"insert_after": "woocommerce_payment_method",
				"module": MODULE,
			},
			# The status the Sales Order has now is still to be pushed to the shop (order_status.py): set when a
			# person's change gives it a status the map pushes, cleared once it is pushed, or the shop gave the
			# order another status. Written without the Sales Order's hooks and modified. An amendment, which
			# copies no-copy fields too, starts without it (reset_status_push_due). Since when it is owed is in
			# woocommerce_status_push_due_since, below.
			{
				"fieldname": "woocommerce_status_push_due",
				"label": _("WooCommerce Status Push Due"),
				"fieldtype": "Check",
				"hidden": 1,
				"read_only": 1,
				"allow_on_submit": 1,
				"no_copy": 1,
				"print_hide": 1,
				"search_index": 1,
				"insert_after": "woocommerce_last_sync_hash",
				"module": MODULE,
			},
			# Since when the push is owed and could be tried: set with the flag, cleared with it, and moved on while
			# the push can't be tried (status_push.py). How long a cancel waits for an amendment and how long a
			# push is tried are counted from it.
			{
				"fieldname": "woocommerce_status_push_due_since",
				"label": _("WooCommerce Status Push Due Since"),
				"fieldtype": "Datetime",
				"hidden": 1,
				"read_only": 1,
				"allow_on_submit": 1,
				"no_copy": 1,
				"print_hide": 1,
				"insert_after": "woocommerce_status_push_due",
				"module": MODULE,
			},
			# The order's tax ID a pull last followed or flagged, or that a person's amendment for another Customer
			# decided about, normalised, `-` for none (customer_tax_id.follow_tax_id_change): a pull acts on a
			# change of the order's tax ID once. Empty on the Sales Orders made before it, where
			# woocommerce_tax_id stands in for it.
			{
				"fieldname": "woocommerce_tax_id_followed",
				"label": _("WooCommerce Tax ID Followed"),
				"fieldtype": "Data",
				"hidden": 1,
				"read_only": 1,
				"no_copy": 1,
				"print_hide": 1,
				"insert_after": "woocommerce_status_push_due_since",
				"module": MODULE,
			},
			# A cancelled Sales Order whose order is back in the shop, which the sync couldn't amend, while the
			# order stays back (update_sales_order): the Sync Issues card counts its flag then
			{
				"fieldname": "woocommerce_back_in_shop",
				"label": _("Back in WooCommerce"),
				"fieldtype": "Check",
				"hidden": 1,
				"read_only": 1,
				"no_copy": 1,
				"print_hide": 1,
				"insert_after": "woocommerce_tax_id_followed",
				"module": MODULE,
			},
		],
		# The product and the line of the WooCommerce order a row was made from, which only the sync writes
		"Delivery Note": [
			{
				# The Sales Order's parcel recipient, which ERPNext's mapper copies, as the field has the same
				# name: who the shipping service names on the label, at the shipping Address. A person may pick
				# another Contact, or empty it to ship to the buyer.
				"fieldname": "woocommerce_recipient_contact",
				"label": _("Parcel Recipient"),
				"fieldtype": "Link",
				"options": "Contact",
				"print_hide": 1,
				"insert_after": "shipping_address",
				"module": MODULE,
			},
		],
		"Sales Order Item": [
			{
				"fieldname": "woocommerce_id",
				"label": _("WooCommerce Product ID"),
				"fieldtype": "Data",
				"read_only": 1,
				"no_copy": 1,
				"insert_after": "item_code",
				"module": MODULE,
			},
			{
				"fieldname": "woocommerce_line_item_id",
				"label": _("WooCommerce Line Item ID"),
				"fieldtype": "Data",
				"read_only": 1,
				"no_copy": 1,
				"insert_after": "woocommerce_id",
				"module": MODULE,
			},
		],
	}
