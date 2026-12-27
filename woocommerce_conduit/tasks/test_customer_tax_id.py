# Copyright (c) 2026, Karol Parzonka and Contributors
# See license.txt

from unittest.mock import MagicMock, patch

import frappe
from frappe import _dict
from frappe.tests import IntegrationTestCase
from frappe.utils import add_days, nowdate

from woocommerce_conduit.patches.v1 import fill_order_tax_id
from woocommerce_conduit.tasks import company_customer, customer_tax_id, sync_sales_orders
from woocommerce_conduit.tasks.customer_tax_id import (
	get_linked_documents,
	move_sales_order,
	validate_merge,
)
from woocommerce_conduit.tasks.order_customer import clean_tax_id, get_buyer_lock_name, normalise_tax_id
from woocommerce_conduit.tasks.test_sync_sales_orders import SERVER, TAX_ID_ROW, make_server, make_sync, nip
from woocommerce_conduit.woocommerce.doctype.woocommerce_order.woocommerce_order import WooCommerceOrder

# A NIP with its check digit right, which the tests' companies have
NIP = "1234567883"
OTHER_NIP = "5260250995"
THIRD_NIP = "9512345675"


def make_wc_order(order_id="31", **values) -> _dict:
	"""
	An order Ann Smith placed as a guest, as the sync loads it whole
	"""
	order = _dict(
		{
			"name": f"{SERVER}~{order_id}",
			"woocommerce_server": SERVER,
			"woocommerce_id": order_id,
			"customer_id": 0,
			"billing_first_name": "Ann",
			"billing_last_name": "Smith",
			"billing_company": "",
			"billing_email": "ann@example.com",
			"billing_phone": "555-0100",
			"billing_address_1": "Order Street 1",
			"billing_city": "Kraków",
			"billing_postcode": "30-001",
			"billing_country": "PL",
			"meta_data": "[]",
			**values,
		}
	)
	order.current_wc_api = MagicMock()
	return order


def insert_customer(name, tax_id=None, customer_type="Company", **values) -> str:
	frappe.get_doc(
		{
			"doctype": "Customer",
			"name": name,
			"customer_name": name,
			"customer_type": customer_type,
			"tax_id": tax_id,
			**values,
		}
	).db_insert()
	return name


def insert_sales_order(name, customer, woocommerce_id, **values) -> str:
	"""
	A submitted Sales Order of a shop order, written as it is, without the lines a real one has
	"""
	frappe.get_doc(
		{
			"doctype": "Sales Order",
			"name": name,
			"customer": customer,
			"docstatus": 1,
			"status": "To Deliver and Bill",
			"per_billed": 0,
			"woocommerce_server": SERVER,
			"woocommerce_id": woocommerce_id,
			**values,
		}
	).db_insert()
	return name


class TaxIdCase(IntegrationTestCase):
	def setUp(self):
		super().setUp()
		# Frappe rolls back once a class is done, and each test finds Customers by what the others left
		frappe.db.savepoint("test_customer_tax_id")
		self.addCleanup(frappe.db.rollback, save_point="test_customer_tax_id")
		server = make_server(customer_field_map=[TAX_ID_ROW])
		server.db_insert()
		for row in server.customer_field_map:
			row.db_insert()
		frappe.clear_document_cache("WooCommerce Server", SERVER)
		self.addCleanup(frappe.clear_document_cache, "WooCommerce Server", SERVER)


class TestCleanTaxId(IntegrationTestCase):
	def test_a_nip_is_kept_as_its_ten_digits_however_it_was_typed(self):
		for typed in (
			NIP,
			"PL1234567883",
			"pl 123-456-78-83",
			"123 456 78 83",
			"NIP: 123-456-78-83",
			"PL-123.456.78.83",
		):
			with self.subTest(typed=typed):
				self.assertEqual(clean_tax_id(typed), NIP)

	def test_a_nip_with_a_wrong_check_digit_is_none(self):
		# 1234567890 has the check digit 10, which no NIP has; a NIP never starts with 0
		for typed in ("1234567890", "1234567884", "PL1234567880", "0123456789", "12345678831", "123456788"):
			with self.subTest(typed=typed):
				self.assertEqual(clean_tax_id(typed), "")

	def test_the_vat_numbers_of_the_other_eu_states_keep_their_country_code(self):
		for typed, kept in (
			("DE 123 456 789", "DE123456789"),
			("ATU12345678", "ATU12345678"),
			("FR 12 345678901", "FR12345678901"),
			("NL123456789B01", "NL123456789B01"),
			("el123456789", "EL123456789"),
			("CZ 12345678", "CZ12345678"),
			("ESX1234567X", "ESX1234567X"),
		):
			with self.subTest(typed=typed):
				self.assertEqual(clean_tax_id(typed), kept)

	def test_what_is_not_a_tax_id_is_none(self):
		for typed in (
			None,
			"",
			" ",
			"-",
			"brak",
			"nie dotyczy",
			"123",
			"DE12345678",
			"US123456789",
			"XX1234567883",
		):
			with self.subTest(typed=typed):
				self.assertEqual(clean_tax_id(typed), "")

	def test_a_nip_written_after_nip_is_compared_as_the_nip(self):
		self.assertEqual(normalise_tax_id("NIP 123-456-78-83"), NIP)


class TestTaxIdChange(TaxIdCase):
	"""
	A tax ID added, changed or taken away in the shop after the Sales Order was made: flagged, the Customer kept
	"""

	def change(self, made_with, meta_data="[]", field_map=(TAX_ID_ROW,)):
		sync = make_sync(woocommerce_order_name=f"{SERVER}~31")
		sync.woocommerce_order = make_wc_order(meta_data=meta_data)
		server = make_server(customer_field_map=list(field_map))
		with patch.object(frappe, "get_cached_doc", return_value=server):
			return sync.get_tax_id_change(_dict(woocommerce_tax_id=made_with, customer="Ann Smith"))

	def test_a_tax_id_added_afterwards_is_flagged(self):
		issue = self.change("", nip("PL 123-456-78-83"))
		self.assertIn(f"The order's tax ID is now {NIP}, but the Sales Order was made with none", issue)
		self.assertIn("Ann Smith", issue)

	def test_a_tax_id_taken_away_or_changed_is_flagged(self):
		self.assertIn("is now none, but the Sales Order was made with " + NIP, self.change(NIP))
		self.assertIn(f"is now {OTHER_NIP}", self.change(NIP, nip(OTHER_NIP)))

	def test_the_same_tax_id_however_written_is_not(self):
		self.assertIsNone(self.change(NIP, nip("PL 123-456-78-83")))
		self.assertIsNone(self.change(None))
		# The Sales Orders made before the sync took only a valid one have it as it was typed
		self.assertIsNone(self.change("PL 123-456-78-83", nip(NIP)))
		self.assertIn("isn't a valid NIP", self.change("brak 1", nip("brak 1")))

	def test_what_is_not_a_tax_id_is_flagged_as_such(self):
		self.assertIn("isn't a valid NIP", self.change("", nip("123")))
		self.assertIn("is now 1234567880", self.change(NIP, nip("1234567880")))

	def test_a_shop_whose_map_reads_no_tax_id_never_knew_it(self):
		self.assertIsNone(self.change(NIP, field_map=()))

	def test_a_pull_follows_it(self):
		sync = make_sync(woocommerce_order_name=f"{SERVER}~31")
		sync.sales_order = MagicMock(
			docstatus=1,
			customer="Ann Smith",
			woocommerce_status="processing",
			woocommerce_tax_id="",
			woocommerce_sync_issue=None,
			flags=_dict(),
		)
		sync.woocommerce_order = make_wc_order(
			status="processing",
			customer_note=None,
			payment_method="bacs",
			payment_method_title="Transfer",
			woocommerce_date_modified="2026-10-30T10:00:00",
			meta_data=nip(NIP),
		)
		server = make_server(customer_field_map=[TAX_ID_ROW])
		with (
			patch.object(frappe, "get_cached_doc", return_value=server),
			patch.object(sync, "update_sales_order_items"),
			patch.object(sync_sales_orders, "follow_tax_id_change") as follow,
		):
			sync.update_sales_order(frozenset(), active=True)

		follow.assert_called_once_with(sync)


class TestCustomerGuards(TaxIdCase):
	"""
	A person can't put a shop order on a Customer of another tax ID than its order's by the Customer
	"""

	def setUp(self):
		super().setUp()
		self.ann = insert_customer("_Test WC Ann", customer_type="Individual")
		self.firm = insert_customer("_Test WC Firm", tax_id=NIP)

	def set_tax_id(self, customer, tax_id):
		doc = frappe.get_doc("Customer", customer)
		doc.tax_id = tax_id
		doc.flags.ignore_mandatory = True
		doc.save()

	def test_a_tax_id_is_not_given_to_a_customer_with_orders_placed_without_one(self):
		insert_sales_order("_Test WC SO A", self.ann, "41", woocommerce_tax_id="")

		with self.assertRaisesRegex(frappe.ValidationError, "_Test WC SO A"):
			self.set_tax_id(self.ann, NIP)

	def test_nor_changed_or_taken_away_from_a_company_with_orders(self):
		insert_sales_order("_Test WC SO F", self.firm, "42", woocommerce_tax_id=f"PL{NIP}")

		for tax_id in (OTHER_NIP, ""):
			with self.subTest(tax_id=tax_id), self.assertRaisesRegex(frappe.ValidationError, "_Test WC SO F"):
				self.set_tax_id(self.firm, tax_id)
		# Written otherwise, it is the same
		self.set_tax_id(self.firm, "PL 123-456-78-83")

	def test_a_customer_without_shop_orders_or_with_cancelled_ones_takes_one(self):
		insert_sales_order("_Test WC SO C", self.ann, "43", docstatus=2, woocommerce_tax_id="")
		# Made by hand, not of the shop
		insert_sales_order("_Test WC SO H", self.ann, "", woocommerce_server="")

		self.set_tax_id(self.ann, NIP)

		self.assertEqual(frappe.db.get_value("Customer", self.ann, "tax_id"), NIP)

	def test_a_customer_with_a_company_order_on_it_takes_its_tax_id(self):
		# The company's order on a person's Customer, made before: giving it the tax ID puts it right
		insert_sales_order("_Test WC SO P", self.ann, "44", woocommerce_tax_id=NIP)

		self.set_tax_id(self.ann, NIP)

	def merge(self, old, new):
		validate_merge(frappe.get_doc("Customer", old), "before_rename", old, new, True)

	def test_a_persons_customer_is_not_merged_with_a_companys(self):
		insert_sales_order("_Test WC SO A", self.ann, "41", woocommerce_tax_id="")

		for old, new in ((self.ann, self.firm), (self.firm, self.ann)):
			with self.subTest(old=old), self.assertRaisesRegex(frappe.ValidationError, "_Test WC SO A"):
				self.merge(old, new)

	def test_nor_two_companies(self):
		other = insert_customer("_Test WC Other", tax_id=OTHER_NIP)
		insert_sales_order("_Test WC SO O", other, "45", woocommerce_tax_id=OTHER_NIP)

		with self.assertRaisesRegex(frappe.ValidationError, "_Test WC SO O"):
			self.merge(other, self.firm)

	def test_customers_of_the_same_tax_id_or_without_shop_orders_merge(self):
		same = insert_customer("_Test WC Same", tax_id=f"PL{NIP}")
		insert_sales_order("_Test WC SO S", same, "46", woocommerce_tax_id=NIP)
		ann_too = insert_customer("_Test WC Ann Too", customer_type="Individual")
		insert_sales_order("_Test WC SO T", ann_too, "47", woocommerce_tax_id="")

		self.merge(same, self.firm)
		self.merge(ann_too, self.ann)
		# A company's Customer without shop orders takes the person's, being without them
		self.merge(insert_customer("_Test WC Empty", tax_id=OTHER_NIP), self.firm)

	def test_the_hooks_are_in_place(self):
		from woocommerce_conduit import hooks

		self.assertIn(
			"woocommerce_conduit.tasks.customer_tax_id.validate_merge",
			hooks.doc_events["Customer"]["before_rename"],
		)
		self.assertEqual(
			hooks.doc_events["Customer"]["validate"],
			[
				"woocommerce_conduit.tasks.company_customer.validate_company",
				"woocommerce_conduit.tasks.customer_tax_id.validate_tax_id_change",
			],
		)


def get_company() -> str | None:
	return frappe.db.get_value("Company", {}, "name", order_by="creation asc")


class SalesOrderCase(TaxIdCase):
	"""
	Real Sales Orders, of the site's company, which a move cancels and amends
	"""

	def setUp(self):
		super().setUp()
		self.company = get_company()
		if not self.company:
			self.skipTest("The site has no company")
		self.item = "_Test WC Move Item"
		if not frappe.db.exists("Item", self.item):
			frappe.get_doc(
				{
					"doctype": "Item",
					"item_code": self.item,
					"item_group": frappe.db.get_value("Item Group", {"is_group": 0}, "name"),
					"stock_uom": "Nos",
					"is_stock_item": 0,
				}
			).insert()
		self.firm = insert_customer("_Test WC Firm", tax_id=NIP)

	def make_sales_order(self, customer, woocommerce_id="31", hold=False) -> str:
		sales_order = frappe.get_doc(
			{
				"doctype": "Sales Order",
				"customer": customer,
				"company": self.company,
				"transaction_date": nowdate(),
				"delivery_date": add_days(nowdate(), 7),
				"po_no": f"10{woocommerce_id}",
				"woocommerce_server": SERVER,
				"woocommerce_id": woocommerce_id,
				"woocommerce_tax_id": "",
				"woocommerce_status": "processing",
				"items": [{"item_code": self.item, "qty": 1, "rate": 100}],
			}
		)
		sales_order.flags.created_by_sync = True
		sales_order.insert()
		sales_order.submit()
		if hold:
			sales_order.update_status("On Hold")
		return sales_order.name

	def make_sync(self, **order_values):
		sync = make_sync(woocommerce_order_name=f"{SERVER}~31")
		sync.woocommerce_order = make_wc_order(**order_values)
		return sync


class TestMoveSalesOrder(SalesOrderCase):
	def test_a_sales_order_is_amended_onto_its_orders_customer(self):
		for hold in (False, True):
			with self.subTest(hold=hold):
				name = self.make_sales_order(self.firm, hold=hold)
				sales_order = frappe.get_doc("Sales Order", name)

				amendment = frappe.get_doc("Sales Order", move_sales_order(sales_order, self.make_sync()))

				self.assertEqual(
					frappe.db.get_value("Sales Order", name, ["docstatus", "customer"]), (2, self.firm)
				)
				self.assertEqual((amendment.amended_from, amendment.docstatus), (name, 1))
				customer = frappe.db.get_value(
					"Customer", amendment.customer, ["customer_name", "customer_type", "tax_id"], as_dict=True
				)
				self.assertEqual(
					(customer.customer_name, customer.customer_type, customer.tax_id),
					("Ann Smith", "Individual", None),
				)
				# ERPNext filled the Customer's details in again
				self.assertEqual((amendment.customer_name, amendment.tax_id), ("Ann Smith", None))
				self.assertEqual(amendment.contact_email, "ann@example.com")
				self.assertIn("Order Street 1", amendment.address_display)
				self.assertEqual(amendment.woocommerce_tax_id, "")
				# What the shop knows it by stays
				self.assertEqual(
					(amendment.woocommerce_server, amendment.woocommerce_id, amendment.po_no),
					(SERVER, "31", "1031"),
				)
				self.assertEqual(amendment.status, "On Hold" if hold else "To Deliver and Bill")
				self.assertEqual(sales_order_comments(amendment.name), 1)
				self.assertEqual(sync_sales_orders.find_sales_order(SERVER, "31"), amendment.name)
				# Out of the way of the next one
				frappe.db.set_value(
					"Sales Order", amendment.name, {"woocommerce_id": f"moved-{hold}", "po_no": "moved"}
				)

	def test_what_links_to_a_sales_order_keeps_it_where_it_is(self):
		name = self.make_sales_order(self.firm)
		frappe.get_doc(
			{
				"doctype": "Payment Entry Reference",
				"name": "_Test WC PER",
				"parent": "_Test WC PE",
				"parenttype": "Payment Entry",
				"parentfield": "references",
				"reference_doctype": "Sales Order",
				"reference_name": name,
				"docstatus": 0,
			}
		).db_insert()

		self.assertEqual(get_linked_documents(name), ["Payment Entry _Test WC PE"])


def sales_order_comments(name) -> int:
	return frappe.db.count(
		"Comment", {"reference_doctype": "Sales Order", "reference_name": name, "comment_type": "Comment"}
	)


class TestConvertRealSalesOrders(SalesOrderCase):
	"""
	A Customer made a company with real Sales Orders (company_customer.py)
	"""

	def setUp(self):
		super().setUp()
		self.ann = insert_customer("_Test WC Ann", customer_type="Individual")
		lookup = patch.object(
			company_customer,
			"look_up_company",
			return_value={
				"status": "found",
				"source": "GUS",
				"name": "Ann's Firm",
				"address_line1": "Registry Street 5",
				"pincode": "00-001",
				"city": "Warszawa",
				"territory": "",
			},
		)
		lookup.start()
		self.addCleanup(lookup.stop)

	def as_company(self):
		doc = frappe.get_doc("Customer", self.ann)
		doc.customer_type = "Company"
		doc.tax_id = OTHER_NIP
		doc.flags.ignore_mandatory = True
		return doc

	def convert(self):
		plan = company_customer.plan_conversion(self.as_company())
		return plan, company_customer.convert(self.as_company(), "Ann's Firm", plan["move"])

	def test_in_place_the_sales_order_takes_the_companys_details(self):
		name = self.make_sales_order(self.ann)

		_plan, customer = self.convert()

		self.assertEqual(customer, self.ann)
		values = frappe.get_doc("Sales Order", name)
		self.assertEqual(
			(values.docstatus, values.woocommerce_tax_id, values.tax_id, values.customer_name),
			(1, OTHER_NIP, OTHER_NIP, "Ann's Firm"),
		)
		self.assertIn("Registry Street 5", values.address_display)

	def test_a_split_amends_the_untouched_order_and_leaves_the_paid_one(self):
		paid = self.make_sales_order(self.ann, woocommerce_id="32")
		frappe.db.set_value("Sales Order", paid, "advance_paid", 10)
		name = self.make_sales_order(self.ann, hold=True)

		plan, company = self.convert()

		self.assertEqual((plan["split"], plan["move"], plan["stay"]), (True, [name], [paid]))
		self.assertNotEqual(company, self.ann)
		self.assertEqual(frappe.db.get_value("Sales Order", paid, ["docstatus", "customer"]), (1, self.ann))
		self.assertEqual(frappe.db.get_value("Sales Order", name, "docstatus"), 2)
		amendment = frappe.get_doc("Sales Order", {"amended_from": name})
		self.assertEqual(
			(amendment.customer, amendment.tax_id, amendment.woocommerce_tax_id, amendment.status),
			(company, OTHER_NIP, OTHER_NIP, "On Hold"),
		)
		self.assertIn("Registry Street 5", amendment.address_display)
		self.assertEqual(amendment.woocommerce_tax_id_followed, "-")


class TestStatusStepOfARealSalesOrder(SalesOrderCase):
	"""
	What the shop's new status does to a real Sales Order, when Frappe refuses it (review R-04). Here for the
	real Sales Orders these tests make.
	"""

	def link_pick_list(self, name):
		# A submitted document made from it, which Frappe won't cancel the Sales Order with
		frappe.get_doc(
			{
				"doctype": "Pick List Item",
				"name": "_Test WC PL row",
				"parent": "_Test WC PL",
				"parenttype": "Pick List",
				"parentfield": "locations",
				"sales_order": name,
				"docstatus": 1,
			}
		).db_insert()

	def test_a_cancel_frappe_refuses_is_flagged_and_the_sales_order_stays(self):
		from woocommerce_conduit.tasks import order_status
		from woocommerce_conduit.woocommerce.doctype.woocommerce_server_order_status.woocommerce_server_order_status import (
			ACTION_CANCEL,
		)

		name = self.make_sales_order(self.firm)
		self.link_pick_list(name)
		sync = self.make_sync()
		sync.sales_order = frappe.get_doc("Sales Order", name)

		# As though another app's document linked it, which the pre-check doesn't know
		with (
			patch.object(order_status, "get_made_from", return_value=[]),
			patch.object(frappe, "log_error") as log_error,
		):
			sync.run_status_actions("cancelled", frozenset({ACTION_CANCEL}))

		log_error.assert_called_once()
		values = frappe.db.get_value(
			"Sales Order",
			name,
			["docstatus", "woocommerce_sync_issue", "woocommerce_finance_issue"],
			as_dict=True,
		)
		self.assertEqual(values.docstatus, 1)
		self.assertIn("Its status in WooCommerce is now cancelled", values.woocommerce_sync_issue)
		self.assertIn("Pick List", values.woocommerce_sync_issue)
		self.assertEqual(values.woocommerce_finance_issue, 1)
		self.assertEqual(sync.sales_order.docstatus, 1)

	def test_a_sales_order_something_was_made_from_is_closed(self):
		from woocommerce_conduit.woocommerce.doctype.woocommerce_server_order_status.woocommerce_server_order_status import (
			ACTION_CANCEL,
		)

		name = self.make_sales_order(self.firm)
		self.link_pick_list(name)
		sync = self.make_sync()
		sync.sales_order = frappe.get_doc("Sales Order", name)

		sync.run_status_actions("cancelled", frozenset({ACTION_CANCEL}))

		values = frappe.db.get_value("Sales Order", name, ["status", "woocommerce_sync_issue"], as_dict=True)
		self.assertEqual(values.status, "Closed")
		self.assertIn("Pick List _Test WC PL were made from it", values.woocommerce_sync_issue)


class TestFillOrderTaxId(SalesOrderCase):
	"""
	The patch that puts every Sales Order of a shop order on a Customer of its order's tax ID
	"""

	def run_patch(self, listed=None, whole=None, error=None):
		"""
		The patch, with `listed` the orders the shop lists by id, and `whole` those it gives one by one
		"""
		whole = whole or {}

		def load_wc_order(name):
			if name not in whole:
				raise frappe.DoesNotExistError
			return whole[name]

		with (
			patch.object(
				WooCommerceOrder, "load_records", return_value=listed or {}, side_effect=error
			) as load,
			patch.object(sync_sales_orders, "load_wc_order", side_effect=load_wc_order),
		):
			fill_order_tax_id.execute()
		return load

	def get(self, name, *fields):
		return frappe.db.get_value("Sales Order", name, list(fields))

	def test_a_sales_order_placed_with_its_customers_tax_id_gets_it(self):
		name = insert_sales_order("_Test WC SO 1", self.firm, "21")

		load = self.run_patch({"21": _dict(name=f"{SERVER}~21", meta_data=nip("PL 123-456-78-83"))})

		args, kwargs = next(call for call in load.call_args_list if call.args[0] == SERVER)
		self.assertEqual(args[1], {"21"})
		self.assertEqual((kwargs["fields"], kwargs["meta_keys"]), (["meta_data"], ["_billing_nip"]))
		self.assertEqual(
			self.get(name, "woocommerce_tax_id", "docstatus", "woocommerce_sync_issue"), (NIP, 1, None)
		)

	def test_one_placed_without_it_is_moved_to_the_orders_customer(self):
		name = self.make_sales_order(self.firm)
		frappe.db.set_value("Sales Order", name, "woocommerce_tax_id", None)

		self.run_patch({"31": _dict(name=f"{SERVER}~31", meta_data="[]")}, {f"{SERVER}~31": make_wc_order()})

		self.assertEqual(self.get(name, "docstatus", "woocommerce_tax_id"), (2, ""))
		amendment = sync_sales_orders.find_sales_order(SERVER, "31")
		self.assertNotEqual(amendment, name)
		customer = frappe.db.get_value("Sales Order", amendment, "customer")
		self.assertEqual(
			frappe.db.get_value("Customer", customer, ["customer_name", "tax_id"]), ("Ann Smith", None)
		)
		self.assertEqual(self.get(amendment, "woocommerce_tax_id", "woocommerce_sync_issue"), ("", None))

	def test_one_placed_with_another_tax_id_goes_to_that_companys_customer(self):
		other = insert_customer("_Test WC Other", tax_id=OTHER_NIP)
		name = self.make_sales_order(self.firm)
		frappe.db.set_value("Sales Order", name, "woocommerce_tax_id", OTHER_NIP)

		self.run_patch(
			whole={f"{SERVER}~31": make_wc_order(billing_company="Other", meta_data=nip(OTHER_NIP))}
		)

		amendment = sync_sales_orders.find_sales_order(SERVER, "31")
		self.assertEqual(self.get(amendment, "customer", "woocommerce_tax_id"), (other, OTHER_NIP))

	def test_what_was_typed_for_a_tax_id_on_a_customer_of_it_is_no_tax_id(self):
		brak = insert_customer("_Test WC Brak", tax_id="brak")
		name = self.make_sales_order(brak)
		frappe.db.set_value("Sales Order", name, "woocommerce_tax_id", "brak")

		self.run_patch(whole={f"{SERVER}~31": make_wc_order(meta_data=nip("brak"))})

		amendment = sync_sales_orders.find_sales_order(SERVER, "31")
		customer = frappe.db.get_value("Sales Order", amendment, "customer")
		self.assertNotEqual(customer, brak)
		self.assertIsNone(frappe.db.get_value("Customer", customer, "tax_id"))

	def test_a_moved_sales_order_that_gets_a_customer_issue_holds_its_invoice(self):
		name = self.make_sales_order(self.firm)
		frappe.db.set_value(
			"Sales Order",
			name,
			{
				"woocommerce_tax_id": "12345",
				"woocommerce_sync_issue": "Totals differ",
				"woocommerce_sync_issue_checked_on": "2026-12-01 10:00:00",
			},
		)

		self.run_patch(whole={f"{SERVER}~31": make_wc_order(meta_data=nip("12345"))})

		amendment = sync_sales_orders.find_sales_order(SERVER, "31")
		self.assertNotEqual(amendment, name)
		issue, finance, checked_on = self.get(
			amendment,
			"woocommerce_sync_issue",
			"woocommerce_finance_issue",
			"woocommerce_sync_issue_checked_on",
		)
		# What it had, and the tax ID that isn't one, which is new to whoever dealt with the flag
		self.assertTrue(issue.startswith("Totals differ; "))
		self.assertIn("12345", issue)
		self.assertEqual(finance, 1)
		self.assertIsNone(checked_on)

	def test_one_that_something_links_to_or_pays_is_flagged_not_moved(self):
		paid = insert_sales_order("_Test WC SO 2", self.firm, "22", advance_paid=100)
		linked = insert_sales_order(
			"_Test WC SO 3",
			self.firm,
			"23",
			woocommerce_sync_issue="Totals differ",
			woocommerce_sync_issue_checked_on="2026-12-01 10:00:00",
		)
		frappe.get_doc(
			{
				"doctype": "Sales Invoice Item",
				"name": "_Test WC SII",
				"parent": "_Test WC SINV",
				"parenttype": "Sales Invoice",
				"parentfield": "items",
				"sales_order": linked,
				"docstatus": 1,
			}
		).db_insert()
		listed = {
			"22": _dict(name=f"{SERVER}~22", meta_data="[]"),
			"23": _dict(name=f"{SERVER}~23", meta_data=nip(OTHER_NIP)),
		}

		self.run_patch(listed)
		self.run_patch(listed)

		self.assertEqual(self.get(paid, "docstatus", "woocommerce_tax_id"), (1, ""))
		self.assertEqual(
			self.get(paid, "woocommerce_sync_issue"),
			fill_order_tax_id.UNMOVED_ISSUE.format(
				"none", self.firm, NIP, "it is billed, delivered or paid in part"
			),
		)
		flagged = frappe.db.get_value(
			"Sales Order",
			linked,
			["woocommerce_tax_id", "woocommerce_sync_issue", "woocommerce_sync_issue_checked_on"],
			as_dict=True,
		)
		self.assertEqual(flagged.woocommerce_tax_id, OTHER_NIP)
		# Flagged once, after what it had, and to be looked at again
		self.assertEqual(
			flagged.woocommerce_sync_issue,
			"Totals differ; "
			+ fill_order_tax_id.UNMOVED_ISSUE.format(
				OTHER_NIP, self.firm, NIP, "Sales Invoice _Test WC SINV link to it"
			),
		)
		self.assertIsNone(flagged.woocommerce_sync_issue_checked_on)
		# Who to invoice is in question, for both
		self.assertEqual(self.get(paid, "woocommerce_finance_issue"), 1)
		self.assertEqual(self.get(linked, "woocommerce_finance_issue"), 1)

	def test_an_order_the_shop_deleted_is_flagged(self):
		name = insert_sales_order("_Test WC SO 4", self.firm, "24")

		self.run_patch()

		self.assertEqual(
			self.get(name, "woocommerce_sync_issue"),
			fill_order_tax_id.UNREAD_TAX_ID_ISSUE.format("the shop has deleted the order", self.firm),
		)

	def test_an_order_in_the_trash_is_read_on_its_own(self):
		name = insert_sales_order("_Test WC SO 5", self.firm, "25")

		self.run_patch(whole={f"{SERVER}~25": _dict(name=f"{SERVER}~25", meta_data=nip(NIP))})

		self.assertEqual(self.get(name, "woocommerce_tax_id", "woocommerce_sync_issue"), (NIP, None))

	def test_a_shop_that_can_not_be_read_fails_the_migrate(self):
		name = insert_sales_order("_Test WC SO 6", self.firm, "26")

		with self.assertRaises(ConnectionError):
			self.run_patch(error=ConnectionError("The shop is down"))

		self.assertEqual(self.get(name, "woocommerce_tax_id", "woocommerce_sync_issue"), (None, None))

	def test_a_disabled_shop_or_one_whose_map_reads_no_tax_id_is_flagged(self):
		name = insert_sales_order("_Test WC SO 7", self.firm, "27")
		frappe.db.set_value("WooCommerce Server", SERVER, "enabled", 0)

		self.run_patch()

		self.assertIn("is disabled", self.get(name, "woocommerce_sync_issue"))

		frappe.db.set_value("WooCommerce Server", SERVER, "enabled", 1)
		frappe.db.delete("WooCommerce Server Customer Field", {"parent": SERVER})
		frappe.clear_document_cache("WooCommerce Server", SERVER)
		frappe.db.set_value("Sales Order", name, "woocommerce_sync_issue", None)

		load = self.run_patch()

		self.assertIn("reads no tax ID", self.get(name, "woocommerce_sync_issue"))
		self.assertFalse([call for call in load.call_args_list if call.args[0] == SERVER])


class TestStaleFormKeepsTheFlag(SalesOrderCase):
	"""
	A flag doesn't change `modified`, so a form opened before it passes Frappe's check that it is the latest
	"""

	def test_a_form_opened_before_a_flag_doesnt_write_it_away(self):
		from woocommerce_conduit.tasks.order_status import flag_sales_order_issue, has_open_finance_issue

		name = self.make_sales_order(self.firm)
		stale = frappe.get_doc("Sales Order", name)
		flag_sales_order_issue(
			frappe.get_doc("Sales Order", name), "Placed as Ann Smith, but its Customer is Bob", finance=True
		)

		# An allowed-on-submit change, saved with what the form had before the flag
		stale.woocommerce_customer_note = "Leave it at the door"
		stale.save()

		stored = frappe.get_doc("Sales Order", name)
		self.assertEqual(stored.woocommerce_customer_note, "Leave it at the door")
		self.assertEqual(stored.woocommerce_sync_issue, "Placed as Ann Smith, but its Customer is Bob")
		self.assertTrue(has_open_finance_issue(stored))


class TestFollowTaxIdChange(SalesOrderCase):
	"""
	A tax ID added or changed in the shop after the Sales Order was made, which a pull follows (review R-11)
	"""

	def setUp(self):
		super().setUp()
		self.person = insert_customer("_Test WC Ann", customer_type="Individual")

	def pull(self, name, tax_id=OTHER_NIP, **order_values):
		sync = self.make_sync(meta_data=nip(tax_id) if tax_id else "[]", **order_values)
		sync.sales_order = frappe.get_doc("Sales Order", name)
		sync.sales_order.flags.created_by_sync = True
		# update_sales_order holds the tax ID's lock already (hold_tax_id_lock): a lock taken here would commit
		sync.hold_lock = MagicMock()
		with patch.object(frappe, "log_error") as self.log_error:
			customer_tax_id.follow_tax_id_change(sync)
		# A move's lookup of the Customer asks for it again, and the pull holds it
		held = get_buyer_lock_name(SERVER, tax_id, None, None)
		self.assertEqual({call.args[0] for call in sync.hold_lock.call_args_list} - {held}, set())
		return sync

	def amend_for(self, name, customer) -> str:
		"""
		A person's amendment of the Sales Order for another Customer, as the form's Cancel and Amend make it
		"""
		sales_order = frappe.get_doc("Sales Order", name)
		sales_order.flags.created_by_sync = True
		sales_order.cancel()
		amendment = frappe.copy_doc(sales_order)
		amendment.amended_from = name
		amendment.docstatus = 0
		amendment.customer = customer
		amendment.insert()
		amendment.submit()
		return amendment.name

	def sales_order(self, name) -> _dict:
		return frappe.db.get_value(
			"Sales Order",
			name,
			[
				"docstatus",
				"customer",
				"customer_name",
				"tax_id",
				"woocommerce_tax_id",
				"woocommerce_sync_issue",
				"woocommerce_finance_issue",
			],
			as_dict=True,
		)

	def customer(self, name) -> _dict:
		return frappe.db.get_value(
			"Customer", name, ["tax_id", "customer_name", "customer_type"], as_dict=True
		)

	def link_invoice(self, sales_order, docstatus):
		frappe.get_doc(
			{
				"doctype": "Sales Invoice",
				"name": f"_Test WC SI {docstatus}",
				"customer": self.person,
				"company": self.company,
				"docstatus": docstatus,
			}
		).db_insert()
		frappe.get_doc(
			{
				"doctype": "Sales Invoice Item",
				"name": f"_Test WC SI row {docstatus}",
				"parent": f"_Test WC SI {docstatus}",
				"parenttype": "Sales Invoice",
				"parentfield": "items",
				"sales_order": sales_order,
				"docstatus": docstatus,
			}
		).db_insert()

	def test_a_customer_without_other_orders_becomes_the_company(self):
		name = self.make_sales_order(self.person)

		sync = self.pull(name, billing_company="Ann's Firm")

		self.assertEqual(
			self.customer(self.person),
			{"tax_id": OTHER_NIP, "customer_name": "Ann's Firm", "customer_type": "Company"},
		)
		values = self.sales_order(name)
		self.assertEqual(
			(
				values.docstatus,
				values.customer,
				values.customer_name,
				values.tax_id,
				values.woocommerce_tax_id,
			),
			(1, self.person, "Ann's Firm", OTHER_NIP, OTHER_NIP),
		)
		# Noted, without holding the invoice
		self.assertIn(f"The order's tax ID is now {OTHER_NIP}", values.woocommerce_sync_issue)
		self.assertIn("Ann's Firm", values.woocommerce_sync_issue)
		self.assertEqual(values.woocommerce_finance_issue, 0)
		self.log_error.assert_not_called()
		# The next pull has nothing to follow
		self.assertIsNone(sync.get_tax_id_change(frappe.get_doc("Sales Order", name)))

	def test_without_a_company_name_the_customer_keeps_its_name(self):
		name = self.make_sales_order(self.person)

		self.pull(name)

		self.assertEqual(
			self.customer(self.person),
			{"tax_id": OTHER_NIP, "customer_name": "_Test WC Ann", "customer_type": "Individual"},
		)
		self.assertEqual(self.sales_order(name).woocommerce_tax_id, OTHER_NIP)

	def test_a_draft_invoice_does_not_stop_it(self):
		from erpnext.selling.doctype.sales_order.sales_order import make_sales_invoice

		name = self.make_sales_order(self.person)
		invoice = make_sales_invoice(name)
		invoice.insert()
		self.assertIsNone(invoice.tax_id)

		self.pull(name, billing_company="Ann's Firm")

		self.assertEqual(self.customer(self.person).tax_id, OTHER_NIP)
		# It takes the Customer's new name and tax ID when it is saved again
		invoice.reload()
		invoice.save()
		self.assertEqual((invoice.tax_id, invoice.customer_name), (OTHER_NIP, "Ann's Firm"))

	def test_an_invoiced_order_is_only_flagged(self):
		name = self.make_sales_order(self.person)
		self.link_invoice(name, 1)

		self.pull(name)

		self.assertIsNone(self.customer(self.person).tax_id)
		values = self.sales_order(name)
		self.assertEqual((values.docstatus, values.woocommerce_tax_id), (1, ""))
		self.assertIn(f"The order's tax ID is now {OTHER_NIP}", values.woocommerce_sync_issue)
		self.assertEqual(values.woocommerce_finance_issue, 1)

	def test_the_order_of_a_customer_with_other_orders_is_moved(self):
		other = self.make_sales_order(self.person, woocommerce_id="32")
		name = self.make_sales_order(self.person)

		sync = self.pull(name)

		# The person's other order stays theirs
		self.assertIsNone(self.customer(self.person).tax_id)
		self.assertEqual(self.sales_order(other).docstatus, 1)
		self.assertEqual(self.sales_order(name).docstatus, 2)
		# The pull carries on with the amendment, on a new Customer of the tax ID
		amendment = sync.sales_order
		self.assertEqual((amendment.amended_from, amendment.docstatus), (name, 1))
		self.assertEqual(self.customer(amendment.customer).tax_id, OTHER_NIP)
		self.assertEqual(amendment.woocommerce_tax_id, OTHER_NIP)
		self.assertEqual(sync_sales_orders.find_sales_order(SERVER, "31"), amendment.name)
		self.log_error.assert_not_called()

	def test_the_order_of_a_tax_id_another_customer_has_is_moved_to_it(self):
		name = self.make_sales_order(self.person)

		sync = self.pull(name, tax_id=NIP)

		self.assertIsNone(self.customer(self.person).tax_id)
		self.assertEqual((sync.sales_order.customer, sync.sales_order.woocommerce_tax_id), (self.firm, NIP))
		self.assertEqual(self.sales_order(name).docstatus, 2)

	def test_an_order_that_cant_be_moved_is_flagged(self):
		self.make_sales_order(self.person, woocommerce_id="32")
		name = self.make_sales_order(self.person)
		frappe.get_doc(
			{
				"doctype": "Payment Entry Reference",
				"name": "_Test WC PER",
				"parent": "_Test WC PE",
				"parenttype": "Payment Entry",
				"parentfield": "references",
				"reference_doctype": "Sales Order",
				"reference_name": name,
				"docstatus": 0,
			}
		).db_insert()

		sync = self.pull(name)

		values = self.sales_order(name)
		self.assertEqual((values.docstatus, values.customer), (1, self.person))
		self.assertIn(
			"It wasn't moved to the order's Customer, as Payment Entry _Test WC PE",
			values.woocommerce_sync_issue,
		)
		self.assertEqual(values.woocommerce_finance_issue, 1)
		self.assertEqual(sync.sales_order.name, name)

	def test_a_tax_id_taken_away_is_flagged(self):
		name = self.make_sales_order(self.firm)
		frappe.db.set_value("Sales Order", name, "woocommerce_tax_id", NIP)

		self.pull(name, tax_id=None)

		values = self.sales_order(name)
		self.assertEqual((values.customer, values.woocommerce_tax_id), (self.firm, NIP))
		self.assertIn("The order's tax ID is now none", values.woocommerce_sync_issue)
		self.assertEqual(values.woocommerce_finance_issue, 1)

	def test_a_sales_order_a_person_moved_takes_the_tax_id_of_its_order(self):
		# Amended for the Customer of the order's tax ID, or of none, with the tax ID it copied
		for customer, made_with, tax_id, kept in ((self.firm, "", NIP, NIP), (self.person, NIP, None, "")):
			with self.subTest(customer=customer):
				name = self.make_sales_order(customer, woocommerce_id=f"moved-{customer}")
				frappe.db.set_value("Sales Order", name, "woocommerce_tax_id", made_with)

				self.pull(name, tax_id=tax_id)

				values = self.sales_order(name)
				self.assertEqual((values.woocommerce_tax_id, values.woocommerce_sync_issue), (kept, None))

	def test_a_change_that_fails_is_flagged_and_rolled_back(self):
		name = self.make_sales_order(self.person)

		def give(sync, tax_id, before):
			frappe.db.set_value("Customer", self.person, "tax_id", tax_id)
			raise frappe.ValidationError("broken")

		with patch.object(customer_tax_id, "give_customer_tax_id", give):
			sync = self.pull(name)

		self.assertIsNone(self.customer(self.person).tax_id)
		values = self.sales_order(name)
		self.assertIn("its Customer could not be given it: broken", values.woocommerce_sync_issue)
		self.assertEqual(values.woocommerce_finance_issue, 1)
		self.log_error.assert_called_once()
		self.assertEqual(sync.sales_order.docstatus, 1)

	def test_a_move_that_fails_is_flagged_and_rolled_back(self):
		self.make_sales_order(self.person, woocommerce_id="32")
		name = self.make_sales_order(self.person)

		def move(sales_order, sync):
			sales_order.cancel()
			raise frappe.ValidationError("broken")

		with patch.object(customer_tax_id, "move_sales_order", move):
			sync = self.pull(name)

		values = self.sales_order(name)
		self.assertEqual(values.docstatus, 1)
		self.assertIn("it could not be moved to the order's Customer: broken", values.woocommerce_sync_issue)
		self.assertEqual(values.woocommerce_finance_issue, 1)
		# As the database has it, for the rest of the pull
		self.assertEqual((sync.sales_order.name, sync.sales_order.docstatus), (name, 1))

	def test_a_persons_amendment_for_another_customer_takes_its_tax_id(self):
		from woocommerce_conduit import hooks

		self.assertIn(
			"woocommerce_conduit.tasks.customer_tax_id.take_customer_tax_id",
			hooks.doc_events["Sales Order"]["validate"],
		)
		name = self.make_sales_order(self.person)
		sales_order = frappe.get_doc("Sales Order", name)
		sales_order.flags.created_by_sync = True
		sales_order.cancel()
		# As the form's Amend makes it, for the Customer of the order's new tax ID
		amendment = frappe.copy_doc(sales_order)
		amendment.amended_from = name
		amendment.docstatus = 0
		amendment.customer = self.firm
		amendment.insert()
		self.assertEqual(amendment.woocommerce_tax_id, NIP)

		# Picked back, it has the one it copied
		amendment.customer = self.person
		amendment.save()
		self.assertEqual(amendment.woocommerce_tax_id, "")

		amendment.customer = self.firm
		amendment.submit()
		# The order has the tax ID now: nothing to flag
		self.pull(amendment.name, tax_id=NIP)
		values = self.sales_order(amendment.name)
		self.assertEqual((values.woocommerce_tax_id, values.woocommerce_sync_issue), (NIP, None))

	def test_a_nip_typed_by_mistake_stays_off_the_customer_a_person_picked(self):
		# The sync made the order a company's; a person amended it for the buyer, who has no company
		name = self.make_sales_order(self.firm)
		frappe.db.set_value(
			"Sales Order", name, {"woocommerce_tax_id": NIP, "woocommerce_tax_id_followed": NIP}
		)
		amendment = self.amend_for(name, self.person)
		self.assertEqual(
			frappe.db.get_value(
				"Sales Order", amendment, ["woocommerce_tax_id", "woocommerce_tax_id_followed"]
			),
			("", NIP),
		)

		for _pull in range(3):
			sync = self.pull(amendment, tax_id=NIP)
			self.assertEqual(sync.sales_order.name, amendment)

		values = self.sales_order(amendment)
		self.assertEqual(
			(values.docstatus, values.customer, values.woocommerce_tax_id, values.woocommerce_sync_issue),
			(1, self.person, "", None),
		)
		self.assertIsNone(self.customer(self.person).tax_id)

		# Another tax ID on the order is followed again
		self.pull(amendment, tax_id=OTHER_NIP)
		self.assertEqual(self.customer(self.person).tax_id, OTHER_NIP)

	def test_a_sales_order_made_before_the_record_was_kept_is_amended_so_too(self):
		# Nothing in woocommerce_tax_id_followed: the tax ID it was made with stands in for it
		name = self.make_sales_order(self.firm)
		frappe.db.set_value("Sales Order", name, "woocommerce_tax_id", NIP)
		amendment = self.amend_for(name, self.person)

		self.pull(amendment, tax_id=NIP)

		self.assertEqual(self.sales_order(amendment).customer, self.person)
		self.assertIsNone(self.customer(self.person).tax_id)

	def test_a_tax_id_changed_twice_is_followed_each_time(self):
		name = self.make_sales_order(self.person)

		self.pull(name)
		self.pull(name)
		self.assertEqual(self.customer(self.person).tax_id, OTHER_NIP)

		self.pull(name, tax_id=THIRD_NIP)

		self.assertEqual(self.customer(self.person).tax_id, THIRD_NIP)
		values = frappe.db.get_value(
			"Sales Order", name, ["woocommerce_tax_id", "woocommerce_tax_id_followed"], as_dict=True
		)
		self.assertEqual(
			(values.woocommerce_tax_id, values.woocommerce_tax_id_followed), (THIRD_NIP, THIRD_NIP)
		)

	def test_a_flag_a_person_dealt_with_stays_dealt_with(self):
		name = self.make_sales_order(self.person)
		self.link_invoice(name, 1)
		self.pull(name)
		flagged = self.sales_order(name).woocommerce_sync_issue
		frappe.db.set_value(
			"Sales Order",
			name,
			{
				"woocommerce_sync_issue_checked_by": "Administrator",
				"woocommerce_sync_issue_checked_on": "2026-12-16 10:00:00",
			},
		)

		self.pull(name)

		values = frappe.db.get_value(
			"Sales Order", name, ["woocommerce_sync_issue", "woocommerce_sync_issue_checked_on"], as_dict=True
		)
		self.assertEqual(values.woocommerce_sync_issue, flagged)
		self.assertIsNotNone(values.woocommerce_sync_issue_checked_on)

	def test_a_tax_id_only_a_disabled_customer_has_is_flagged(self):
		old = insert_customer("_Test WC Old Firm", tax_id=OTHER_NIP, disabled=1)
		name = self.make_sales_order(self.person)

		sync = self.pull(name)

		self.assertIsNone(self.customer(self.person).tax_id)
		self.assertEqual(sync.sales_order.name, name)
		values = self.sales_order(name)
		self.assertEqual((values.docstatus, values.customer), (1, self.person))
		self.assertIn(f"Customer {old}, which is disabled, has that tax ID", values.woocommerce_sync_issue)
		self.assertEqual(values.woocommerce_finance_issue, 1)

	def test_a_new_sales_order_records_the_tax_id_it_was_made_with(self):
		sync = self.make_sync(meta_data=nip(OTHER_NIP))
		sync.order_tax_id = OTHER_NIP
		sync.customer = _dict(name=self.person)
		sync.billing_address = sync.shipping_address = sync.recipient_contact = sync.contact = None
		sales_order = _dict()

		sync.set_customer_in_sales_order(sales_order)

		self.assertEqual(sales_order.woocommerce_tax_id_followed, OTHER_NIP)
		sync.order_tax_id = ""
		sync.set_customer_in_sales_order(sales_order)
		self.assertEqual(sales_order.woocommerce_tax_id_followed, "-")


class TestTaxIdLock(SalesOrderCase):
	"""
	The lock of a tax ID a pull may follow is taken before the pull writes anything (review R-11)
	"""

	def lock_taken(self, tax_id, **values) -> list:
		self.orders = getattr(self, "orders", 40) + 1
		name = self.make_sales_order(self.firm, woocommerce_id=str(self.orders))
		if values:
			frappe.db.set_value("Sales Order", name, values)
		sync = self.make_sync(meta_data=nip(tax_id) if tax_id else "[]")
		sync.sales_order = frappe.get_doc("Sales Order", name)
		sync.hold_lock = MagicMock()
		customer_tax_id.hold_tax_id_lock(sync)
		return [call.args[0] for call in sync.hold_lock.call_args_list]

	def test_only_a_tax_id_a_pull_may_follow_is_locked(self):
		self.assertEqual(self.lock_taken(OTHER_NIP), [get_buyer_lock_name(SERVER, OTHER_NIP, None, None)])
		# The one it was made with, none, or one dealt with already
		self.assertEqual(self.lock_taken(NIP, woocommerce_tax_id=NIP), [])
		self.assertEqual(self.lock_taken(None), [])
		self.assertEqual(self.lock_taken(OTHER_NIP, woocommerce_tax_id_followed=OTHER_NIP), [])

	def test_the_pull_takes_it_before_its_first_write(self):
		events = []
		sync = make_sync(woocommerce_order_name=f"{SERVER}~31")
		sync.sales_order = MagicMock(
			docstatus=1,
			customer="Ann Smith",
			woocommerce_status="processing",
			woocommerce_sync_issue=None,
			flags=_dict(),
		)
		sync.sales_order.db_set.side_effect = lambda *args, **kwargs: events.append("write")
		sync.woocommerce_order = make_wc_order(
			status="processing",
			customer_note=None,
			payment_method="bacs",
			payment_method_title="Transfer",
			woocommerce_date_modified="2026-10-30T10:00:00",
			meta_data=nip(OTHER_NIP),
		)
		with (
			patch.object(frappe, "get_cached_doc", return_value=make_server(customer_field_map=[TAX_ID_ROW])),
			patch.object(sync, "update_sales_order_items"),
			patch.object(
				sync_sales_orders, "hold_tax_id_lock", side_effect=lambda sync: events.append("lock")
			),
			patch.object(sync_sales_orders, "follow_tax_id_change"),
		):
			sync.update_sales_order(frozenset(), active=True)

		self.assertEqual(events[0], "lock")
		self.assertIn("write", events)
