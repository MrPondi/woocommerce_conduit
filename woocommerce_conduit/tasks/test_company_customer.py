# Copyright (c) 2026, Karol Parzonka and Contributors
# See license.txt

from contextlib import contextmanager
from unittest.mock import patch

import frappe
from erpnext.selling.doctype.sales_order.sales_order import SalesOrder

from woocommerce_conduit import company_registry
from woocommerce_conduit.company_registry import addresses_match, get_registry_issues, names_match
from woocommerce_conduit.tasks import company_customer
from woocommerce_conduit.tasks.company_customer import convert, plan_conversion
from woocommerce_conduit.tasks.order_customer import NO_TAX_ID_KEY, get_buyer_lock_name
from woocommerce_conduit.tasks.sync_sales_orders import SynchroniseSalesOrder
from woocommerce_conduit.tasks.test_customer_tax_id import NIP, TaxIdCase, insert_customer, insert_sales_order

COMPANY = {
	"status": "found",
	"source": "GUS",
	"name": "FIRMA ANN SPÓŁKA Z OGRANICZONĄ ODPOWIEDZIALNOŚCIĄ",
	"address_line1": "ul. Długa 1/2",
	"pincode": "30-001",
	"city": "Kraków",
	"territory": "",
}


class TestMatching(TaxIdCase):
	def test_names_match_whatever_the_legal_form_or_the_owner(self):
		self.assertTrue(names_match(COMPANY["name"], ["Firma Ann sp. z o.o.", "Ann Smith"]))
		# A sole trader is often listed under their own name
		self.assertTrue(names_match("ANN SMITH", ["Ann's Garden", "Ann Smith"]))
		self.assertFalse(names_match(COMPANY["name"], ["Other Company", "Bob Jones"]))

	def test_names_and_streets_match_without_polish_letters(self):
		self.assertTrue(names_match("SŁAWOMIR ŻÓŁĆ", ["Slawomir Zolc"]))
		self.assertTrue(names_match("Slawomir Zolc", ["Sławomir Żółć"]))
		# The legal form too
		self.assertTrue(names_match(COMPANY["name"], ["Ann Firma spolka z ograniczona odpowiedzialnoscia"]))
		self.assertFalse(names_match("SŁAWOMIR ŻÓŁĆ", ["Slawomir Zolty"]))
		self.assertTrue(addresses_match(COMPANY, "Dluga 1", "30-001"))

	def test_addresses_match_by_postcode_number_and_street(self):
		self.assertTrue(addresses_match(COMPANY, "Długa 1 lok. 2", "30001"))
		self.assertFalse(addresses_match(COMPANY, "Długa 3", "30-001"))
		self.assertFalse(addresses_match(COMPANY, "Krótka 1", "30-001"))
		self.assertFalse(addresses_match(COMPANY, "Długa 1", "00-001"))

	def test_an_order_is_flagged_only_when_the_registry_disagrees(self):
		buyer = frappe._dict(name="Firma Ann", company="Firma Ann", first_name="Ann", last_name="Smith")
		billing = {"address_1": "Długa 1", "postcode": "30-001", "city": "Kraków"}
		with patch.object(company_registry, "look_up_company", return_value=COMPANY):
			self.assertEqual(get_registry_issues(NIP, buyer, billing), [])
			(issue,) = get_registry_issues(NIP, buyer, {**billing, "postcode": "00-001"})
			self.assertIn("00-001", issue)
		for status in ("not_found", "unavailable"):
			with patch.object(
				company_registry, "look_up_company", return_value={"status": status, "source": "GUS"}
			):
				self.assertEqual(len(get_registry_issues(NIP, buyer, billing)), 1)

	def test_an_order_of_a_company_that_closed_is_flagged(self):
		buyer = frappe._dict(name="Firma Ann", company="Firma Ann", first_name="Ann", last_name="Smith")
		closed = {**COMPANY, "ended": "2026-01-31"}
		with patch.object(company_registry, "look_up_company", return_value=closed):
			(issue,) = get_registry_issues(NIP, buyer, {"address_1": "Długa 1", "postcode": "30-001"})
		self.assertIn("closed on", issue)

	def test_an_answer_is_kept_and_one_that_isnt_a_company_only_for_a_minute(self):
		for status, seconds in (("found", 24 * 60 * 60), ("not_found", 60), ("unavailable", 60)):
			answer = {"status": status, "source": "VIES"}
			with (
				self.subTest(status=status),
				patch.object(company_registry, "look_up_vies", return_value=answer) as ask,
			):
				frappe.cache.delete_value(company_registry.CACHE_KEY + "DE123456789")
				# The Customer's territory and the check of the order both ask
				for _time in range(2):
					self.assertEqual(company_registry.look_up_company("DE123456789"), answer)
				ask.assert_called_once()
				ttl = frappe.cache.ttl(frappe.cache.make_key(company_registry.CACHE_KEY + "DE123456789"))
				self.assertTrue(0 < ttl <= seconds, ttl)
		frappe.cache.delete_value(company_registry.CACHE_KEY + "DE123456789")

	def test_vies_takes_a_greek_number_under_its_own_code(self):
		with (
			patch.object(frappe, "in_test", False),
			patch.object(company_registry, "integrations_live", return_value=True),
			patch.object(company_registry.requests, "post") as post,
		):
			post.return_value.json.return_value = {"valid": False, "userError": "INVALID"}
			for tax_id in ("GR123456789", "EL123456789"):
				self.assertEqual(company_registry.look_up_vies(tax_id)["status"], "not_found")
				self.assertEqual(
					post.call_args.kwargs["json"], {"countryCode": "EL", "vatNumber": "123456789"}
				)


class TestConversion(TaxIdCase):
	def setUp(self):
		super().setUp()
		self.ann = insert_customer("_Test WC Ann", customer_type="Individual")
		lookup = patch.object(company_customer, "look_up_company", return_value=None)
		lookup.start()
		self.addCleanup(lookup.stop)

	def as_company(self, tax_id=NIP):
		doc = frappe.get_doc("Customer", self.ann)
		doc.customer_type = "Company"
		doc.tax_id = tax_id
		doc.flags.ignore_mandatory = True
		return doc

	def order(self, name, woocommerce_id, **values):
		return insert_sales_order(
			name,
			self.ann,
			woocommerce_id,
			woocommerce_tax_id="",
			woocommerce_tax_id_followed=NO_TAX_ID_KEY,
			customer_name=self.ann,
			**values,
		)

	def test_the_conversion_needs_a_valid_tax_id(self):
		for tax_id in ("", "123"):
			with self.subTest(tax_id=tax_id), self.assertRaises(frappe.ValidationError):
				plan_conversion(self.as_company(tax_id))

	def test_a_customer_with_nothing_in_progress_becomes_the_company(self):
		order = self.order("_Test WC SO A", "41")

		plan = plan_conversion(self.as_company())
		self.assertEqual((plan["split"], plan["move"], plan["stay"]), (False, [order], []))
		with patch.object(SalesOrder, "run_method", autospec=True, side_effect=SalesOrder.run_method) as run:
			self.assertEqual(convert(self.as_company(), "Firma Ann", plan["move"]), self.ann)
		# What tells other apps, whose documents may name the old buyer
		self.assertIn("woocommerce_buyer_changed", [call.args[1] for call in run.call_args_list])

		self.assertEqual(
			frappe.db.get_value("Customer", self.ann, ["customer_type", "tax_id", "customer_name"]),
			("Company", NIP, "Firma Ann"),
		)
		self.assertEqual(
			frappe.db.get_value(
				"Sales Order",
				order,
				["woocommerce_tax_id", "tax_id", "customer_name", "woocommerce_tax_id_followed"],
			),
			# The order in the shop still has no tax ID, which a pull leaves alone
			(NIP, NIP, "Firma Ann", "-"),
		)

	def test_one_with_a_paid_order_stays_and_the_rest_go_to_a_new_company(self):
		paid = self.order("_Test WC SO P", "41", advance_paid=10)
		draft = self.order("_Test WC SO D", "42", docstatus=0)

		plan = plan_conversion(self.as_company())
		self.assertEqual((plan["split"], plan["move"], plan["stay"]), (True, [draft], [paid]))
		# The amendment of a submitted one is covered by the sync's move; a draft is moved as it is
		with patch("frappe.model.document.Document.save", autospec=True, side_effect=save_without_links):
			company = convert(self.as_company(), "Firma Ann", plan["move"])

		self.assertNotEqual(company, self.ann)
		self.assertEqual(
			frappe.db.get_value("Customer", self.ann, ["customer_type", "tax_id"]), ("Individual", None)
		)
		self.assertEqual(frappe.db.get_value("Sales Order", paid, "customer"), self.ann)

	def test_a_tax_id_another_customer_has_is_refused(self):
		insert_customer("_Test WC Firm", tax_id=f"PL{NIP}")

		with self.assertRaisesRegex(frappe.ValidationError, "_Test WC Firm"):
			plan_conversion(self.as_company())

	def test_orders_that_changed_meanwhile_ask_again(self):
		self.order("_Test WC SO A", "41")

		with self.assertRaisesRegex(frappe.ValidationError, "changed"):
			convert(self.as_company(), "Firma Ann", [])

	def test_it_holds_the_orders_locks_and_the_tax_ids_around_its_commit(self):
		order = self.order("_Test WC SO A", "41")
		events = []

		@contextmanager
		def filelock(name, timeout):
			events.append(name)
			yield
			events.append(f"released {name}")

		with (
			patch.object(company_customer, "filelock", filelock),
			patch.object(company_customer, "commit_order_sync", side_effect=lambda: events.append("commit")),
		):
			convert(self.as_company(), "Firma Ann", [order], commit=True)

		order_lock = SynchroniseSalesOrder(sales_order_name=order).get_lock_name()
		buyer_lock = get_buyer_lock_name("", NIP, None, None)
		self.assertEqual(
			events,
			[order_lock, buyer_lock, "commit", "commit", f"released {buyer_lock}", f"released {order_lock}"],
		)


original_save = frappe.model.document.Document.save


def save_without_links(doc, *args, **kwargs):
	"""
	The Sales Orders written as they are have none of the lines a save needs
	"""
	if doc.doctype == "Sales Order":
		doc.db_update()
		return doc
	return original_save(doc, *args, **kwargs)
