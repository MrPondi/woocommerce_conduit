# CLAUDE.md

This file provides guidance to Claude Code (claude.ai/code) when working with code in this repository.

A Frappe/ERPNext app (requires `erpnext`) that syncs WooCommerce products, prices, stock and orders with ERPNext. The repo root is the app dir; the Python package is the nested `woocommerce_conduit/`, whose module `woocommerce/` holds all doctypes. The docstrings say how each part works; this file has the commands, the rules and the decisions behind them.

[ROADMAP.md](ROADMAP.md) lists what is still to be built. Add a gap or follow-up the current task won't cover there, in the same shape, and remove an entry in the commit that does it.

## Commands

The bench runs only in the container `frappe_docker_devcontainer-frappe-1` (the host has no `bench`); edit files and use git on the host. `/home/dev/workspace/frappe_docker` is `/workspace` there. `development/start-frappe.sh` starts the containers and `bench start`.

```bash
docker exec -u frappe -w /workspace/development/frappe-bench frappe_docker_devcontainer-frappe-1 bash -lc '<bench command>'

bench --site <test site> set-config allow_tests true       # once, on a throwaway site
bench --site <test site> run-tests --app woocommerce_conduit
bench --site <test site> run-tests --app woocommerce_conduit --module woocommerce_conduit.tasks.test_sync_items
bench build --app woocommerce_conduit                      # `bench watch` rebuilds while bench start runs
```

`pre-commit run --all-files` (on the host, in the app dir) lints and formats; `git add` new files first. Its tool versions and ruff's ignore list follow Frappe's own: bump them when Frappe does, never ahead of it. Python: tabs, double quotes, line length 110, py314.

A worker keeps the code it started with: restart bench after changing code a job runs.

## Safety

- **`development.localhost` is a test site, not production:** it may be migrated and written to, and the shop's keys on it are read-only. Tests run on a throwaway site all the same, as Frappe's test runner commits.
- **A site calls the shop only while its own `site_config.json` turns `integrations_live` on** (`integrations.py`), so a restored or copied site never does. `common_site_config.json` doesn't count, as it would make every site of the bench live. The client refuses every request while it is off; jobs, hooks and the webhook skip (`skip_while_off`), and a person's button says so (`check_integrations_live`). Give each new entry point one of the two.
- **Tests never reach a shop.** The run stops on a site with `integrations_live` on (`tests/__init__.py`) unless `LIVE_TESTS=1`. A test that sends a request through the client to a mocked shop uses `tests.integrations_switch(1)`.
- **The live tests** (`tests/live`, [live_tests/README.md](live_tests/README.md)) run against a WooCommerce of their own, on GitHub Actions only (the Live tests workflow).
- **The other apps' CI calls this repository's workflows** at `version-16` ([.github/shared-ci/README.md](.github/shared-ci/README.md)), so a change to them goes through a pull request.

## Used by other apps

Search the bench's other apps before renaming anything. polish_payments builds on the order sync, the import and `has_open_finance_issue`; prestige_garden on the stock push, the retry's state and the Number Cards, by name; polish_shipping reads the parcel's recipient (below). Extension hooks (`hooks.py`): `woocommerce_stock_values`, `woocommerce_field_transforms`, `woocommerce_company_registry`, and the Sales Order event `woocommerce_buyer_changed`. Keep company-specific rules (supplier stock, say) out of this app: they belong behind these hooks.

## Architecture

### Virtual doctypes (`woocommerce/woocommerce_api.py`)

`WooCommerce Product` and `WooCommerce Order` have no tables: `WooCommerceDocument` reads and writes the REST API.

- A record's name is `{server domain}~{id}`. Use the two helpers that build and parse it.
- A new field goes into the subclass's field maps too, or it is never fetched: only the fields asked for are read.
- Every write is a batch request (`write_batch`), which answers 200 with an `error` per refused record: check each answer. Only what differs is written, as WooCommerce dates every save as a change. A product only ever gets prices and stock (`writable_fields`), an order only its status.
- Read as little `meta_data` as needed (`meta_keys`): a page builder keeps megabytes there on every product.
- Only a 404 whose code says the id is invalid means deleted (`is_invalid_id`). Any other, of a shop whose REST API is off, say, is an error, as a deleted order's Sales Order is cancelled.
- WooCommerce reads dates in the shop's timezone. Filter on the `_gmt` fields, in UTC (`system_time_to_utc`).
- A POST is sent again after a 5xx only when it is `idempotent`, as the shop may have made the record.
- The client's log goes through `deferred_insert`, so a rolled-back sync keeps it.

### Who owns what

- **Items** come from the shop once: made (or linked by SKU) when an order needs one or by Import Products, then updated only by a person's Sync, and only from the Item's primary shop. Nothing of an Item goes back, as shops share it. A WooCommerce product is linked to one Item.
- **Prices and stock** go from ERPNext to the shop, by hooks and a daily safety net, all through `push_to_products`. A price is never cleared, as WooCommerce takes a product without one off sale; System Managers are told of the Items without a price.
- **Orders** come from the shop: webhook, hourly sync, and a retry of those without a Sales Order. Only the status goes back.
- **Invoices, payments and deliveries** are people's (or polish_payments'): an invoice is made only when its payment is processed. The sync never cancels or deletes one. The one exception is the WooCommerce Order Import, below.
- What the sync saves sets `doc.flags.created_by_sync`, which every doc-event hook that enqueues a sync must check.

### Order sync (`tasks/sync_sales_orders.py` and its mixins `order_status.py`, `order_lines.py`, `order_customer.py`)

- **Locks and commits.** Everything for one order runs under its file lock (`run_locked`). A job commits once it holds a lock, to read what the one before it committed (MariaDB's REPEATABLE READ), and before it lets go. Buyer locks are taken in one order only: tax ID, account, email. A pull therefore writes nothing before it has its last lock. The database keeps one uncancelled Sales Order per order (`unique_order_index.py`).
- **Jobs** take names, not documents, and are enqueued with `enqueue_unless_queued`: a waiting job takes the change along, a running one gets one more queued behind it, as it may have read the old state.
- **Change detection** compares WooCommerce's `date_modified` with the sync hash of the last pull or push, never with `Sales Order.modified`.
- **The Order Status Map** decides what a status means. Only Submit makes a Sales Order; the other actions work on an existing one, once, when the status changes. Completed ticks nothing by default: an order first seen completed is for an import.
- **`on-hold` is a person's stop.** Unpaid orders wait in `pending`. Nothing pushes over `on-hold`, and no row may push it. **`processing`** is the one gateway status ERPNext pushes, for `To Deliver` (invoiced, so paid), not `To Deliver and Bill`, which every unpaid order is.
- **The status push** is owed from a person's change of the status (`woocommerce_status_push_due`) until it is pushed, retried by `push_due_statuses`, and dropped when the shop changed the status meanwhile. A cancel waits 30 minutes, as a Sales Order is cancelled to be amended as often as for good.
- **Deleted stays deleted**: no sync makes the Sales Order a person deleted again (`WooCommerce Deleted Order`).
- **Failures.** A step the Sales Order doesn't depend on is flagged on it rather than failing the sync (`run_flagged`), except an error that says the job can't go on now (`is_transient_error`), which every catch-all raises again. Every flag says whether it is a **finance** flag, one that may make the invoice wrong: those hold the invoice in polish_payments until a person marks the flag dealt with. Flags on an existing Sales Order go through `flag_sync_issue`, and totals a grosz apart are flagged.
- **The fields on the Sales Order are no-copy**, so a Duplicate is no order's; an amendment keeps them, as Amend copies no-copy fields. A pull writes them with `db_set`, without a Version each time.

### Customers and tax IDs (`order_customer.py`, `customer_tax_id.py`, `company_customer.py`)

- **A Customer with a tax ID is a company's, and only an order with that tax ID goes to it**; an order with one never goes to a Customer found by account or email. Otherwise a private purchase is invoiced to the company and sent to KSeF. A person who also buys for their firm has two Customers.
- A tax ID counts only when it is valid (`clean_tax_id`: a NIP with its check digit, or an EU VAT number). Anything else is a private purchase, flagged.
- A tax ID changed in the shop is acted on once, whatever a person makes of it after (`woocommerce_tax_id_followed`): the Customer gets it, the Sales Order moves (cancel and amend), or it is flagged. `Sales Order.woocommerce_tax_id` is the order's own, for apps that invoice it.
- Hooks refuse a tax ID change or a merge that would put an order on another tax ID than its own.
- Never rename a found Customer or edit an Address: ERPNext renders both on every invoice and delivery saved after. The sync only adds what is missing.
- A Customer of another name than the order is flagged and gets nothing of the order, as two people may share an email.
- Customers are merged only by a person. `test_every_order_of_arrival_keeps_each_order_on_a_customer_of_its_tax_id` guards the rules above.
- A gift's recipient has a Contact of their own, in `woocommerce_recipient_contact` of the Sales Order and Delivery Note, which shipping apps read. It has no email, so the carrier's notices go to the buyer.

### Money

- Taxes are ERPNext's: the server's template at each line's Item Tax Template. The sync never converts prices; its template's "included in Basic Rate" tick says whether they are gross.
- ERPNext can't include tax in an Actual charge, so the sync splits the VAT out of shipping and fees, at the goods' rates by each one's share of the net value (art. 29a ust. 6 pkt 2 of the Polish VAT act).
- A Sales Order takes the server's Price List, so a line's discount is the shop's sale or coupon. What decides a price is set before `set_line_tax_templates`, as ERPNext gives a line its Price List Rate then, for good.
- ERPNext must write no Item Price from a synced line (`without_item_price_writes`): its rate is what the customer paid, which the price push would send to the shop as the regular price.
- Order Import invoices are for lookup only, as another program issued the real ones: marked `ksef_status` Skipped, with `frappe.flags.woocommerce_order_import` set so no receipt prints. Once ksef_bridge took an invoice of the company, imports are refused for good, as they would leave gaps in KSeF's numbers.

### Maps

The Item, Customer and Order Line field maps share `tasks/field_map.py`. A value a field can't take is left out and logged, never failing the document. Compare a mapped value with a stored one through `as_saved`, as a save rewrites markup. WordPress sends names HTML-escaped: `unescape_text`, but not into HTML fields.

## Gotchas

- **Custom fields** are in `custom_fields.py`, not fixtures. `install.set_up` (install and every migrate) makes them, the settings' defaults, the company defaults and the unique order index. Call `get_custom_fields` at run time only, as it reads the Customer's meta.
- **A doctype's `DF` types block** is generated. After editing a JSON by hand, run `TypeExporter(frappe.get_doc("DocType", name)).export_types()` (`frappe.types.exporter`) in the console, as migrate doesn't.
- **Workspace, Number Cards and Sidebar** are standard documents: edit the JSON (and its `modified`) and migrate. Each block a workspace's `content` names needs its child row, or it renders empty. A shortcut to a virtual doctype would ask every shop for a count.
- **Cron jobs** get no Scheduled Job Log: wrap their entry points in `logs_its_errors`.
- **Saving a template Item** makes ERPNext copy many fields to its variants, unless `flags.dont_update_variants` is set.
- **ERPNext's `Customer.on_update`** saves the primary Address, so its `modified` moves though nobody edited it.
- **The desk's Rename** calls `before_rename` twice (request and job) and `after_rename` once, so a merge is recorded in the latter.

Tests:

- `IntegrationTestCase` rolls back after a class, not a test: use a savepoint for records looked up again.
- Error Logs (MyISAM) survive a rollback, so the test run keeps them in memory (`LOGGED_IN_TESTS`). A test that checks one patches `frappe.log_error`.
- A doctype's test module makes the test records of everything it links to, which clashes with ERPNext's. Tests that build docs in memory set `IGNORE_TEST_RECORD_DEPENDENCIES`.
- Never save Stock Settings in a test, as a rolled-back save leaves its values in Redis: change the cached copy (`tick_item_price_writes`).

## Shared notes

Rules shared by every app of this bench (new sites, live tests) are in `/home/dev/workspace/frappe_docker/development/CLAUDE.md`. A worktree doesn't load them by itself: read that file before starting.
