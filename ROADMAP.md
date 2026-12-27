# Roadmap

What is still to be built in woocommerce_conduit, by area. Each entry says why it matters and where to start. Priorities follow the one shop it runs for, kosiarkiluba.pl (a 3-person company, Poland only, whose staff move their work to ERPNext): an entry marked low priority matters little there. When you find something to do later, add it here (see CLAUDE.md), and remove the entry in the commit that does it.

woocommerce_fusion ([dvdl16/woocommerce_fusion](https://github.com/dvdl16/woocommerce_fusion)) has a working version of several of these. Port the idea, not the code, as the sync classes differ.

## Items

### Update Item from WooCommerce shows what changes

**Low priority for kosiarkiluba.pl:** The shop has one variable product, and its Item Field Map is empty.

The Item form's Update Item from WooCommerce button, and Sync on the WooCommerce Product form, overwrite the Item's name, image, tax template and mapped fields with its primary product's after a confirm that doesn't say what changes, and on a template ERPNext then copies the Item Variant Settings fields to all its variants. Update Linked Items shows each value before it is written, and keeps a template in step with its variants. The buttons could open that review for their one Item.

Start at: `public/js/item.js`, `sync_item_from_woocommerce`, `SynchroniseItem.update_item`, `tasks/linked_item_update.py`.

## Orders

### Order edits after sync, both ways (before go-live)

**Before go-live:** the user plans the two-way sync of order edits before kosiarkiluba.pl's orders go through ERPNext (review finding R-09, 2026-12-16).

What a pull writes into an existing Sales Order today (`update_sales_order` in `tasks/sync_sales_orders.py`): the order's status (and what its row of the Order Status Map does when it changes), the customer note, the payment method's title and id, the sync hash, and the lines while nothing is delivered or invoiced (`update_sales_order_items`, Update Items, flagged after that). A tax ID added or changed is followed, and one taken away flagged (`follow_tax_id_change`). Everything else of the order is read only when its Sales Order is made:

- **Addresses.** The billing and shipping Address, the Contact and the parcel's recipient are set on create only (`set_customer_in_sales_order` in `tasks/order_customer.py`). A customer who phones to change the delivery address, or staff who fix a postcode in wp-admin, change nothing in ERPNext and nothing says so: the Delivery Note, the Shipment and the courier's label go to the old address. The user's answer is "it depends", so a pull should not follow the change by itself: compare the order's billing and shipping blocks with the Sales Order's Addresses (as `get_address_key` compares them) and flag the block that changed, for whoever ships or invoices. A button on the flagged Sales Order then takes the new address (an Address found or made as for a new order, `customer_address`, `shipping_address_name` and the recipient Contact), usable while nothing is delivered or invoiced.
- **Shipping and fees.** A pull doesn't update the charges, and when the lines are the same it doesn't check the totals either, so a shipping cost or fee changed in wp-admin is neither followed nor flagged. Charges are built once (`build_charges`, or the Shipping Rule).
- **Refunds, whole or in part.** Not synced either way: refunds stay by hand in the shop (see Not planned). A refund changes no Sales Order, and the Order Import flags an order with refunds.
- **ERPNext's edits to the shop.** Only the status goes from ERPNext to the shop. A line, address or charge changed on the Sales Order stays in ERPNext.

Points to settle: which edits each side owns once ERPNext is where the staff work, which a pull flags rather than follows, and whether ERPNext's line and address edits go back to the shop's order.

Start at: `update_sales_order` in `tasks/sync_sales_orders.py`, `set_customer_in_sales_order` and `get_address_key` in `tasks/order_customer.py`, `update_sales_order_items` and `build_charges` in `tasks/order_lines.py`.

### Shipping as lines of the Sales Order

**On hold:** the user put it aside on 2026-12-13. It waits on the open questions below.

Asked by polish_payments (its ROADMAP.md, "Changes asked of woocommerce_conduit"). Today shipping and fees are Actual charges on the freight (or fee) account, with their VAT split across the goods' rates by each rate's share (`build_charges`, `get_vat_shares`, `split_vat_by_share`), or charged by a Shipping Rule. polish_payments wants them on item lines instead: a shipping Item (a service, not stocked), one line per VAT rate of the goods, each with that rate's Item Tax Template, together what the shop charged. Then an invoice's items add up to its total, and its fiscal receipt shows the shipping and its VAT as lines. polish_payments would refuse to print an invoice that has charges.

ksef_bridge's ROADMAP.md says the opposite: shipping stays as charges, and ksef_bridge turns them into FA(3) lines itself. The two plans have to agree first.

kosiarkiluba.pl's last 300 orders (read 2026-12-13):

- one shipping line each, mostly free (DHL, InPost), 31 at 20 zł ("Kurier małe paczki"), and two typed in wp-admin;
- no fees;
- no WooCommerce tax;
- no Shipping Rule in the Shipping Method Map.

Points to settle:

- **One Item per VAT rate,** set on the WooCommerce Server (Item Tax Template → Item), or one Item for every rate. ERPNext's Update Items takes a new row's template from its Item or Item Group (`set_order_defaults`), and the fiscal printer refuses a name it has sold at another VAT rate. Both favour one Item per rate.
- **The Shipping Method Map and its Shipping Rules:** remove them, map each method to an Item, or keep the rules (an order with a rule keeps a charge).
- **Fees:** as lines on the same Items, with the fee's name as the description. A negative fee would be flagged, as ERPNext refuses negative rates.
- **Sales Orders made before:** leave them, flag the open ones, or convert those not yet invoiced.
- **Update Items:** the shipping lines need a key, like `woocommerce_line_item_id`, so that `lines_match` and `update_sales_order_items` keep them in step when the goods change.

Start at: `order_lines.py` (`set_items_in_sales_order`, `build_charges`, `update_sales_order_items`), `WooCommerceServer.get_shipping_rule`.

### A Customer that can't be made fails the sync out loud

`create_sales_order` logs and returns quietly when `create_or_link_customer_and_address` finds no Customer (an account without an email), so Create Sales Order on the WooCommerce Order form ends without a Sales Order and without saying why. `retry_unsynced_orders` tries such an order again and tells the System Managers after an hour, and the Error Log has the reason, but the person who clicked doesn't see it. Raising instead would show it on the form, fail the job, and fail an Order Import's order as it does now (`OrderImport` throws when no Sales Order was made).

Start at: `SynchroniseSalesOrder.create_sales_order` in `tasks/sync_sales_orders.py`, `create_or_link_customer_and_address` in `tasks/order_customer.py`.

### A pull that failed for the moment is tried again

A step of the order sync that fails because the job can't go on now (`is_transient_error`: a lock that timed out, a job out of time, a lost connection) fails the job with nothing of the pull committed, rather than flagging the Sales Order for what isn't its problem. Frappe's job runner tries a deadlock or a lock wait timeout again, up to 5 times, but not the others. Their order is pulled again only on its next change: the hourly sync's cursor has moved on, and `retry_unsynced_orders` lists only orders without a Sales Order, or back in the shop on a cancelled one. An order's change can so wait in the shop, unseen, until it changes again. A failed job could enqueue the order's sync again after a while (once, with `enqueue_unless_queued`), or the retry pass could also list orders whose `date_modified` is newer than their Sales Order's sync hash.

Start at: `run_locked` in `tasks/sync_sales_orders.py`, `retry_unsynced_orders_of_server` in `tasks/unsynced_orders.py`.

### A finance flag raised again after it was dealt with

A flag whose text the Sales Order has already is added again by nothing (`add_issue`), so it doesn't clear a person's mark or hold the invoice again (`has_open_finance_issue`). That is right for the conditions a pull finds again on every pull, lines changed after delivery: once a person dealt with them, they stay dealt with. (A tax ID that changed is acted on once, `woocommerce_tax_id_followed`.) But some flags are raised once per change of the order's status, so the same text is a new occurrence: an order reopened a second time ("Back in WooCommerce as processing, so it was reopened"), or cancelled after it was invoiced a second time. Today polish_payments' own checks mostly cover these (such an order is invoiced, closed, or not paid in full). Those call sites could pass that the flag is new, so it opens again.

Start at: `add_issue` and `get_flag_values` in `tasks/order_status.py`, `reopen_sales_order`, `cancel_sales_order`.

### Retry an unavailable registry

A company's order whose registry couldn't be asked is flagged and waits for a person, though the registry is usually back within minutes. Start at: `get_registry_issues` in `company_registry.py`.

### Lock the conversion

`convert_to_company` takes no lock of the tax ID, so an order with it synced at that very moment can make a second company Customer. Start at: `convert` in `tasks/company_customer.py`, `get_buyer_lock_name`.

### Non-EU tax IDs from shop orders

The sync takes only a NIP or EU VAT number, so a UK or Swiss company's order is flagged as a private purchase. Start at: `clean_tax_id` in `tasks/order_customer.py`.

## Configuration

### Roles beyond System Manager

**Low priority for kosiarkiluba.pl:** A 3-person company, whose people are System Managers.

Every doctype of the app is for System Manager only. A Sales User doesn't get the Sales Order's WooCommerce Order button, which checks read access, an Item Manager can't open the product from the Item's WooCommerce tab, and neither can pick a WooCommerce Server in a filter. Fusion gives read and write on WooCommerce Order to Sales User and Sales Manager, on WooCommerce Product to Item Manager and the Stock roles, and select on WooCommerce Server to all of them. Mind that writing a WooCommerce Order pushes its status to the shop. Mind also that the list views pass the request's arguments to `get_list_of_records` as they come, so whoever can read a list can set `endpoint`, `extra_wc_fields` and `servers`, and read any endpoint of the shop, its customers say, with the server's keys. Drop those from the desk's arguments before the lists go to other roles.

Start at: the `permissions` of `woocommerce_order.json`, `woocommerce_product.json` and `woocommerce_server.json`.

## Maintenance

### Migrate warns while integrations_live is off

A site whose config doesn't turn `integrations_live` on calls no shop, and its jobs skip with one warning a run in the app's log, which nobody reads. prestige_garden's `warn_if_off` prints a warning in the migrate's output while the switch is off. Conduit could do the same in `after_migrate`, so a production site migrated without its switch, or one whose config lost it, is noticed at once rather than when orders stop arriving.

Start at: `integrations.py`, `install.after_migrate`.

### Virtual doctypes load without Frappe's deprecated constructor

`WooCommerceDocument.load_from_db` fills the document with `super(Document, self).__init__(record)`, which Frappe 16.54 deprecates for removal in v17 (`V17FrappeDeprecationWarning`, shown by every test that loads a WooCommerce Product or Order). Frappe's replacement is `self.init_from_dict(record)`. Switch when the pinned Frappe has it on every bench the app runs on.

Start at: `load_from_db` in `woocommerce/woocommerce_api.py`, `_DocumentBase` in `frappe/model/document.py`.

## Testing and documentation

### Integration tests against a real WooCommerce

The tests mock WooCommerce, so the API behaviour the code relies on was only checked by hand, and nothing notices when a WooCommerce update changes it: that a batch answers 200 with an `error` per refused record, that `_fields` drops a batch's records, `include_meta` on lists and `products/{id}` but not on the variations list, `_fields=meta_data.key` sending no meta, the fields a variation lacks in its parent's list (`fields_not_in_variation_list`), `date_on_sale_to` kept as sent, every save moving `date_modified`, the 404 codes of `is_invalid_id`, names coming HTML-escaped, prices with a dot though the shop's separator is a comma.

The stack is done: `live_tests/` (see its README) runs a shop like kosiarkiluba.pl and a bench of the pinned Frappe and ERPNext in Docker on GitHub Actions only, where Fusion runs WordPress Playground on SQLite. `woocommerce_conduit/tests/live/shop.py` has the base class (skipped without `WOOCOMMERCE_TEST_URL`, as Frappe's `--test-service` takes only its own services, and refusing a shop not named "Conduit Test Shop"), and `.github/workflows/live.yml` runs it at night when version-16 changed, weekly, and on demand. What is left:

- **Factories:** variable products, orders (with the attribution meta the block checkout writes, and a reservation's line without a product as `rezerwacja-luba4` makes), customers and coupons, made with a plain `woocommerce.API`, not the code under test, named with the run's id and force-deleted after (`make`). Tests call the jobs (`run_sales_order_sync`, `push_to_products`, `import_products`) rather than the hooks that enqueue them.
- **The latest WooCommerce:** a second run of the workflow with `WOOCOMMERCE_VERSION` set to it, which says what the shop's next update breaks.
- **API contract tests,** one per assumption above, plus `load_records` over 100 ids, `orderby` modified/date/id both ways with `offset` and `x-wp-total`, `get_count` with filters, `Between` on dates in the shop's timezone, `modified_after` with `dates_are_gmt` (the order sync's cursor, in UTC, on a shop whose timezone isn't UTC), and `orders/batch` returning the `date_modified` `db_update` stores.
- **Syncs end to end:** Import Products (simple, variable, linked by SKU, a field map row reading one meta key), the price push (a sale with dates: `test_live_shop.py` has a withdrawn sale and one without dates) and stock push (a variation, and the batch path past `MAX_ITEMS_PUSHED_ALONE`), the hourly order sync through its cursor (coupon, shipping, fee, the custom statuses, trash, delete and restore, a push that finds the order changed), `retry_unsynced_orders` making the Sales Order of an order whose first sync failed, the Customer lookup by account, `fetch_shipping_methods` and `fetch_payment_methods`, and an Order Import of a completed order.
- **Webhooks,** once kosiarkiluba.pl has them (it has none yet, so orders come through the hourly sync): the test listens on a port the shop reaches (the `tests` container's name on the stack's network), and hands what the four order webhooks deliver to `endpoint.order_created` in-process. The test shop's mu-plugin then delivers synchronously (`woocommerce_webhook_deliver_async`) and to private hosts (`http_request_host_is_external`).

Start at: `woocommerce_conduit/tests/live/`, `woocommerce/test_woocommerce_api.py` for what the mocks assume, Fusion's `tasks/test_integration_helpers.py`.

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
