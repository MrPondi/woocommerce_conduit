// Copyright (c) 2026, Karol Parzonka and contributors
// For license information, please see license.txt

frappe.ui.form.on("WooCommerce Deleted Order", {
	refresh(frm) {
		if (frm.is_new() || !frm.perm[0]?.delete) {
			return;
		}
		frm.add_custom_button(__("Make Sales Order Again"), () => {
			frappe.confirm(
				__(
					"The sync will make the Sales Order of order {0} again, as it would for a new order, if its status makes one.",
					[frm.doc.order_number || frm.doc.woocommerce_id]
				),
				() =>
					frappe
						.xcall("woocommerce_conduit.tasks.deleted_orders.make_sales_order_again", {
							name: frm.doc.name,
						})
						.then(() => {
							frappe.show_alert({
								message: __("The order is being synced again"),
								indicator: "green",
							});
							frappe.set_route("List", "WooCommerce Deleted Order");
						})
			);
		});
	},
});
