"""
The `integrations_live` switch, which every app of the bench shares: a site calls real services only when its own
site config turns `integrations_live` on (`bench --site <site> set-config integrations_live 1`).

- **Off unless set, in the site's own config.** Only `site_config.json` of the site is read, never
  `common_site_config.json`, which `frappe.conf` merges in: a value set for the whole bench would make every site
  restored or copied onto it live. 1, true, yes and on (in any case) turn it on; anything else, or nothing, is off.
- The client refuses every request to a shop while it is off (`WooCommerceAPI._API__request` calls
  `check_client_call`), whoever sends it, a test included: a test mocks the client, or the request above it.
- The scheduled jobs, the background jobs and the hooks that enqueue them skip quietly (`skip_while_off`), and
  write one warning to the app's log per request or job, not one per record.
- A person's button says so (`check_integrations_live`, with `frappe.throw`, so the desk shows it).

Unit tests mock the clients, so `skip_while_off` and `check_integrations_live` let them through, while the client
itself still refuses what a test didn't mock. The live tests need the switch on their site, as they reach a shop.
"""

import json
import logging

import frappe
from frappe import _
from frappe.utils import cstr

SETTING = "integrations_live"
ON_VALUES = ("1", "true", "yes", "on")
# The jobs and hooks that were skipped in this request or job, so each is logged once
SKIPPED_FLAG = "woocommerce_integrations_off_skipped"


class IntegrationsOffError(frappe.ValidationError):
	"""
	The site's integrations_live switch is off, so it calls no shop
	"""


def get_switch_value():
	"""
	The value the site's own `site_config.json` gives the switch, without `common_site_config.json`'s
	"""
	try:
		with open(frappe.get_site_path("site_config.json")) as config:
			return json.load(config).get(SETTING)
	except (OSError, ValueError, AttributeError):
		return None


def integrations_live() -> bool:
	"""
	Whether this site may call real services: its own site config turns integrations_live on
	"""
	return cstr(get_switch_value()).strip().lower() in ON_VALUES


def get_off_message() -> str:
	return _(
		"Integrations are off on this site, so it doesn't call WooCommerce. A site restored or copied from another"
		" never calls real services until {0} is turned on in its own site config."
	).format(SETTING)


def throw_off() -> None:
	frappe.throw(get_off_message(), IntegrationsOffError, title=_("Integrations Off"))


def check_client_call() -> None:
	"""
	Refuse a request to a shop while the switch is off: the last check before the network, tests included

	Raises:
		IntegrationsOffError: integrations_live isn't on
	"""
	if not integrations_live():
		throw_off()


def check_integrations_live() -> None:
	"""
	For a person's button: say the switch is off, before anything is done. Unit tests get past it, as they mock
	the clients.

	Raises:
		IntegrationsOffError: integrations_live isn't on
	"""
	if not (frappe.in_test or integrations_live()):
		throw_off()


def skip_while_off(what: str) -> bool:
	"""
	For a scheduled job, a background job or a hook: whether to skip it, as the switch is off. Each `what` is
	written to the app's log once per request or job, as a warning the bench's log level never hides, not for
	every record. Unit tests aren't skipped, as they mock the clients.
	"""
	if frappe.in_test or integrations_live():
		return False
	skipped = frappe.flags.setdefault(SKIPPED_FLAG, set())
	if what not in skipped:
		skipped.add(what)
		logger = frappe.logger("woocommerce_conduit", allow_site=True)
		# Kept whatever the bench's log level (ERROR in production)
		if logger.level > logging.WARNING:
			logger.setLevel(logging.WARNING)
		logger.warning(f"{what}: skipped, as {SETTING} isn't on in the site's config")
	return True
