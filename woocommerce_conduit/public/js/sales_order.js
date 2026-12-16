// Copyright (c) 2026, Karol Parzonka and contributors
// For license information, please see license.txt

frappe.ui.form.on("Sales Order", {
	refresh(frm) {
		add_sync_issue_checked_button(frm);

		// A button rather than a Link field: Frappe validates a link to a virtual doctype by fetching it,
		// which would call WooCommerce on every save
		if (!frm.doc.woocommerce_server || !frm.doc.woocommerce_id) return;
		if (!frappe.model.can_read("WooCommerce Order")) return;

		frm.add_custom_button(
			__("WooCommerce Order"),
			() =>
				frappe.set_route(
					"Form",
					"WooCommerce Order",
					`${frm.doc.woocommerce_server}~${frm.doc.woocommerce_id}`
				),
			__("View")
		);
	},
});

// A flag a person has dealt with stays to read, and the counts of flagged Sales Orders leave it out until the
// sync flags something new
function add_sync_issue_checked_button(frm) {
	if (!frm.doc.woocommerce_sync_issue || frm.doc.woocommerce_sync_issue_checked_on) return;
	if (frm.is_new() || !frm.perm[0]?.write) return;

	frm.add_custom_button(__("Mark Sync Issue as Dealt With"), () =>
		frappe.confirm(
			__("Mark the WooCommerce sync issue of {0} as dealt with?", [frm.doc.name.bold()]),
			() =>
				frappe
					.xcall("woocommerce_conduit.tasks.order_status.mark_sync_issue_checked", {
						sales_order: frm.doc.name,
						// The flag as shown: one flagged since is refused, for the person to read it first
						sync_issue: frm.doc.woocommerce_sync_issue,
					})
					.then(() => frm.reload_doc())
		)
	);
}
