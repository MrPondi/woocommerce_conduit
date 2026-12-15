"""
What a test run of the app does first: Frappe runs the `before_tests` hook before the app's integration tests,
and imports this package for them (its test record dependencies) whether the hook is skipped or not.

- **Never on a live site.** The tests run on a throwaway site. One whose site config turns integrations_live on
  calls real services, as production does, and a test run there would write into its data: what a test
  commits, and every Error Log, as Frappe's Error Log is a MyISAM table, which no rollback undoes. So the run
  stops there, unless it is a live test run (LIVE_TESTS=1, which app-live.yml and live_tests/bench.sh set, on a
  site made for it).
- **No Error Logs.** What the app's code logs while its tests run is kept in memory (`LOGGED_IN_TESTS`) instead
  of the Error Log, which keeps it through the test's rollback. The tests that check a log patch
  `frappe.log_error` themselves. The logs of other apps' code, in their own tests, are left alone.
"""

import os
import sys
from unittest.mock import patch

import frappe

APP = "woocommerce_conduit"
# What the app's code logged during the run, as (title, message)
LOGGED_IN_TESTS: list[tuple] = []


def before_tests():
	refuse_live_site()
	keep_error_logs_in_memory()


def refuse_live_site() -> None:
	"""
	Stop the test run on a site with integrations_live on, unless the live tests run
	"""
	from woocommerce_conduit.integrations import integrations_live

	if integrations_live() and os.environ.get("LIVE_TESTS") != "1":
		sys.exit(
			f"{frappe.local.site} turns integrations_live on, so it calls real services and its data is kept:"
			f" {APP}'s tests don't run there. Run them on a throwaway site, or set LIVE_TESTS=1 for the live"
			" tests on a site made for them."
		)


def integrations_switch(value):
	"""
	The site's integrations_live switch, as its site config would set it, for a test
	"""
	return patch("woocommerce_conduit.integrations.get_switch_value", return_value=value)


def keep_error_logs_in_memory() -> None:
	"""
	Wrap frappe.log_error for the rest of the run: a call from the app's code, a test of it included, is kept in
	LOGGED_IN_TESTS and gives an Error Log that isn't saved
	"""
	if getattr(frappe.log_error, "_kept_in_memory", False):
		return
	log_error = frappe.log_error

	def log_error_in_tests(title=None, message=None, reference_doctype=None, reference_name=None, **kwargs):
		if not called_from_app():
			return log_error(title, message, reference_doctype, reference_name, **kwargs)
		LOGGED_IN_TESTS.append((title, message))
		return frappe.get_doc({"doctype": "Error Log", "method": title, "error": message})

	log_error_in_tests._kept_in_memory = True
	frappe.log_error = log_error_in_tests


def called_from_app() -> bool:
	frame = sys._getframe(2)
	while frame:
		if frame.f_globals.get("__name__", "").startswith(f"{APP}."):
			return True
		frame = frame.f_back
	return False


if frappe.in_test:
	# Also when the run skips the before_tests hooks
	refuse_live_site()
