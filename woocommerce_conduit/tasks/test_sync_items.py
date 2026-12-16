# Copyright (c) 2025, Karol Parzonka and Contributors
# See license.txt

import json
from unittest.mock import MagicMock, call, patch

import frappe
from frappe import _dict
from frappe.tests import IntegrationTestCase

from woocommerce_conduit.install import ITEM_LINK_FIELDS, remove_item_links_from_variant_fields
from woocommerce_conduit.tasks import field_map, sync_items
from woocommerce_conduit.tasks.sync_items import (
	ERPNextItemToSync,
	SynchroniseItem,
	add_product_prices,
	find_item_by_sku,
	get_item_field_changes,
	get_primary_connection,
	set_default_warehouse,
	to_item_name,
	validate_primary_connection,
	validate_unique_connections,
	values_match,
)
from woocommerce_conduit.woocommerce.doctype.woocommerce_product.woocommerce_product import (
	WooCommerceProduct,
)


def make_sync(**kwargs) -> SynchroniseItem:
	return SynchroniseItem(**kwargs)


def make_product(**values) -> WooCommerceProduct:
	with patch.object(WooCommerceProduct, "_init_api", return_value=[]):
		return frappe.get_doc(
			{
				"doctype": "WooCommerce Product",
				"name": "one.example.com~1",
				"woocommerce_server": "one.example.com",
				"woocommerce_id": "1",
				"woocommerce_name": "Mug",
				"images": "[]",
				"attributes": "[]",
				**values,
			}
		)  # type: ignore


class TestValueComparison(IntegrationTestCase):
	def test_woocommerce_strings_match_erpnext_numbers(self):
		self.assertTrue(values_match(10.0, "10.00"))
		self.assertTrue(values_match(0, ""))
		self.assertTrue(values_match(None, ""))
		self.assertFalse(values_match(10.0, "12"))
		self.assertFalse(values_match(1, "one"))
		self.assertFalse(values_match("Mug", "Cup"))

	def test_item_names_are_capped(self):
		self.assertEqual(len(to_item_name("M" * 200)), 140)
		self.assertEqual(to_item_name("Mug"), "Mug")
		self.assertIsNone(to_item_name(None))

	def test_item_names_are_plain_text_and_an_entity_is_not_cut(self):
		self.assertEqual(to_item_name("Sleeves &amp; Toploader"), "Sleeves & Toploader")
		# Capped after unescaping, or the name would end in "&a"
		self.assertEqual(to_item_name("M" * 138 + "&amp;"), "M" * 138 + "&")


class TestSyncDirection(IntegrationTestCase):
	def run_sync(
		self,
		item_modified: str,
		date_modified: str,
		date_modified_gmt: str,
		last_sync_hash=None,
		force_update=True,
	):
		item = _dict(
			modified=item_modified,
			woocommerce_servers=[_dict(idx=1, woocommerce_last_sync_hash=last_sync_hash)],
		)
		product = _dict(woocommerce_date_modified=date_modified, date_modified_gmt=date_modified_gmt)
		sync = make_sync(
			item=ERPNextItemToSync(item=item, item_woocommerce_server_idx=1),  # type: ignore
			force_update=force_update,
		)
		sync.woocommerce_product = product  # type: ignore

		with (
			patch("frappe.utils.data.get_system_timezone", return_value="Europe/Warsaw"),
			patch.object(SynchroniseItem, "update_item") as update_item,
		):
			sync.sync_wc_product_with_erpnext_item()
		return update_item

	def test_dates_are_compared_in_the_same_timezone(self):
		# The Item was saved at 10:30 in Warsaw (09:30 UTC), the product at 09:45 UTC in a UTC shop, so the
		# product is the newer one, although its local date_modified reads earlier than the Item's
		update_item = self.run_sync("2025-01-10 10:30:00", "2025-01-10T09:45:00", "2025-01-10T09:45:00")

		update_item.assert_called_once()

	def test_an_item_edited_in_erpnext_since_is_left_alone(self):
		update_item = self.run_sync("2025-01-10 11:00:00", "2025-01-10T09:45:00", "2025-01-10T09:45:00")

		update_item.assert_not_called()

	def test_a_matching_sync_hash_read_back_as_a_datetime_skips_the_sync(self):
		update_item = self.run_sync(
			"2025-01-10 10:30:00",
			"2025-01-10T09:45:00",
			"2025-01-10T09:45:00",
			last_sync_hash=frappe.utils.get_datetime("2025-01-10 09:45:00"),
		)

		update_item.assert_not_called()

	def test_a_linked_item_is_only_pulled_on_request(self):
		# The product is newer, but only a manual sync updates an Item that already exists
		update_item = self.run_sync(
			"2025-01-10 10:30:00", "2025-01-10T09:45:00", "2025-01-10T09:45:00", force_update=False
		)

		update_item.assert_not_called()


class TestItemCreation(IntegrationTestCase):
	def create_prices(self, product, server):
		item = _dict(name="MUG-1")
		sync = make_sync(
			item=ERPNextItemToSync(item=item, item_woocommerce_server_idx=1),  # type: ignore
			woocommerce_product=product,
		)
		with patch.object(SynchroniseItem, "_insert_item_price") as insert_item_price:
			sync.create_item_prices(server)  # type: ignore
		return insert_item_price

	def test_prices_are_pulled_into_the_price_lists(self):
		product = make_product(
			type="simple",
			regular_price="12.50",
			sale_price="10",
			date_on_sale_from="2025-01-10T00:00:00",
			date_on_sale_to=None,
		)
		server = _dict(price_list="Standard Selling", sales_price_list="Sale")

		insert_item_price = self.create_prices(product, server)

		self.assertEqual(
			[c.args for c in insert_item_price.call_args_list], [("Standard Selling", 12.5), ("Sale", 10.0)]
		)
		self.assertEqual(
			insert_item_price.call_args_list[1].kwargs["valid_from"], frappe.utils.getdate("2025-01-10")
		)

	def test_no_sale_and_no_price_list_create_nothing(self):
		product = make_product(type="simple", regular_price="12.50", sale_price="")

		insert_item_price = self.create_prices(product, _dict(price_list=None, sales_price_list="Sale"))

		insert_item_price.assert_not_called()

	def test_a_variable_product_has_no_prices_of_its_own(self):
		product = make_product(type="variable", regular_price="12.50")

		insert_item_price = self.create_prices(product, _dict(price_list="Standard Selling"))

		insert_item_price.assert_not_called()

	def insert_price(self, existing_price):
		sync = make_sync(item=ERPNextItemToSync(item=_dict(name="MUG-1"), item_woocommerce_server_idx=1))  # type: ignore
		with (
			patch.object(frappe.db, "exists", return_value=existing_price),
			patch.object(frappe, "get_doc") as get_doc,
		):
			sync._insert_item_price("Standard Selling", 12.5)
		return get_doc

	def test_a_price_list_without_a_price_takes_the_products(self):
		get_doc = self.insert_price(existing_price=None)

		self.assertEqual(get_doc.call_args.args[0]["price_list_rate"], 12.5)
		# Not pushed straight back to the shop it came from
		self.assertTrue(get_doc.return_value.flags.created_by_sync)
		get_doc.return_value.insert.assert_called_once()

	def test_a_price_list_with_a_price_keeps_it(self):
		self.insert_price(existing_price="PRICE-1").assert_not_called()

	def add_product_prices(self, rows):
		"""
		What add_product_prices gives create_item_prices for an order's Item with these connections
		"""
		item = _dict(
			name="MUG-1", woocommerce_servers=[_dict(idx=idx, **row) for idx, row in enumerate(rows, 1)]
		)
		product = make_product(woocommerce_id="7")
		server = _dict(name="one.example.com", price_list="Shop")
		syncs = []
		with (
			patch.object(frappe, "get_doc", return_value=item),
			patch.object(
				SynchroniseItem,
				"create_item_prices",
				autospec=True,
				side_effect=lambda sync, _s: syncs.append(sync),
			) as create_item_prices,
		):
			add_product_prices("MUG-1", product, server)  # type: ignore
		if syncs:
			create_item_prices.assert_called_once_with(syncs[0], server)
		return syncs, product

	def test_an_orders_item_without_a_price_takes_its_products(self):
		# Linked to two shops, the price comes from the order's
		syncs, product = self.add_product_prices(
			[
				{"woocommerce_server": "two.example.com", "woocommerce_id": "7"},
				{"woocommerce_server": "one.example.com", "woocommerce_id": "7"},
			]
		)

		self.assertEqual(len(syncs), 1)
		self.assertEqual(syncs[0].item.item_woocommerce_server_idx, 2)
		self.assertIs(syncs[0].woocommerce_product, product)

	def test_an_item_no_longer_linked_to_the_product_takes_nothing(self):
		syncs, _product = self.add_product_prices(
			[{"woocommerce_server": "one.example.com", "woocommerce_id": "8"}]
		)
		self.assertEqual(syncs, [])

	def test_a_variation_without_its_parent_is_not_created(self):
		product = make_product(type="variation", parent_id=5, attributes="[]")
		sync = make_sync(woocommerce_product=product)

		with (
			patch.object(SynchroniseItem, "create_or_update_item_attributes"),
			patch.object(SynchroniseItem, "_get_or_create_parent_item", return_value=None),
			self.assertRaises(frappe.ValidationError),
		):
			sync._handle_product_variants(frappe.new_doc("Item"))  # type: ignore


class TestItemOfTheSku(IntegrationTestCase):
	def find(self, sku="MOWER-1", has_variants=False, disabled=(), templates=(), linked=()):
		"""
		find_item_by_sku when an Item has the SKU as its code and another as its barcode. `linked` are linked
		to a product of the server already.
		"""

		def exists(doctype, filters):
			# An Item's name, as the Item has it
			if doctype == "Item":
				return filters
			return filters["parent"] in linked

		def get_value(doctype, item_code, fields, as_dict=False):
			return _dict(disabled=int(item_code in disabled), has_variants=int(item_code in templates))

		with (
			patch.object(frappe.db, "exists", side_effect=exists),
			patch.object(frappe, "get_all", return_value=["BARCODED"]),
			patch.object(frappe.db, "get_value", side_effect=get_value),
		):
			return find_item_by_sku("one.example.com", sku, has_variants=has_variants)

	def test_the_item_of_the_code_comes_before_the_one_of_the_barcode(self):
		self.assertEqual(self.find(sku=" MOWER-1 "), "MOWER-1")
		self.assertEqual(self.find(disabled={"MOWER-1"}), "BARCODED")
		self.assertEqual(self.find(linked={"MOWER-1"}), "BARCODED")
		self.assertIsNone(self.find(linked={"MOWER-1", "BARCODED"}))

	def test_a_template_only_for_a_variable_product(self):
		self.assertEqual(self.find(templates={"MOWER-1"}), "BARCODED")
		self.assertEqual(self.find(has_variants=True, templates={"BARCODED"}), "BARCODED")
		self.assertIsNone(self.find(has_variants=True))

	def test_nothing_without_a_sku(self):
		self.assertIsNone(find_item_by_sku("one.example.com", " "))


class TestItemCodeTaken(IntegrationTestCase):
	def create(self, name_by, found=None, **product):
		"""
		create_item, with all but the choice between linking an Item and making one mocked
		"""
		sync = make_sync(woocommerce_product=make_product(sku="MOWER-1", **product))
		server = _dict(name="one.example.com", name_by=name_by, company="Prestige Garden")
		item = MagicMock(woocommerce_servers=[_dict(idx=1, woocommerce_server="one.example.com")])
		with (
			# A mock of the Item's, so item.mock_calls shows whether it comes after the insert
			patch.object(sync_items, "set_default_warehouse", item.set_default_warehouse),
			patch.object(frappe, "get_cached_doc", return_value=server),
			patch.object(sync_items, "find_item_by_sku", return_value=found) as find_item_by_sku,
			patch.object(SynchroniseItem, "link_item") as link_item,
			patch.object(frappe, "new_doc", return_value=item),
			patch.object(SynchroniseItem, "_handle_product_variants"),
			patch.object(SynchroniseItem, "_set_core_item_fields"),
			patch.object(SynchroniseItem, "_set_item_tax_template"),
			patch.object(SynchroniseItem, "set_item_fields", return_value=(False, item)),
			patch.object(SynchroniseItem, "create_item_prices"),
			patch.object(SynchroniseItem, "set_sync_hash"),
		):
			sync.create_item()
		return find_item_by_sku, link_item, item

	def test_a_product_is_linked_to_the_item_of_its_sku(self):
		find_item_by_sku, link_item, item = self.create("Product SKU", found="MOWER-1", type="simple")

		find_item_by_sku.assert_called_once_with("one.example.com", "MOWER-1", has_variants=False)
		self.assertEqual(link_item.call_args.args[0], "MOWER-1")
		item.insert.assert_not_called()
		# link_item sets it on the Item it links
		item.set_default_warehouse.assert_not_called()

	def test_a_variable_product_is_linked_to_a_template(self):
		find_item_by_sku, *_ = self.create("Product SKU", type="variable")

		self.assertTrue(find_item_by_sku.call_args.kwargs["has_variants"])

	def test_without_an_item_of_the_sku_one_is_made(self):
		_find_item_by_sku, link_item, item = self.create("Product SKU", type="simple")

		link_item.assert_not_called()
		item.insert.assert_called_once()

	def test_items_named_by_id_are_not_linked_by_sku(self):
		find_item_by_sku, link_item, item = self.create("WooCommerce ID", found="MOWER-1", type="simple")

		find_item_by_sku.assert_not_called()
		link_item.assert_not_called()
		item.insert.assert_called_once()

	def test_a_made_item_gets_the_default_warehouse_of_the_company_after_its_insert(self):
		_find_item_by_sku, _link_item, item = self.create("WooCommerce ID", type="simple")

		# Not before, as ERPNext gives an Item without defaults those of its Item Group
		steps = [step for step in item.mock_calls if step[0] in ("insert", "set_default_warehouse")]
		self.assertEqual(steps, [call.insert(), call.set_default_warehouse(item.name, "Prestige Garden")])

	def test_a_linked_item_takes_the_prices_and_the_warehouse_it_lacks(self):
		sync = make_sync(woocommerce_product=make_product(sku="MOWER-1"))
		server = _dict(name="one.example.com", company="Prestige Garden")
		item = MagicMock(flags=_dict())
		item.append.return_value = _dict(idx=2)
		with (
			patch.object(sync_items, "set_default_warehouse", item.set_default_warehouse),
			patch.object(frappe, "get_doc", return_value=item),
			patch.object(SynchroniseItem, "create_item_prices") as create_item_prices,
			patch.object(SynchroniseItem, "set_sync_hash") as set_sync_hash,
		):
			sync.link_item("MOWER-1", server)  # type: ignore

		item.append.assert_called_once_with(
			"woocommerce_servers",
			{"woocommerce_server": "one.example.com", "woocommerce_id": "1", "enable_sync": 1},
		)
		item.save.assert_called_once()
		self.assertTrue(item.flags.created_by_sync)
		self.assertEqual((sync.item.item, sync.item.item_woocommerce_server_idx), (item, 2))  # type: ignore
		create_item_prices.assert_called_once_with(server)
		set_sync_hash.assert_called_once()
		# After the save, which gives an Item without defaults those of its Item Group
		steps = [step for step in item.mock_calls if step[0] in ("save", "set_default_warehouse")]
		self.assertEqual(steps, [call.save(), call.set_default_warehouse("MOWER-1", "Prestige Garden")])

	def test_a_taken_code_gets_a_number(self):
		for name_by, sku, code in (
			("WooCommerce ID", "MOWER-1", "1"),
			("Product SKU", " MOWER-1 ", "MOWER-1"),
			("Product SKU", "", "1"),
		):
			item = MagicMock()
			sync = make_sync(woocommerce_product=make_product(sku=sku))
			server = _dict(name="one.example.com", name_by=name_by, uom="Nos", item_group="Products")
			with patch.object(
				sync_items, "append_number_if_name_exists", return_value=f"{code}-1"
			) as append_number_if_name_exists:
				sync._set_core_item_fields(item, server)  # type: ignore

			append_number_if_name_exists.assert_called_once_with("Item", code)
			self.assertEqual(item.item_code, f"{code}-1")


class TestDefaultWarehouse(IntegrationTestCase):
	def set_default_warehouse(self, company_warehouse):
		with (
			patch.object(frappe, "get_cached_value", return_value=company_warehouse) as get_cached_value,
			patch.object(sync_items, "set_item_default") as set_item_default,
		):
			set_default_warehouse("MUG-1", "Prestige Garden")

		get_cached_value.assert_called_once_with("Company", "Prestige Garden", "default_warehouse")
		return set_item_default

	def test_the_item_gets_the_default_warehouse_of_the_company(self):
		# ERPNext's own, which keeps a warehouse the Item has for the company and fills an empty one
		self.set_default_warehouse("Stores - PG").assert_called_once_with(
			"MUG-1", "Prestige Garden", "default_warehouse", "Stores - PG"
		)

	def test_a_company_without_a_default_warehouse_gives_none(self):
		self.set_default_warehouse(None).assert_not_called()


class TestItemFields(IntegrationTestCase):
	def set_item_fields(self, item, product):
		server = _dict(
			item_field_map=[
				_dict(erpnext_field_name="description | Description", woocommerce_field_name="$.sku"),
				_dict(erpnext_field_name="weight_per_unit | Weight", woocommerce_field_name="$.weight"),
			]
		)
		sync = make_sync(woocommerce_product=product)
		with patch("frappe.get_cached_doc", return_value=server):
			return sync.set_item_fields(item)

	def test_an_unchanged_product_does_not_change_the_item(self):
		item = frappe.new_doc("Item")
		item.description = "MUG-1"
		item.weight_per_unit = 1.5

		modified, _item = self.set_item_fields(item, make_product(sku="MUG-1", weight="1.50"))

		self.assertFalse(modified)

	def test_changed_fields_are_copied(self):
		item = frappe.new_doc("Item")
		item.description = "MUG-1"
		item.weight_per_unit = 1.5

		modified, item = self.set_item_fields(item, make_product(sku="MUG-2", weight="1.50"))

		self.assertTrue(modified)
		self.assertEqual(item.description, "MUG-2")

	def map_fields(self, item, product, *rows, item_groups=(), runs=1):
		server = _dict(
			item_field_map=[
				_dict(erpnext_field_name=field, woocommerce_field_name=path, idx=idx)
				for idx, (field, path) in enumerate(rows, start=1)
			]
		)
		# The Item Groups that exist, by the name as the database spells it
		groups = {group.lower(): group for group in item_groups}
		frappe.flags.pop(field_map.LOGGED_PROBLEMS_FLAG, None)
		with (
			patch("frappe.get_cached_doc", return_value=server),
			patch.object(
				frappe.db,
				"exists",
				side_effect=lambda doctype, name=None, *args, **kwargs: groups.get(name.lower()),
			),
			patch.object(frappe, "log_error") as log_error,
		):
			for _run in range(runs):
				modified, item = make_sync(woocommerce_product=product).set_item_fields(item)
		return modified, item, log_error

	def test_a_meta_value_is_found_by_its_key(self):
		product = make_product(
			meta_data='[{"key": "_brand", "value": "Stihl"}, {"key": "_gtin", "value": "590"}]'
		)

		_modified, item, _log_error = self.map_fields(
			frappe.new_doc("Item"), product, ("item_name | Item Name", "$.meta_data[?key=='_gtin'].value")
		)

		self.assertEqual(item.item_name, "590")

	def test_a_category_becomes_the_item_group_of_its_name(self):
		product = make_product(categories='[{"id": 5, "name": "mowers", "slug": "mowers"}]')

		_modified, item, _log_error = self.map_fields(
			frappe.new_doc("Item"),
			product,
			("item_group | Item Group", "$.categories[0].name"),
			item_groups=["Mowers"],
		)

		# As the database spells it, so the next sync doesn't take it for a change
		self.assertEqual(item.item_group, "Mowers")

	def test_mapped_text_is_unescaped_except_into_html(self):
		product = make_product(woocommerce_name="Sleeves &amp; Toploader")

		_modified, item, _log_error = self.map_fields(
			frappe.new_doc("Item"),
			product,
			("item_name | Item Name", "$.woocommerce_name"),
			("description | Description", "$.woocommerce_name"),
		)

		self.assertEqual(item.item_name, "Sleeves & Toploader")
		# The description is HTML, where the escaped text reads right
		self.assertEqual(item.description, "Sleeves &amp; Toploader")

	def test_a_description_is_compared_as_the_save_stores_it(self):
		# Markup ERPNext cleans away (when Stock Settings says so), and a script Frappe takes out
		html = "<h2>Mower</h2><p>See https://example.com</p><script>alert(1)</script>"
		item = frappe.new_doc("Item")
		item.update({"item_name": "Mower", "description": html})
		# What a save keeps of it, by ERPNext's and Frappe's own steps
		item.validate_description()
		item._sanitize_content()
		rows = [_dict(erpnext_field_name="description | Description", woocommerce_field_name="$.description")]
		meta = frappe.get_meta("Item")

		unchanged = get_item_field_changes(
			_dict(item_name="Mower", description=item.description), make_product(description=html), rows, meta
		)
		changed = get_item_field_changes(
			_dict(item_name="Mower", description=item.description),
			make_product(description=f"{html}<p>New</p>"),
			rows,
			meta,
		)

		self.assertNotEqual(item.description, html)
		self.assertEqual(unchanged, {})
		# The new value as the save would store it
		self.assertNotIn("<script>", changed["description"])
		self.assertIn("New", changed["description"])

	def test_values_the_field_can_not_take_are_left_out_and_logged_once(self):
		product = make_product(categories='[{"name": "Gone"}]', tags='[{"name": "Garden"}]', weight="12,5")
		rows = (
			("item_group | Item Group", "$.categories[0].name"),
			("item_name | Item Name", "$.tags"),
			("weight_per_unit | Weight", "$.weight"),
		)
		item = frappe.new_doc("Item")
		item.update({"item_group": "Products", "item_name": "Mug", "weight_per_unit": 1.5})

		# Two products with the same problems in one job, as an import has them
		modified, item, log_error = self.map_fields(item, product, *rows, runs=2)

		self.assertFalse(modified)
		self.assertEqual((item.item_group, item.item_name, item.weight_per_unit), ("Products", "Mug", 1.5))
		self.assertEqual(log_error.call_count, 3)


class TestItemAttributes(IntegrationTestCase):
	def test_values_are_added_and_existing_ones_kept(self):
		attribute = frappe.new_doc("Item Attribute")
		attribute.append("item_attribute_values", {"attribute_value": "Red", "abbr": "Red"})
		attribute.append("item_attribute_values", {"attribute_value": "Dark Blue", "abbr": "DarkBlue"})

		added = make_sync()._add_missing_attribute_values(attribute, ["Red", "Green", "DarkBlue"])

		self.assertTrue(added)
		self.assertEqual(
			[(val.attribute_value, val.abbr) for val in attribute.item_attribute_values],
			[("Red", "Red"), ("Dark Blue", "DarkBlue"), ("Green", "Green"), ("DarkBlue", "DarkBlue2")],
		)

	def test_nothing_is_added_when_every_value_exists(self):
		attribute = frappe.new_doc("Item Attribute")
		attribute.append("item_attribute_values", {"attribute_value": "Red", "abbr": "Red"})

		self.assertFalse(make_sync()._add_missing_attribute_values(attribute, ["Red"]))

	def sync_variation(self, attribute, option):
		product = make_product(
			type="variation", parent_id=5, attributes=json.dumps([{"name": "Type", "option": option}])
		)
		item = frappe.new_doc("Item")
		with (
			patch.object(SynchroniseItem, "_get_or_create_attribute", return_value=attribute),
			patch.object(type(attribute), "insert"),
			patch.object(type(attribute), "save"),
			patch.object(
				SynchroniseItem, "_get_or_create_parent_item", return_value=_dict(item_code="SLEEVES")
			),
		):
			make_sync(woocommerce_product=product)._handle_product_variants(item)  # type: ignore
		return item

	def test_an_escaped_option_is_the_same_plain_value_in_the_attribute_and_the_variant(self):
		attribute = frappe.new_doc("Item Attribute")

		item = self.sync_variation(attribute, "Sleeves &amp; Toploader")

		self.assertEqual(
			[val.attribute_value for val in attribute.item_attribute_values], ["Sleeves & Toploader"]
		)
		self.assertEqual(item.attributes[0].attribute_value, "Sleeves & Toploader")

	def test_an_option_in_another_case_takes_the_attributes_spelling(self):
		# ERPNext refuses a second value that differs only in case, and a variant value it doesn't spell
		attribute = frappe.new_doc("Item Attribute")
		attribute.append("item_attribute_values", {"attribute_value": "Red", "abbr": "Red"})

		item = self.sync_variation(attribute, "red")

		self.assertEqual([val.attribute_value for val in attribute.item_attribute_values], ["Red"])
		self.assertEqual(item.attributes[0].attribute_value, "Red")


class TestPrimaryConnection(IntegrationTestCase):
	@staticmethod
	def item_with_connections(*primary_flags: int):
		item = frappe.new_doc("Item")
		item.item_name = "Mug"
		for idx, is_primary in enumerate(primary_flags, start=1):
			item.append(
				"woocommerce_servers",
				{
					"woocommerce_server": f"shop{idx}.example.com",
					"woocommerce_id": str(idx),
					"is_primary": is_primary,
					"idx": idx,
				},
			)
		return item

	def test_the_marked_connection_is_primary(self):
		item = self.item_with_connections(0, 1)

		self.assertEqual(get_primary_connection(item).idx, 2)

	def test_without_a_mark_the_first_connection_is_primary(self):
		item = self.item_with_connections(0, 0)

		self.assertEqual(get_primary_connection(item).idx, 1)
		validate_primary_connection(item)
		self.assertEqual([row.is_primary for row in item.woocommerce_servers], [1, 0])

	def test_only_one_connection_can_be_primary(self):
		with self.assertRaises(frappe.ValidationError):
			validate_primary_connection(self.item_with_connections(1, 1))

	def test_a_secondary_shop_does_not_change_the_item(self):
		item = self.item_with_connections(1, 0)
		product = make_product(woocommerce_name="Shop 2 Mug", woocommerce_server="shop2.example.com")
		sync = make_sync(
			item=ERPNextItemToSync(item=item, item_woocommerce_server_idx=2),  # type: ignore
			woocommerce_product=product,
		)

		with patch.object(SynchroniseItem, "set_sync_hash") as set_sync_hash:
			sync.update_item()

		self.assertEqual(item.item_name, "Mug")
		set_sync_hash.assert_called_once()


class TestItemLinks(IntegrationTestCase):
	"""
	Items saved for real, on a site whose Item Variant Settings listed the WooCommerce links for copying to
	variants, as ERPNext's setup did before they were no-copy
	"""

	SERVER = "one.example.com"
	ATTRIBUTE = "_Test WC Mower Size"

	def setUp(self):
		frappe.db.savepoint("test_item_links")
		self.addCleanup(frappe.db.rollback, save_point="test_item_links")
		self.item_group = frappe.db.get_value("Item Group", {"is_group": 0}, "name")
		if not self.item_group:
			self.skipTest("The site has no Item Group")
		if frappe.db.get_single_value("Item Variant Settings", "do_not_update_variants"):
			self.skipTest("The site doesn't update variants")
		if not frappe.db.exists("WooCommerce Server", self.SERVER):
			frappe.get_doc(
				{
					"doctype": "WooCommerce Server",
					"name": self.SERVER,
					"woocommerce_server_url": f"https://{self.SERVER}",
				}
			).db_insert()
		if not frappe.db.exists("Item Attribute", self.ATTRIBUTE):
			frappe.get_doc(
				{
					"doctype": "Item Attribute",
					"attribute_name": self.ATTRIBUTE,
					"item_attribute_values": [
						{"attribute_value": "Small", "abbr": "S"},
						{"attribute_value": "Large", "abbr": "L"},
					],
				}
			).insert()
		listed = frappe.get_all(
			"Variant Field", filters={"parent": "Item Variant Settings"}, pluck="field_name"
		)
		for idx, field in enumerate(ITEM_LINK_FIELDS, start=len(listed) + 1):
			if field not in listed:
				frappe.get_doc(
					{
						"doctype": "Variant Field",
						"parent": "Item Variant Settings",
						"parenttype": "Item Variant Settings",
						"parentfield": "fields",
						"field_name": field,
						"idx": idx,
					}
				).db_insert()

	def make_item(self, item_code, woocommerce_id=None, **values):
		item = frappe.get_doc(
			{
				"doctype": "Item",
				"item_code": item_code,
				"item_group": self.item_group,
				"stock_uom": "Nos",
				"is_stock_item": 0,
				**values,
			}
		)
		if woocommerce_id:
			item.append(
				"woocommerce_servers", {"woocommerce_server": self.SERVER, "woocommerce_id": woocommerce_id}
			)
		return item.insert()

	def make_family(self, template_id=None):
		"""
		A template, linked to `template_id` or to nothing, and its two variants, each linked to its own
		variation
		"""
		template = self.make_item(
			"_Test WC Mower",
			template_id,
			has_variants=1,
			attributes=[{"attribute": self.ATTRIBUTE}],
		)
		for value, woocommerce_id in (("Small", "101"), ("Large", "102")):
			self.make_item(
				f"_Test WC Mower {value}",
				woocommerce_id,
				variant_of=template.name,
				attributes=[{"attribute": self.ATTRIBUTE, "attribute_value": value}],
			)
		return template

	@staticmethod
	def get_links(item_code):
		return [
			(row.woocommerce_server, row.woocommerce_id)
			for row in frappe.get_doc("Item", item_code).woocommerce_servers
		]

	def test_migrate_takes_the_links_out_of_the_fields_copied_to_variants(self):
		remove_item_links_from_variant_fields()

		listed = frappe.get_all(
			"Variant Field", filters={"parent": "Item Variant Settings"}, pluck="field_name"
		)
		self.assertFalse(set(listed) & set(ITEM_LINK_FIELDS))
		# And ERPNext's Set Default Fields doesn't list them again, as they are no-copy
		settings = frappe.get_doc("Item Variant Settings")
		settings.set_default_fields()
		self.assertFalse({row.field_name for row in settings.fields} & set(ITEM_LINK_FIELDS))

	def test_a_template_save_leaves_its_variants_links(self):
		remove_item_links_from_variant_fields()
		# A template linked to its variable product, and one linked to nothing, which some families made in
		# ERPNext are: before, the first gave every variant its link, the second wiped theirs
		for template_id in ("100", None):
			with self.subTest(template_id=template_id):
				frappe.db.savepoint("test_item_links_family")
				template = self.make_family(template_id)

				template.description = "A new description"
				template.save()

				self.assertEqual(self.get_links("_Test WC Mower Small"), [(self.SERVER, "101")])
				self.assertEqual(self.get_links("_Test WC Mower Large"), [(self.SERVER, "102")])
				self.assertEqual(
					self.get_links(template.name), [(self.SERVER, template_id)] if template_id else []
				)
				frappe.db.rollback(save_point="test_item_links_family")

	def test_a_duplicate_of_an_item_has_no_links(self):
		item = self.make_item("_Test WC Mug", "7")

		for field in ITEM_LINK_FIELDS:
			self.assertTrue(frappe.get_meta("Item").get_field(field).no_copy, field)
		# As the desk's Duplicate copies it
		self.assertFalse(frappe.copy_doc(item, ignore_no_copy=False).get("woocommerce_servers"))

	def test_a_product_is_linked_to_one_item(self):
		self.make_item("_Test WC Mug", "7")

		with self.assertRaises(frappe.ValidationError):
			self.make_item("_Test WC Cup", "7")
		# Another shop's product of the same id is another product
		frappe.get_doc(
			{
				"doctype": "WooCommerce Server",
				"name": "two.example.com",
				"woocommerce_server_url": "https://two",
			}
		).db_insert()
		cup = self.make_item("_Test WC Cup", "8")
		cup.append("woocommerce_servers", {"woocommerce_server": "two.example.com", "woocommerce_id": "7"})
		cup.save()
		# A row changed to a product that is linked already
		cup.woocommerce_servers[0].woocommerce_id = "7"
		with self.assertRaises(frappe.ValidationError):
			cup.save()

	def test_an_item_that_shares_a_product_already_can_still_be_saved(self):
		# Linked twice before the check, say by a template's save: a person moves the link
		self.make_item("_Test WC Mug", "7")
		cup = self.make_item("_Test WC Cup", "8")
		frappe.db.set_value("Item WooCommerce Server", cup.woocommerce_servers[0].name, "woocommerce_id", "7")

		cup.reload()
		cup.description = "A cup"
		cup.save()

	def test_the_check_is_an_item_hook(self):
		item = frappe._dict(name="_Test WC Mug", woocommerce_servers=[], get_doc_before_save=lambda: None)
		validate_unique_connections(item)
		self.assertIn(
			"woocommerce_conduit.tasks.sync_items.validate_unique_connections",
			frappe.get_hooks("doc_events")["Item"]["validate"],
		)


class TestItemTaxTemplate(IntegrationTestCase):
	def server(self, **values):
		return frappe.get_doc({"doctype": "WooCommerce Server", **values})

	def net_server(self, **values):
		return self.server(
			**values,
			tax_class_map=[
				{"woocommerce_tax_class": "standard", "item_tax_template": "VAT 23%"},
				{"woocommerce_tax_class": "zerowa-stawka", "item_tax_template": "VAT 0%"},
				{"woocommerce_tax_class": "obnizona-stawka"},
			],
		)

	def set_template(self, server, item=None, **product_values):
		item = item or frappe.new_doc("Item")
		sync = make_sync(woocommerce_product=make_product(type="simple", **product_values))
		changed = sync._set_item_tax_template(item, server)
		return item, changed

	def templates(self, item):
		return [(row.item_tax_template, row.tax_category or None) for row in item.taxes]

	def test_items_get_the_template_of_their_class(self):
		server = self.net_server()
		# WooCommerce leaves the standard class empty
		self.assertEqual(self.templates(self.set_template(server, tax_class="")[0]), [("VAT 23%", None)])
		self.assertEqual(
			self.templates(self.set_template(server, tax_class="zerowa-stawka")[0]), [("VAT 0%", None)]
		)

	def test_a_class_without_a_template_gets_the_default_one(self):
		server = self.net_server(default_item_tax_template="VAT 8%")
		self.assertEqual(
			self.templates(self.set_template(server, tax_class="obnizona-stawka")[0]), [("VAT 8%", None)]
		)
		# A class that isn't in the map at all
		self.assertEqual(self.templates(self.set_template(server, tax_class="nowa")[0]), [("VAT 8%", None)])

	def test_without_any_template_the_item_is_left(self):
		item, changed = self.set_template(self.net_server(), tax_class="obnizona-stawka")
		self.assertFalse(changed)
		self.assertEqual(item.taxes, [])

	def test_only_the_row_without_a_tax_category_is_set(self):
		item = frappe.new_doc("Item")
		item.append("taxes", {"item_tax_template": "VAT 8%", "tax_category": "Export"})
		item.append("taxes", {"item_tax_template": "VAT 8%"})

		item, changed = self.set_template(self.net_server(), item=item, tax_class="")

		self.assertTrue(changed)
		self.assertEqual(self.templates(item), [("VAT 8%", "Export"), ("VAT 23%", None)])
		self.assertFalse(self.set_template(self.net_server(), item=item, tax_class="")[1])

	def test_a_variation_in_its_parents_class_gets_the_parents_template(self):
		item = frappe.new_doc("Item")
		item.variant_of = "MOWER"
		parent = _dict(taxes=[_dict(item_tax_template="VAT 0%", tax_category=None)])

		with patch.object(frappe, "get_cached_doc", return_value=parent):
			item, _changed = self.set_template(self.net_server(), item=item, tax_class="parent")

		self.assertEqual(self.templates(item), [("VAT 0%", None)])


IMPORT_SERVER = "one.example.com"


def record(product_id, product_type="simple"):
	return {"name": f"{IMPORT_SERVER}~{product_id}", "woocommerce_id": product_id, "type": product_type}


def name(product_id):
	return f"{IMPORT_SERVER}~{product_id}"


class TestProductRead(IntegrationTestCase):
	def test_the_sync_reads_only_the_meta_its_item_field_map_reads(self):
		server = _dict(
			item_field_map=[
				_dict(woocommerce_field_name="$.meta_data[?key=='_gtin'].value", transform=None),
				_dict(woocommerce_field_name="$.weight", transform=None),
			]
		)
		with (
			patch.object(frappe, "get_cached_doc", return_value=server) as get_cached_doc,
			patch.object(sync_items, "load_wc_product") as load_wc_product,
		):
			sync_items.load_product_to_sync(f"{IMPORT_SERVER}~12")

		get_cached_doc.assert_called_once_with("WooCommerce Server", IMPORT_SERVER)
		load_wc_product.assert_called_once_with(f"{IMPORT_SERVER}~12", ["_gtin"])

	def test_a_product_is_read_with_only_the_meta_asked_for(self):
		api = MagicMock(woocommerce_server=IMPORT_SERVER, woocommerce_server_url=f"https://{IMPORT_SERVER}")
		api.get.return_value = MagicMock(
			status_code=200,
			json=lambda: {
				"id": 12,
				"date_created": "2026-01-01T10:00:00",
				"date_modified": "2026-01-02T10:00:00",
			},
		)
		with patch.object(WooCommerceProduct, "_init_api", return_value=[api]):
			sync_items.load_wc_product(f"{IMPORT_SERVER}~12", meta_keys=())

		params = api.get.call_args.kwargs["params"]
		self.assertNotIn("meta_data", params["_fields"].split(","))
		self.assertFalse([key for key in params if key.startswith("include_meta")])


class TestProductImport(IntegrationTestCase):
	def products_to_import(self, products, variations, linked):
		def get_list_of_records(list_args):
			return variations.get(list_args["endpoint"], []) if list_args.get("endpoint") else products

		with (
			patch.object(
				WooCommerceProduct, "get_list_of_records", side_effect=get_list_of_records
			) as get_list,
			patch.object(frappe, "get_all", return_value=linked),
		):
			return sync_items.get_products_to_import(IMPORT_SERVER), get_list

	def test_the_products_without_an_item_come_each_before_its_variations(self):
		products, get_list = self.products_to_import(
			[
				record(1),
				record(2, "variable"),
				record(3, "grouped"),
				record(4, "external"),
				record(5, "variable"),
			],
			variations={
				"products/2/variations": [record(21, "variation"), record(22, "variation")],
				"products/5/variations": [record(51, "variation")],
			},
			linked=["5", "22"],
		)

		# Grouped and external products can't be order lines, and a linked variable product can have new
		# variations
		self.assertEqual(
			products, [(name(1), None), (name(2), None), (name(21), name(2)), (name(51), name(5))]
		)
		args = get_list.call_args_list[0].args[0]
		self.assertEqual(args["filters"], [["WooCommerce Product", "status", "=", "publish"]])
		self.assertEqual(
			(args["order_by"], args["servers"], args["strict"]), ("name asc", [IMPORT_SERVER], True)
		)

	def run_import(self, products, errors=None, unlisted=(), readable=True):
		"""
		Run an import of these products, and return what it did. A batch read gives every product asked for
		but the `unlisted` ones, or fails when the shop isn't `readable`.
		"""

		def load_records(server, ids, fields, endpoint=None, meta_keys=None):
			if not readable:
				raise ConnectionError("down")
			return {str(i): _dict(name=name(i)) for i in ids if name(i) not in unlisted}

		def sync(woocommerce_product_name=None, woocommerce_product=None):
			if error := (errors or {}).get(woocommerce_product_name or woocommerce_product.name):
				raise error

		with (
			patch.object(sync_items, "get_products_to_import", return_value=products),
			patch.object(sync_items, "get_product_meta_keys", return_value=["_gtin"]),
			patch.object(WooCommerceProduct, "load_records", side_effect=load_records) as read,
			patch.object(sync_items, "run_item_sync", side_effect=sync) as run_item_sync,
			# A real commit or rollback would end the test case's own transaction
			patch.object(frappe.db, "commit") as commit,
			patch.object(frappe.db, "rollback") as rollback,
			patch.object(frappe, "publish_realtime") as publish_realtime,
			patch.object(frappe, "msgprint") as msgprint,
			patch.object(frappe, "log_error") as log_error,
		):
			sync_items.import_products(IMPORT_SERVER)
		syncs = [call.kwargs for call in run_item_sync.call_args_list]
		return _dict(
			synced=[
				sync.get("woocommerce_product_name") or sync["woocommerce_product"].name for sync in syncs
			],
			read_alone=[
				sync["woocommerce_product_name"] for sync in syncs if "woocommerce_product_name" in sync
			],
			read=read,
			commit=commit,
			rollback=rollback,
			publish_realtime=publish_realtime,
			msgprint=msgprint,
			log_error=log_error,
		)

	def test_products_are_read_a_hundred_a_request_and_variations_on_their_own(self):
		products = [(name(i), None) for i in range(1, 102)]
		products.insert(2, (name(1001), name(2)))

		# The shop no longer lists product 5, deleted since the import listed it
		calls = self.run_import(products, unlisted={name(5)})

		self.assertEqual([len(call.args[1]) for call in calls.read.call_args_list], [100, 1])
		self.assertEqual(calls.read.call_args_list[0].args[1][:3], [1, 2, 3])
		# Every field, as the sync reads a product on its own, and only the meta its Item Field Map reads
		self.assertEqual(calls.read.call_args_list[0].args[2], ["*"])
		self.assertEqual(calls.read.call_args_list[0].kwargs["meta_keys"], ["_gtin"])
		# A variation's record at its parent's endpoint differs from the one the sync reads
		self.assertEqual(calls.read_alone, [name(1001), name(5)])
		self.assertEqual(len(calls.synced), 102)

	def test_a_shop_that_can_not_be_listed_has_its_products_read_one_by_one(self):
		calls = self.run_import([(name(1), None), (name(2), None)], readable=False)

		self.assertEqual(calls.read_alone, [name(1), name(2)])
		# Asked for once: the products it couldn't read aren't asked for with the next ones again
		self.assertEqual(calls.read.call_count, 1)
		calls.log_error.assert_called_once()
		self.assertEqual(calls.commit.call_count, 2)

	def test_each_product_is_imported_and_kept_in_turn(self):
		calls = self.run_import([(name(1), None), (name(2), None)])

		self.assertEqual(calls.synced, [name(1), name(2)])
		self.assertEqual(calls.commit.call_count, 2)
		calls.rollback.assert_not_called()
		final = calls.publish_realtime.call_args_list[-1]
		self.assertEqual(
			final.args[1],
			{
				"woocommerce_server": IMPORT_SERVER,
				"done": 2,
				"total": 2,
				"finished": True,
				"imported": 2,
				"skipped": 0,
				"failed": 0,
			},
		)
		self.assertEqual(final.kwargs, {"doctype": "WooCommerce Server", "docname": IMPORT_SERVER})
		self.assertTrue(calls.msgprint.call_args.kwargs["realtime"])

	def test_a_failed_product_is_rolled_back_and_logged_and_its_variations_skipped(self):
		products = [(name(1), None), (name(2), None), (name(21), name(2)), (name(3), None)]

		calls = self.run_import(
			products, errors={name(2): ValueError("broken"), name(3): frappe.DoesNotExistError("gone")}
		)

		# The variation would fail on its product again, and the deleted product is no failure
		self.assertEqual(calls.synced, [name(1), name(2), name(3)])
		self.assertEqual(calls.rollback.call_count, 2)
		# Only what a product made is committed. The failure is logged where it happened, as the Error Log
		# is kept through a rollback.
		self.assertEqual(calls.commit.call_count, 1)
		calls.log_error.assert_not_called()
		final = calls.publish_realtime.call_args_list[-1].args[1]
		self.assertEqual((final["imported"], final["skipped"], final["failed"]), (1, 2, 1))
		self.assertEqual(calls.msgprint.call_args.kwargs["indicator"], "orange")

	def test_a_shop_that_can_not_be_read_imports_nothing(self):
		with (
			patch.object(sync_items, "get_products_to_import", side_effect=ConnectionError("down")),
			patch.object(sync_items, "run_item_sync") as run_item_sync,
			patch.object(frappe, "publish_realtime") as publish_realtime,
			patch.object(frappe, "msgprint") as msgprint,
			patch.object(frappe, "log_error") as log_error,
		):
			sync_items.import_products(IMPORT_SERVER)

		run_item_sync.assert_not_called()
		log_error.assert_called_once()
		self.assertTrue(publish_realtime.call_args.args[1]["error"])
		self.assertEqual(msgprint.call_args.kwargs["indicator"], "red")

	def start(self, enqueued, enabled=1):
		server = MagicMock(enabled=enabled, price_list="Standard Selling", sales_price_list=None)
		server.name = IMPORT_SERVER
		with (
			patch.object(frappe, "get_doc", return_value=server),
			patch.object(frappe, "has_permission", return_value=True) as has_permission,
			patch.object(frappe, "enqueue", return_value=enqueued) as enqueue,
		):
			started = sync_items.start_product_import(IMPORT_SERVER)
		return started, server, has_permission, enqueue

	def test_an_import_is_started_once_per_shop(self):
		started, server, has_permission, enqueue = self.start(enqueued=MagicMock())

		self.assertTrue(started)
		server.check_permission.assert_called_once_with("write")
		# The job makes Items and, as the server has a price list, their prices
		self.assertEqual(
			[call.args for call in has_permission.call_args_list],
			[("Item", "create"), ("Item Price", "create")],
		)
		self.assertEqual(enqueue.call_args.kwargs["job_id"], f"woocommerce_product_import::{IMPORT_SERVER}")
		self.assertTrue(enqueue.call_args.kwargs["deduplicate"])
		# Frappe doesn't enqueue the job while one with its id is queued or running
		self.assertFalse(self.start(enqueued=None)[0])

	def test_a_disabled_shop_is_not_imported(self):
		with self.assertRaises(frappe.ValidationError):
			self.start(enqueued=MagicMock(), enabled=0)


class TestParentOfAVariation(IntegrationTestCase):
	def parent(self, linked_item_code):
		product = make_product(type="variation", parent_id=5)
		with (
			patch.object(sync_items, "get_linked_item_code", return_value=linked_item_code),
			patch.object(frappe, "get_doc", return_value=_dict(item_code=linked_item_code)),
			patch.object(
				sync_items, "run_item_sync", return_value=(_dict(item_code="NEW"), None)
			) as run_item_sync,
		):
			parent = make_sync(woocommerce_product=product)._get_or_create_parent_item()  # type: ignore
		return parent, run_item_sync

	def test_a_linked_parent_is_not_read_from_the_shop_again(self):
		parent, run_item_sync = self.parent("SLEEVES")

		self.assertEqual(parent.item_code, "SLEEVES")
		run_item_sync.assert_not_called()

	def test_a_parent_without_an_item_is_synced(self):
		parent, run_item_sync = self.parent(None)

		self.assertEqual(parent.item_code, "NEW")
		run_item_sync.assert_called_once_with(woocommerce_product_name="one.example.com~5")
