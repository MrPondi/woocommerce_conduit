# Roadmap

What is still to be built in woocommerce_conduit, by area. Each entry says why it matters and where to start. Priorities follow the one shop it runs for, kosiarkiluba.pl (a 3-person company, Poland only, whose staff move their work to ERPNext): an entry marked low priority matters little there. When you find something to do later, add it here (see CLAUDE.md), and remove the entry in the commit that does it.

woocommerce_fusion ([dvdl16/woocommerce_fusion](https://github.com/dvdl16/woocommerce_fusion)) has a working version of several of these. Port the idea, not the code, as the sync classes differ.

## Orders and accounting

### Price writes from documents made by hand

The sync's own documents write no Item Prices (`without_item_price_writes`), but the invoices, deliveries and returns people make from a synced Sales Order follow Stock Settings, and carry the shop's Price List. With "Update existing Price List Rate" ticked (it isn't here), each of their lines writes what the customer paid over the Item's price in that list, after a sale or coupon too, and the daily push sends it to the shop as the regular price. "Auto insert Item Price if missing" only gives an Item without a price one, which the order sync now takes from the shop first. The server form could warn while Update existing Price List Rate is ticked and the server pushes prices, or a Stock Settings hook when someone ticks it.

Start at: `WooCommerceServer.onload`, `woocommerce_server.js` (`refresh`), ERPNext's `insert_item_price`.

## Items

### Update Item from WooCommerce shows what changes

**Low priority for kosiarkiluba.pl:** The shop has one variable product, and its Item Field Map is empty.

The Item form's Update Item from WooCommerce button, and Sync on the WooCommerce Product form, overwrite the Item's name, image, tax template and mapped fields with its primary product's after a confirm that doesn't say what changes, and on a template ERPNext then copies the Item Variant Settings fields to all its variants. Update Linked Items shows each value before it is written, and keeps a template in step with its variants. The buttons could open that review for their one Item.

Start at: `public/js/item.js`, `sync_item_from_woocommerce`, `SynchroniseItem.update_item`, `tasks/linked_item_update.py`.

### A notice of Items without a price

The price push leaves out an Item with no price in the server's Price List today (deleted, past its Valid Upto, or never set), so the shop keeps selling it at the last price ERPNext sent. That stays: WooCommerce can't sell a product with an empty regular price, so a price deleted by mistake would take it off sale at once. An Item with no price at all in the list takes the shop's again when it is next ordered (`add_missing_prices`), but one whose price is past its Valid Upto keeps it, and an Item nobody orders stays without. Nobody is told. Decided: the daily push sends the System Managers one bell notice per shop naming the linked Items it left out, as `notify_orders_to_import` does for the orders waiting for an import. Work them out once in `run_item_price_sync_in_background`, not in each batch job, with the same conditions as `get_connections` (a disabled Item only with `sync_prices_for_disabled_items`).

Start at: `SynchroniseItemPrice.get_erpnext_item_prices` (the connections without a rate), `run_item_price_sync_in_background`, `order_import.notify_orders_to_import`.

## Configuration

### Roles beyond System Manager

**Low priority for kosiarkiluba.pl:** A 3-person company, whose people are System Managers.

Every doctype of the app is for System Manager only. A Sales User doesn't get the Sales Order's WooCommerce Order button, which checks read access, an Item Manager can't open the product from the Item's WooCommerce tab, and neither can pick a WooCommerce Server in a filter. Fusion gives read and write on WooCommerce Order to Sales User and Sales Manager, on WooCommerce Product to Item Manager and the Stock roles, and select on WooCommerce Server to all of them. Mind that writing a WooCommerce Order pushes its status to the shop. Mind also that the list views pass the request's arguments to `get_list_of_records` as they come, so whoever can read a list can set `endpoint`, `extra_wc_fields` and `servers`, and read any endpoint of the shop, its customers say, with the server's keys. Drop those from the desk's arguments before the lists go to other roles.

Start at: the `permissions` of `woocommerce_order.json`, `woocommerce_product.json` and `woocommerce_server.json`.

## Desk

### A WooCommerce workspace

The app opens on the WooCommerce Server list. Fusion has a workspace with its servers, orders, products and logs. Conduit's could have the servers and settings, the WooCommerce Orders and Products, the Integration Requests of the WooCommerce service, and a count of the Sales Orders with a `woocommerce_sync_issue`, which wait for a person.

Start at: Fusion's `workspace/woocommerce/woocommerce.json`, `app_home` and `add_to_apps_screen` in `hooks.py`.

### A flag a person has dealt with

`Sales Order.woocommerce_sync_issue` is read-only, so a flag stays once a person has checked it. A Customer-name flag raised by a typo in the order's name, where the buyer is the Customer's own person, is then invoiced as it is, and still reads as something to check. The workspace's count of flagged Sales Orders would count it for good. A way to mark a flag as dealt with, keeping who did it and when, would leave it out.

Start at: `woocommerce_sync_issue` in `custom_fields.py`, `SalesOrderStatusMixin.flag_sync_issue`, `public/js/sales_order.js`.

## Testing and documentation

### Integration tests against a real WooCommerce

The tests mock WooCommerce, so API behaviour is only checked by hand: what a batch update of a variation or an order answers, or how filters and `_fields` combine. Fusion's CI runs WordPress Playground with WooCommerce behind Caddy (`wp_woo_blueprint.json`, `wp_woo_caddy`, `.github/workflows/ci.yml`, `tasks/test_integration_helpers.py`).

### Setup and usage documentation

**Low priority for kosiarkiluba.pl:** The few people who set the shop up don't need a guide.

A guide for users rather than developers: how to connect a shop (API keys, the four order webhooks and their secret), Pause Order Sync while the Items are set up, and the maps. Fusion's `docs/` (vitepress) is a model.

## Not planned

Left out because kosiarkiluba.pl doesn't need them. Bring one back here, with why, if another shop does.

- **Refunds pushed from ERPNext, and refunds made before ERPNext saw an order.** The shop has made no WooCommerce refund since 2025, and the rare one is handled by hand. The Order Import still flags an order with refunds and makes no invoice for it.
- **Shipping Rules valid for some countries.** The shop ships only to Poland and maps its shipping methods to no Shipping Rule.
- **Order reads without the meta the sync doesn't need.** An order is about 9 KB, 5 KB of it meta, at 50 to 150 orders a month.
- **Telling a shop that is down, or whose REST API is off, apart in the credentials check.** It is a one-time setup step.
- **Open in WooCommerce on the forms** (the order or product in wp-admin). The staff work in ERPNext.
- **Refusing changes that make the shop's Price List unusable** (disabling it, unticking Selling, limiting its countries). A 3-person company knows which list the shop uses.
