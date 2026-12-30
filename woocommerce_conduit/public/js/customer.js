// Copyright (c) 2026, Karol Parzonka and contributors
// For license information, please see license.txt

// The Customers that may be the same buyer as this one, which a person merges into one or tells apart. The
// server finds them and keeps what was decided (tasks/customer_duplicates.py).
const DUPLICATES_API = "woocommerce_conduit.tasks.customer_duplicates";

const COMPANY_API = "woocommerce_conduit.tasks.company_customer";

// A company has a tax ID (the field is mandatory for one). Making a Customer one moves its orders
// (tasks/company_customer.py), after the person confirms what that would do.
function is_company(type) {
	return type === "Company" || type === "Partnership";
}

function becomes_company(frm) {
	const saved = frm.doc.__onload?.woocommerce_saved || {};
	if (!is_company(frm.doc.customer_type)) return false;
	return frm.is_new() || !is_company(saved.customer_type) || (!saved.tax_id && !!frm.doc.tax_id);
}

function confirm_conversion(frm, plan) {
	const escape = (value) => frappe.utils.escape_html(cstr(value));
	const company = plan.company;
	const found = company?.status === "found";
	let checked = __("No registry checks this tax ID.");
	if (found) {
		const address = [company.address_line1, company.pincode, company.city].filter(Boolean);
		checked = `${__("Found by {0}", [escape(company.source)])}: ${escape(address.join(", "))}`;
		if (company.ended) {
			checked += `<div class="form-message red">${__("It closed on {0}.", [
				escape(frappe.datetime.str_to_user(company.ended)),
			])}</div>`;
		}
	} else if (company) {
		checked = `<div class="form-message red">${
			company.status === "not_found"
				? __("{0} has no company with this tax ID.", [escape(company.source)])
				: __("{0} couldn't be asked.", [escape(company.source)])
		}</div>`;
	}
	const list = (label, names) =>
		names.length
			? `<p><strong>${label}</strong><br>${names.map(escape).join("<br>")}</p>`
			: "";
	const effect = plan.split
		? __(
				"This Customer has orders in progress, so it stays as it is, and a new company Customer is made."
		  )
		: frm.is_new()
		? ""
		: __("This Customer becomes the company.");

	const dialog = new frappe.ui.Dialog({
		title: __("Save as a company?"),
		fields: [
			{ fieldtype: "Data", fieldname: "company_name", label: __("Company Name"), reqd: 1 },
			{ fieldtype: "HTML", fieldname: "details" },
		],
		primary_action_label: __("Confirm"),
		primary_action: ({ company_name }) => {
			dialog.hide();
			frappe.call({
				method: `${COMPANY_API}.convert_to_company`,
				args: { doc: frm.doc, company_name, orders: plan.move },
				freeze: true,
				callback: (r) => {
					if (!r.message) return;
					if (r.message === frm.doc.name) {
						frm.reload_doc();
						return;
					}
					// The new or company Customer: what the form held of the other one isn't saved
					frappe.model.remove_from_locals("Customer", frm.doc.name);
					frappe.set_route("Form", "Customer", r.message);
				},
			});
		},
	});
	dialog.set_value("company_name", plan.company_name);
	dialog.fields_dict.details.$wrapper.html(`
		<p>${checked}</p>
		<p>${__("Territory")}: ${escape(plan.territory)}</p>
		<p>${effect}</p>
		${list(plan.split ? __("Orders moved to the company") : __("Orders updated"), plan.move)}
		${plan.split ? list(__("Orders staying here"), plan.stay) : ""}`);
	dialog.show();
}

frappe.ui.form.on("Customer", {
	before_save(frm) {
		if (!becomes_company(frm) || !frm.doc.tax_id) return;
		// The dialog saves it instead
		return frappe
			.call({ method: `${COMPANY_API}.get_company_conversion`, args: { doc: frm.doc } })
			.then((r) => {
				if (!r.message) return;
				frappe.validated = false;
				confirm_conversion(frm, r.message);
			});
	},

	refresh(frm) {
		const field = frm.get_field("woocommerce_duplicates");
		if (!field) return;
		// The field shows only when there are some (its depends_on)
		const duplicates = frm.doc.__onload?.woocommerce_duplicates || [];
		if (!duplicates.length) {
			field.$wrapper.empty();
			return;
		}

		field.$wrapper.html(render_duplicates(duplicates));
		field.$wrapper
			.find("button[data-customer]")
			.on("click", (event) =>
				review_duplicate(frm, $(event.currentTarget).attr("data-customer"))
			);
	},
});

function describe_reasons(reasons) {
	const labels = {
		email: __("same email"),
		phone: __("same phone"),
		tax_id: __("same tax ID"),
	};
	return reasons.map((reason) => labels[reason] || reason).join(", ");
}

function render_duplicates(duplicates) {
	const rows = duplicates
		.map(
			(row) => `
				<div class="flex justify-between align-center" style="gap: var(--margin-md)">
					<div>
						${frappe.utils.get_form_link(
							"Customer",
							row.customer,
							true,
							frappe.utils.escape_html(row.customer_name)
						)}
						<span class="text-muted">· ${frappe.utils.escape_html(describe_reasons(row.reasons))}</span>
					</div>
					<button class="btn btn-xs btn-default" data-customer="${frappe.utils.escape_html(
						row.customer
					)}">${__("Review")}</button>
				</div>`
		)
		.join("");
	return `
		<div class="form-message yellow">
			<div><strong>${__("This Customer may be the same buyer as:")}</strong></div>
			${rows}
		</div>`;
}

function review_duplicate(frm, other_customer) {
	frappe.call({
		method: `${DUPLICATES_API}.get_duplicate_review`,
		args: { customer: frm.doc.name, other_customer: other_customer },
		callback: (r) => show_review(frm, r.message),
	});
}

function show_review(frm, review) {
	const [first, second] = review.customers;
	const dialog = new frappe.ui.Dialog({
		title: __("Is this the same buyer?"),
		size: "large",
		fields: [
			{ fieldtype: "HTML", fieldname: "comparison" },
			{
				fieldtype: "Select",
				fieldname: "keep",
				label: __("Customer to Keep"),
				options: review.customers.map((customer) => ({
					value: customer.name,
					label: `${customer.customer_name} (${customer.name})`,
				})),
				default: review.keep,
				description: __(
					"A merge moves the other Customer's documents, Addresses and Contacts to this one, and removes the other one."
				),
			},
		],
		primary_action_label: __("Merge"),
		primary_action: ({ keep }) => {
			const removed = keep === first.name ? second.name : first.name;
			frappe.confirm(
				__("Merge {0} into {1}? This cannot be undone.", [
					frappe.utils.bold(removed),
					frappe.utils.bold(keep),
				]),
				() => {
					dialog.hide();
					merge_customers(frm, removed, keep);
				}
			);
		},
		secondary_action_label: __("Not the Same"),
		secondary_action: () =>
			frappe.call({
				method: `${DUPLICATES_API}.mark_customers_different`,
				args: { customer: first.name, other_customer: second.name },
				callback: () => {
					dialog.hide();
					frm.reload_doc();
				},
			}),
	});
	dialog.fields_dict.comparison.$wrapper.html(render_comparison(review));
	dialog.show();
}

function merge_customers(frm, customer, into) {
	frappe.call({
		method: `${DUPLICATES_API}.merge_customers`,
		args: { customer: customer, into: into },
		freeze: true,
		freeze_message: __("Merging Customers..."),
		callback: (r) => {
			if (r.message === frm.doc.name) {
				frm.reload_doc();
				return;
			}
			// This Customer is gone, its documents are the other one's now
			frappe.model.remove_from_locals("Customer", frm.doc.name);
			frappe.set_route("Form", "Customer", r.message);
		},
	});
}

function render_comparison(review) {
	const escape = (value) => frappe.utils.escape_html(cstr(value));
	const list = (values) => (values || []).map(escape).join("<br>");
	const rows = [
		[
			__("Customer"),
			(customer) => frappe.utils.get_form_link("Customer", customer.name, true),
		],
		[__("Customer Name"), (customer) => escape(customer.customer_name)],
		[__("Customer Type"), (customer) => escape(__(customer.customer_type))],
		[__("Tax ID"), (customer) => escape(customer.tax_id)],
		// The shops each buys in, and how each knows it
		[__("WooCommerce"), (customer) => list(customer.shops)],
		[__("Emails"), (customer) => list(customer.emails)],
		[__("Phones"), (customer) => list(customer.phones)],
		[__("Addresses"), (customer) => list(customer.addresses)],
		[
			__("Sales Orders"),
			(customer) => `${cint(customer.orders)} · ${format_currency(customer.ordered)}`,
		],
		[__("Created"), (customer) => escape(frappe.datetime.str_to_user(customer.creation))],
	];
	let warning = "";
	if (review.tax_ids_differ) {
		warning = `<div class="form-message red">${__(
			"Their tax IDs differ, so they are most likely two companies."
		)}</div>`;
	} else if (review.one_tax_id) {
		warning = `<div class="form-message red">${__(
			"Only one has a tax ID, so they are most likely a company and a person who orders for it. The order sync keeps them apart: an order without a tax ID never goes to a Customer with one. Merged, the Customer kept has the tax ID, and the person's orders would be invoiced to the company."
		)}</div>`;
	}
	return `
		<p>${__("Matched by: {0}", [escape(describe_reasons(review.reasons))])}</p>
		${warning}
		<table class="table table-bordered">
			<tbody>
				${rows
					.map(
						([label, value]) =>
							`<tr><th>${label}</th>${review.customers
								.map((customer) => `<td>${value(customer)}</td>`)
								.join("")}</tr>`
					)
					.join("")}
			</tbody>
		</table>`;
}
