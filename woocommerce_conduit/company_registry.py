"""
Who a company's tax ID belongs to, by the public registries. Nothing here writes anything.

Conduit asks VIES itself for the VAT numbers of the other EU states. A Polish NIP is for the app that knows the
Polish registries, which registers a method under the `woocommerce_company_registry` hook (see hooks.py).

A lookup gives a dict with `status` (FOUND, NOT_FOUND or UNAVAILABLE), `source` (the registry's name) and, when
found, `name`, `address_line1`, `pincode`, `city` and `territory` (a Territory's name), each empty when the
registry doesn't say, and `ended`, the day the company closed, when it has. None means no registry knows this
kind of number, so there is nothing to check.
"""

import re
import unicodedata

import frappe
import requests
from frappe import _
from frappe.utils import cstr, format_date

from woocommerce_conduit.integrations import integrations_live

HOOK = "woocommerce_company_registry"
FOUND, NOT_FOUND, UNAVAILABLE = "found", "not_found", "unavailable"

VIES_URL = "https://ec.europa.eu/taxation_customs/vies/rest-api/check-vat-number"
TIMEOUT = 15
CACHE_KEY = "woocommerce_company_registry::"
# A registry limits its requests (the Ministry of Finance's: 100 searches a day)
CACHE_SECONDS = 24 * 60 * 60
# Any other answer is kept only while the order that asked is synced, which reads it more than once: a registry
# that is down would be waited for each time, with the order's and the buyer's locks held
OTHER_ANSWER_CACHE_SECONDS = 60
# VIES's code of a state whose VAT numbers are typed with another too
VIES_COUNTRY_CODES = {"GR": "EL"}
EU_TERRITORY = "EU"

# Words that say what kind of company it is, or are part of a street's prefix, which buyers write every which way.
# Without accents, as get_words compares them.
LEGAL_FORMS = re.compile(
	r"\b(spolka|z ograniczona odpowiedzialnoscia|sp|z|o|oo|akcyjna|s a|sa|komandytowa|komandytowo|akcyjnej"
	r"|jawna|partnerska|cywilna|sc|sj|sk|gmbh|ltd|limited|ag|kg|sro|s r o|bv|srl|sarl|firma|p h u|phu|f h u|fhu)\b"
)
STREET_PREFIXES = {"ul", "al", "os", "pl", "ulica", "aleja", "osiedle", "plac"}


def look_up_company(tax_id: str) -> dict | None:
	"""
	What the registries say of a valid tax ID (order_customer.clean_tax_id): the hooked apps' for a Polish NIP,
	VIES for another EU state's number. A found one is kept for a day, any other answer for a minute.
	"""
	tax_id = cstr(tax_id)
	if not tax_id:
		return None
	if cached := frappe.cache.get_value(CACHE_KEY + tax_id, use_local_cache=False):
		return cached

	if tax_id.isdigit():
		# The first app that answers
		answers = (frappe.get_attr(method)(tax_id) for method in frappe.get_hooks(HOOK))
		result = next((answer for answer in answers if answer), None)
	else:
		result = look_up_vies(tax_id)

	if result:
		seconds = CACHE_SECONDS if result.get("status") == FOUND else OTHER_ANSWER_CACHE_SECONDS
		frappe.cache.set_value(CACHE_KEY + tax_id, result, expires_in_sec=seconds)
	return result


def look_up_vies(tax_id: str) -> dict | None:
	"""
	Whether VIES knows an EU VAT number, and the name and address when its state gives them (Germany gives
	neither). None under a test, and on a site whose integrations are off.
	"""
	if (frappe.in_test and not frappe.flags.live_test) or not integrations_live():
		return None
	unavailable = {"status": UNAVAILABLE, "source": "VIES"}
	country_code = VIES_COUNTRY_CODES.get(tax_id[:2], tax_id[:2])
	try:
		response = requests.post(
			VIES_URL, json={"countryCode": country_code, "vatNumber": tax_id[2:]}, timeout=TIMEOUT
		)
		response.raise_for_status()
		body = response.json()
	except (requests.RequestException, ValueError):
		return unavailable
	# A state's service that is down answers 200 with an error
	if body.get("valid") is not True:
		if body.get("userError") not in (None, "", "INVALID", "VALID"):
			return unavailable
		return {"status": NOT_FOUND, "source": "VIES"} if "valid" in body else unavailable

	def given(key: str) -> str:
		value = cstr(body.get(key)).strip()
		return "" if value == "---" else value

	lines = [line.strip() for line in given("address").splitlines() if line.strip()]
	pincode, city = "", ""
	if len(lines) > 1:
		match = re.match(r"^([A-Z]{0,2}-?\d[\d \-]{2,8}[A-Z]{0,2})\s+(.+)$", lines[-1])
		pincode, city = match.groups() if match else ("", lines[-1])
		lines = lines[:-1]
	return {
		"status": FOUND,
		"source": "VIES",
		"name": given("name"),
		"address_line1": ", ".join(lines),
		"pincode": pincode,
		"city": city,
		"territory": EU_TERRITORY,
	}


def get_words(value) -> set[str]:
	"""The words of a name or street, legal forms aside, without case or accents, which buyers often leave out"""
	# NFKD takes the accent off a letter, but ł is a letter of its own
	text = unicodedata.normalize("NFKD", cstr(value).casefold().replace("ł", "l"))
	text = "".join(char for char in text if not unicodedata.combining(char))
	text = re.sub(r"[^\w]+", " ", text)
	return set(LEGAL_FORMS.sub(" ", text).split())


def names_match(registry_name: str, names: list[str]) -> bool:
	"""
	Whether one of the buyer's names (their company, or the person, as a sole trader's firm is registered under
	the owner's name) is the registry's: all its words, or all the registry's, legal forms aside
	"""
	registry = get_words(registry_name)
	if not registry:
		return True
	return any(
		words and (words <= registry or registry <= words) for words in (get_words(name) for name in names)
	)


def addresses_match(company: dict, line1: str, pincode: str) -> bool:
	"""
	Whether a billing address is the registry's: the postcode, the first house number and a word of the street
	(or of the village), as far as both give them
	"""
	plain = lambda value: re.sub(r"[^0-9A-Z]", "", cstr(value).upper())  # noqa: E731
	registry_line = cstr(company.get("address_line1"))
	if company.get("pincode") and pincode and plain(company["pincode"]) != plain(pincode):
		return False
	if not registry_line or not line1:
		return True
	numbers = [re.search(r"\d+", value) for value in (registry_line, cstr(line1))]
	if all(numbers) and numbers[0].group() != numbers[1].group():
		return False
	words = [
		{word for word in get_words(value) - STREET_PREFIXES if not word[0].isdigit() and len(word) > 2}
		for value in (registry_line, line1)
	]
	return not all(words) or bool(words[0] & words[1])


def format_company(name: str, line1: str, pincode: str, city: str) -> str:
	place = " ".join(part for part in (cstr(pincode), cstr(city)) if part)
	return ", ".join(part for part in (cstr(name), cstr(line1), place) if part)


def get_registry_issues(tax_id: str, buyer, billing: dict) -> list[str]:
	"""
	What the Sales Order of a company's order is flagged with when the registry doesn't bear out who the shop
	billed. Nothing when no registry checks this kind of number.
	"""
	company = look_up_company(tax_id)
	if not company:
		return []
	if company["status"] == UNAVAILABLE:
		return [
			_(
				"Registry check: {0} couldn't be asked about tax ID {1}: check the buyer before invoicing"
			).format(company["source"], tax_id)
		]
	if company["status"] == NOT_FOUND:
		return [
			_("Registry check: {0} has no company with tax ID {1}: check the buyer before invoicing").format(
				company["source"], tax_id
			)
		]
	if company.get("ended"):
		return [
			_("Registry check: {0} says {1} closed on {2}: check the buyer before invoicing").format(
				company["source"], company.get("name") or tax_id, format_date(company["ended"])
			)
		]
	names = [buyer.company, f"{buyer.first_name} {buyer.last_name}".strip()]
	line1 = " ".join(cstr(billing[key]) for key in ("address_1", "address_2") if billing.get(key))
	if names_match(company.get("name"), names) and addresses_match(company, line1, billing.get("postcode")):
		return []
	return [
		_("Registry check: the shop billed {0}; {1} has {2}. Check before invoicing").format(
			format_company(buyer.name, line1, billing.get("postcode"), billing.get("city")),
			company["source"],
			format_company(
				company.get("name"), company.get("address_line1"), company.get("pincode"), company.get("city")
			),
		)
	]
