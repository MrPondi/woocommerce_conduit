"""
Sets up the live tests' site (live_tests/bench.sh runs it once, when it makes the site): ERPNext's setup
wizard, with a company in Poland like the shop's, so the site has the warehouse, accounts and VAT template a
WooCommerce Server needs.
"""

import frappe
from frappe.desk.page.setup_wizard.setup_wizard import setup_complete
from frappe.utils import getdate

COMPANY = "Conduit Live Test"


def setup_site():
	if frappe.is_setup_complete():
		return
	year = getdate().year
	setup_complete(
		{
			"language": "English",
			"email": "test@erpnext.com",
			"full_name": "Test User",
			"password": "test",
			"country": "Poland",
			"timezone": "Europe/Warsaw",
			"currency": "PLN",
			"company_name": COMPANY,
			"company_abbr": "CLT",
			"chart_of_accounts": "Standard",
			"fy_start_date": f"{year}-01-01",
			"fy_end_date": f"{year}-12-31",
			"enable_telemetry": 0,
		}
	)
	frappe.db.commit()
