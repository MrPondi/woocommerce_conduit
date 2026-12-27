import frappe


def execute():
	"""
	A company has a tax ID (company_customer.py): the Companies without one, which the sync made from a company
	name alone, are Individuals
	"""
	customers = frappe.get_all(
		"Customer", filters={"customer_type": ["!=", "Individual"], "tax_id": ["is", "not set"]}, pluck="name"
	)
	for name in customers:
		frappe.db.set_value("Customer", name, "customer_type", "Individual", update_modified=False)
