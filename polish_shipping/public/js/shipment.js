// Copyright (c) 2026, Karol Parzonka and contributors
// For license information, please see license.txt

frappe.ui.form.on("Shipment", {
	refresh(frm) {
		// Shipments are booked with DHL24 in batches, from the DHL24 Shipment list
		if (frm.doc.docstatus === 1 && !frm.doc.shipment_id) {
			frm.add_custom_button(__("Book with DHL24"), () =>
				frappe.set_route("List", "DHL24 Shipment")
			);
		}
		show_dhl24_receiver(frm);
	},
});

// Who DHL24 will be told the parcel goes to: a gift's recipient, when the delivery Address has one
function show_dhl24_receiver(frm) {
	if (
		frm.is_new() ||
		frm.doc.docstatus === 2 ||
		frm.doc.shipment_id ||
		!frm.doc.delivery_address_name
	) {
		return;
	}
	frappe
		.xcall("polish_shipping.dhl24.receiver.get_receiver_preview", { shipment: frm.doc.name })
		.then((receiver) => {
			if (!receiver) return;
			const who = [receiver.name, receiver.person !== receiver.name ? receiver.person : null]
				.filter(Boolean)
				.map(frappe.utils.escape_html)
				.join(", ");
			const parts = [
				receiver.recipient
					? __("DHL24 label: the parcel recipient, {0}", [who])
					: __("DHL24 label: {0}", [who]),
				__("phone {0}", [frappe.utils.escape_html(receiver.phone || __("none"))]),
				__("emails to {0}", [frappe.utils.escape_html(receiver.email || __("no one"))]),
			];
			frm.dashboard.add_comment(
				parts.join("; "),
				receiver.recipient ? "blue" : "gray",
				true
			);
		});
}
