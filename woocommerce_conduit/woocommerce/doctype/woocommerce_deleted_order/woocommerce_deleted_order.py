# Copyright (c) 2026, Karol Parzonka and contributors
# For license information, please see license.txt

from frappe.model.document import Document

from woocommerce_conduit.woocommerce.woocommerce_api import (
	generate_woocommerce_record_name_from_domain_and_id,
)


class WooCommerceDeletedOrder(Document):
	"""
	A shop order whose Sales Order was deleted in ERPNext, which the sync doesn't make again
	(tasks/deleted_orders.py). Named as the WooCommerce Order is, so there is one per order.
	"""

	# begin: auto-generated types
	# This code is auto-generated. Do not modify anything in this block.

	from typing import TYPE_CHECKING

	if TYPE_CHECKING:
		from frappe.types import DF

		customer: DF.Data | None
		deleted_by: DF.Link | None
		deleted_on: DF.Datetime | None
		order_number: DF.Data | None
		sales_order: DF.Data | None
		woocommerce_id: DF.Data
		woocommerce_server: DF.Link
	# end: auto-generated types

	def autoname(self):
		self.name = generate_woocommerce_record_name_from_domain_and_id(
			self.woocommerce_server, self.woocommerce_id
		)
