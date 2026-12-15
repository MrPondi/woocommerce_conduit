import json
import os
import tempfile
import threading
from unittest.mock import patch

import frappe
from frappe.tests import IntegrationTestCase

from woocommerce_conduit import integrations
from woocommerce_conduit.integrations import (
	IntegrationsOffError,
	check_client_call,
	check_integrations_live,
	get_switch_value,
	integrations_live,
	skip_while_off,
)
from woocommerce_conduit.tasks.stock_update import sync_item_stock_to_woocommerce
from woocommerce_conduit.tests import (
	LOGGED_IN_TESTS,
	called_from_app,
	integrations_switch,
	keep_error_logs_in_memory,
	refuse_live_site,
)


def switch(value):
	return integrations_switch(value)


class TestIntegrationsSwitch(IntegrationTestCase):
	def test_off_unless_set(self):
		# A unit test gets past the checks before the client, as it mocks the clients
		with patch.object(frappe, "in_test", False):
			for value in (None, 0, ""):
				with self.subTest(integrations_live=value), switch(value):
					self.assertTrue(skip_while_off("a job"))
					with self.assertRaises(IntegrationsOffError):
						check_integrations_live()
			with switch(1):
				self.assertFalse(skip_while_off("a job"))
				check_integrations_live()

	def test_on_only_for_the_values_that_say_so(self):
		for value in (1, True, "1", "true", "TRUE", " yes ", "On"):
			with self.subTest(value=value), switch(value):
				self.assertTrue(integrations_live())
		for value in (None, 0, False, "", "0", "false", "no", "off", "2", "live", 1.5, {}):
			with self.subTest(value=value), switch(value):
				self.assertFalse(integrations_live())

	def test_only_the_sites_own_config_counts(self):
		# frappe.conf merges common_site_config.json in: a value set for the whole bench must not make a
		# restored or copied site live
		with tempfile.TemporaryDirectory() as folder:
			path = os.path.join(folder, "site_config.json")

			def site_path(*parts):
				return os.path.join(folder, *parts)

			with (
				patch.object(frappe, "get_site_path", side_effect=site_path),
				patch.dict(frappe.conf, {"integrations_live": 1}),
			):
				self.assertIsNone(get_switch_value(), "no site config")
				for config, live in (
					({}, False),
					({"integrations_live": 1}, True),
					({"integrations_live": "0"}, False),
				):
					with open(path, "w") as file:
						json.dump(config, file)
					with self.subTest(config=config):
						self.assertEqual(integrations_live(), live)
				with open(path, "w") as file:
					file.write("{not json")
				self.assertFalse(integrations_live(), "a config that can't be read")

	def test_the_client_refuses_with_a_message_the_desk_shows(self):
		with switch(0), self.assertRaises(IntegrationsOffError) as refused:
			check_client_call()
		self.assertIn("Integrations are off on this site", str(refused.exception))
		# frappe.throw puts it in the response's messages, so the desk shows it
		self.assertIn("Integrations are off on this site", str(frappe.local.message_log[-1]))

	def test_a_skip_is_logged_once_per_run_as_a_warning(self):
		logger = frappe.logger("woocommerce_conduit", allow_site=True)
		with (
			patch.object(frappe, "in_test", False),
			switch(0),
			patch.dict(frappe.flags, {integrations.SKIPPED_FLAG: set()}),
			patch.object(logger, "warning") as warning,
		):
			self.assertTrue(skip_while_off("the stock push"))
			self.assertTrue(skip_while_off("the stock push"))
			self.assertTrue(skip_while_off("the price push"))
		self.assertEqual(warning.call_count, 2)
		self.assertIn("the stock push: skipped", warning.call_args_list[0].args[0])

	def test_unit_tests_get_past_the_checks_before_the_client(self):
		with switch(0):
			self.assertFalse(skip_while_off("a job"))
			check_integrations_live()

	def test_a_persons_button_says_integrations_are_off(self):
		with (
			patch.object(frappe, "in_test", False),
			switch(0),
			patch.object(frappe, "has_permission", return_value=True),
			patch("woocommerce_conduit.tasks.stock_update.stock_sync_is_enabled", return_value=True),
			patch("woocommerce_conduit.tasks.stock_update.update_stock_levels_on_woocommerce_site") as push,
			self.assertRaises(IntegrationsOffError) as refused,
		):
			sync_item_stock_to_woocommerce("MUG-1")
		push.assert_not_called()
		self.assertIn("Integrations are off on this site", str(refused.exception))


class TestTestGuard(IntegrationTestCase):
	"""
	The tests refuse a site that sets integrations_live, and keep the app's Error Logs out of the database
	"""

	def test_the_hook_is_registered(self):
		self.assertIn(
			"woocommerce_conduit.tests.before_tests",
			frappe.get_hooks("before_tests", app_name="woocommerce_conduit"),
		)

	def test_a_live_site_is_refused(self):
		with switch(1), patch.dict(os.environ, {"LIVE_TESTS": ""}), self.assertRaises(SystemExit) as stopped:
			refuse_live_site()
		self.assertIn("turns integrations_live on", str(stopped.exception.code))

	def test_live_tests_run_on_their_live_site(self):
		with switch(1), patch.dict(os.environ, {"LIVE_TESTS": "1"}):
			refuse_live_site()

	def test_a_throwaway_site_runs_the_tests(self):
		with switch(0), patch.dict(os.environ, {"LIVE_TESTS": ""}):
			refuse_live_site()

	def test_the_apps_error_logs_are_kept_in_memory(self):
		keep_error_logs_in_memory()
		# Twice changes nothing
		keep_error_logs_in_memory()
		before = frappe.db.count("Error Log")

		log = frappe.log_error("WooCommerce Test", "kept in memory")

		self.assertEqual(frappe.db.count("Error Log"), before)
		self.assertEqual(LOGGED_IN_TESTS[-1], ("WooCommerce Test", "kept in memory"))
		self.assertEqual((log.doctype, log.method), ("Error Log", "WooCommerce Test"))
		self.assertTrue(frappe.log_error._kept_in_memory)

	def test_other_apps_code_logs_as_it_did(self):
		# Code of another app, in a thread whose frames are none of this app's
		namespace = {"__name__": "other_app.module", "called_from_app": called_from_app, "seen": []}
		exec(
			"def log():\n\treturn called_from_app()\n\ndef run():\n\tseen.append(log())\n",
			namespace,
		)
		thread = threading.Thread(target=namespace["run"])
		thread.start()
		thread.join()
		self.assertEqual(namespace["seen"], [False])
