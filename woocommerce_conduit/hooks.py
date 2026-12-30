app_name = "woocommerce_conduit"
app_title = "WooCommerce Conduit"
app_publisher = "Karol Parzonka"
app_description = "Connect your WooCommerce site to Frappe"
app_email = "me@pondi.dev"
app_license = "gpl-3.0"
app_logo_url = "/assets/woocommerce_conduit/images/woocommerce-logo.svg"
app_home = "/desk/woocommerce"

required_apps = ["erpnext"]

# Each item in the list will be shown as an app in the apps page
add_to_apps_screen = [
	{
		"name": app_name,
		"logo": "/assets/woocommerce_conduit/images/woocommerce-logo.svg",
		"title": "WooCommerce",
		"route": app_home,
	}
]

doctype_js = {
	"Customer": "public/js/customer.js",
	"Item": "public/js/item.js",
	"Sales Order": "public/js/sales_order.js",
}

# Installation
# ------------

after_install = "woocommerce_conduit.install.set_up"
after_migrate = "woocommerce_conduit.install.set_up"

# Testing
# -------

# The tests refuse a site that sets integrations_live (one that calls real services, as production does), unless
# the live tests run, and write no Error Logs, which no rollback undoes
before_tests = "woocommerce_conduit.tests.before_tests"

# Document Events
# ---------------

doc_events = {
	# The Customers that may be the same buyer, and what a merge keeps, also one made with Rename
	# A tax ID given or merged in never puts orders placed without it on a company's Customer
	"Customer": {
		"onload": "woocommerce_conduit.tasks.customer_duplicates.add_possible_duplicates",
		"validate": "woocommerce_conduit.tasks.customer_tax_id.validate_tax_id_change",
		"before_rename": [
			"woocommerce_conduit.tasks.customer_tax_id.validate_merge",
			"woocommerce_conduit.tasks.customer_duplicates.remember_kept_customer_name",
		],
		"after_rename": "woocommerce_conduit.tasks.customer_duplicates.record_merge",
	},
	"Sales Order": {
		# The stock it reserves, which needs no Stock Ledger Entry: when it is submitted or cancelled, its lines
		# change, or its status does (closed, re-opened), which ERPNext writes with db_set
		# The status push, which sees the status changes ERPNext makes with db_set too
		"on_change": [
			"woocommerce_conduit.tasks.stock_update.update_stock_levels_for_woocommerce_item",
			"woocommerce_conduit.tasks.order_status.enqueue_status_push_from_hook",
		],
		# One Sales Order per WooCommerce order that isn't cancelled, which the database keeps too: a person who
		# makes another gets told which one the order has
		"validate": [
			"woocommerce_conduit.unique_order_index.validate_one_sales_order_per_order",
			# Only the app writes its flag: a form opened before a flag doesn't write its old values back
			"woocommerce_conduit.tasks.order_status.keep_sync_issue",
			# A person's amendment for another Customer is placed with that Customer's tax ID
			"woocommerce_conduit.tasks.customer_tax_id.take_customer_tax_id",
		],
		"before_update_after_submit": "woocommerce_conduit.tasks.order_status.keep_sync_issue",
		# An amendment owes none of the status pushes of the Sales Order it amends, and one of a Sales Order whose
		# order is cancelled in the shop is flagged, as it pushes none
		"before_insert": [
			"woocommerce_conduit.tasks.order_status.reset_status_push_due",
			"woocommerce_conduit.tasks.order_status.flag_amendment_of_cancelled_order",
		],
		# A Sales Order a person deletes stays deleted: the sync doesn't make it again
		"after_insert": "woocommerce_conduit.tasks.deleted_orders.forget_deleted_order",
		"on_trash": "woocommerce_conduit.tasks.deleted_orders.record_deleted_sales_order",
	},
	# One primary shop per Item, and one Item per product
	"Item": {
		"validate": [
			"woocommerce_conduit.tasks.sync_items.validate_primary_connection",
			"woocommerce_conduit.tasks.sync_items.validate_unique_connections",
		],
	},
	"Item Price": {
		"on_update": "woocommerce_conduit.tasks.sync_item_prices.update_item_price_for_woocommerce_item_from_hook",
		# A deleted sale price ends the sale in the shop
		"on_trash": "woocommerce_conduit.tasks.sync_item_prices.update_item_price_for_woocommerce_item_from_hook",
	},
	# A warning when ERPNext starts writing the rates of the shop's orders over the shop's prices
	"Stock Settings": {
		"validate": "woocommerce_conduit.tasks.sync.warn_of_price_updates",
	},
	# Every stock movement and its reversal, whichever document makes it
	"Stock Ledger Entry": {
		"on_submit": "woocommerce_conduit.tasks.stock_update.update_stock_levels_from_ledger",
	},
}

# Extension Hooks (for other apps)
# --------------------------------
# Adjust the stock values pushed to WooCommerce, e.g. to take backorders when a supplier has stock.
# Declare in the other app's hooks.py:
#
# woocommerce_stock_values = ["supplier_app.stock.adjust_woocommerce_stock"]
#
# def adjust_woocommerce_stock(item, wc_server, bins, stock_values) -> dict | None:
# 	if stock_values["stock_quantity"] <= 0 and supplier_has_stock(item.name):
# 		return {**stock_values, "backorders": "notify"}
#
# Return the values to push, or None to keep them. Only WooCommerce Product writable_fields are written.
# A disabled Item isn't passed to the methods: it goes as no stock and no backorders.
# Call woocommerce_conduit.tasks.stock_update.enqueue_stock_update(item_code) to push again when the
# data the method reads changes.
#
# Change a value of the Item Field Map before it is set, e.g. a number with a decimal comma, which Frappe
# would read without its comma (12,5 as 125). Declare in the other app's hooks.py:
#
# woocommerce_field_transforms = {"Decimal comma": "my_app.woocommerce.decimal_comma"}
#
# def decimal_comma(value, row, record):
# 	return value.replace(",", ".") if isinstance(value, str) else value
#
# The name can then be picked in a map row's Transform. The method gets the value the row's JSONPath found,
# as WooCommerce has it (HTML-escaped text is unescaped afterwards), the row, and the record the path ran
# on. It returns the value to set, or None to leave the field as it is.

# Who a Polish NIP belongs to, for turning a Customer into a company and checking a company's order. Declare in
# the app that knows the registries:
#
# woocommerce_company_registry = ["polish_app.registry.look_up"]
#
# def look_up(nip: str) -> dict | None:
# 	return {"status": "found", "source": "GUS", "name": ..., "address_line1": ..., "pincode": ...,
# 		"city": ..., "territory": ..., "ended": the day it closed, or None}
#
# `status` is found, not_found or unavailable (company_registry.py). Return None to leave it to the next
# method. It runs in web requests and order syncs, so keep its timeouts short.

# When a Customer made a company in place takes its open Sales Orders with it (company_customer.py), each gets its
# name, tax ID and address without a save, and then runs the event `woocommerce_buyer_changed`. An app that made
# something of the Sales Order with the old buyer on it can make it again:
#
# doc_events = {"Sales Order": {"woocommerce_buyer_changed": "my_app.orders.on_buyer_changed"}}

# Scheduled Tasks
# ---------------

scheduler_events = {
	# Prices and stock are pushed when they change; these are the safety net
	"daily_long": [
		"woocommerce_conduit.tasks.sync_item_prices.run_item_price_sync_in_background",
		"woocommerce_conduit.tasks.stock_update.update_stock_levels_for_all_enabled_items_in_background",
	],
	# Products are pulled once, when an order needs them (or from the Sync buttons), not on a schedule
	"hourly_long": [
		"woocommerce_conduit.tasks.sync_sales_orders.sync_woocommerce_orders_modified_since",
	],
	"cron": {
		# The orders that should have a Sales Order and have none, as their sync failed, on the long queue
		"*/15 * * * *": [
			"woocommerce_conduit.tasks.unsynced_orders.enqueue_unsynced_order_retry",
		],
		# The status pushes that failed or were lost, and those of Sales Orders cancelled for good
		"*/10 * * * *": [
			"woocommerce_conduit.tasks.status_push.push_due_statuses",
		],
	},
}

# Automatically update python controller files with type annotations for this app.
export_python_type_annotations = True
