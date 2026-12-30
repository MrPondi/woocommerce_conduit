### Woocommerce Conduit

Connect your WooCommerce site to Frappe

### Installation

You can install this app using the [bench](https://github.com/frappe/bench) CLI:

```bash
cd $PATH_TO_YOUR_BENCH
bench get-app $URL_OF_THIS_REPO --branch version-16
bench install-app woocommerce_conduit
```

### Before going live

The shop has to be changed before this app runs against it in production:

- **Bank transfers arrive `pending`, not `on-hold`.** WooCommerce's bank transfer (BACS) gateway sets `on-hold` by default (filter `woocommerce_bacs_process_payment_order_status`). In this app `on-hold` is a person's stop: its Sales Order is held, a payment doesn't release it, and no status is pushed over it.
- **Unpaid bank transfer and cash on delivery orders are not cancelled automatically.** WooCommerce cancels unpaid `pending` orders after "Hold stock (minutes)" (filter `woocommerce_cancel_unpaid_order`).
- **The customer still gets the bank details.** WooCommerce sends them in the on-hold email, and a `pending` order sends none.
- **Bank transfers held in the shop today are moved to `pending`.**
- **The server's Order Status Map is checked by hand** against the shop's statuses.

### Roadmap

What is still to be built is in [ROADMAP.md](ROADMAP.md).

### Contributing

This app uses `pre-commit` for code formatting and linting. Please [install pre-commit](https://pre-commit.com/#installation) and enable it for this repository:

```bash
cd apps/woocommerce_conduit
pre-commit install
```

Pre-commit is configured to use the following tools for checking and formatting your code:

- ruff
- eslint
- prettier

### CI

GitHub Actions run the tests, linters and live tests. The workflows are shared with the bench's other custom apps, see [.github/shared-ci/README.md](.github/shared-ci/README.md):

- CI: Installs this app and runs its tests on every pull request and every push to the `version-16` branch.
- Linters: Runs pre-commit, [Frappe Semgrep Rules](https://github.com/frappe/semgrep-rules) and [pip-audit](https://pypi.org/project/pip-audit/) on every pull request.
- Live tests: Runs the tests against a real WooCommerce ([live_tests/README.md](live_tests/README.md)) at night, weekly and on demand.

### License

gpl-3.0
