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

// Who DHL24 will be told the parcel goes to: a gift's recipient, when its orders name one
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
		.xcall(
			"polish_shipping.dhl24.receiver.get_receiver_preview",
			{ shipment: frm.doc.name },
			"GET"
		)
		.then((receiver) => {
			if (!receiver) return;
			if (receiver.error) {
				frm.dashboard.add_comment(frappe.utils.escape_html(receiver.error), "red", true);
				return;
			}
			const escape = frappe.utils.escape_html;
			const who = [receiver.name, receiver.person !== receiver.name ? receiver.person : null]
				.filter(Boolean)
				.map((name) => escape(name))
				.join(", ");
			let phone = escape(receiver.phone || __("none"));
			if (receiver.recipient && receiver.phone_from === "buyer") {
				phone = receiver.recipient_phone
					? __("{0}, the buyer's, as DHL24 doesn't take the recipient's {1}", [
							phone,
							escape(receiver.recipient_phone),
					  ])
					: __("{0}, the buyer's, as the recipient has none", [phone]);
			}
			const parts = [
				receiver.recipient
					? __("DHL24 label: the parcel recipient, {0}", [who])
					: __("DHL24 label: {0}", [who]),
				__("phone {0}", [phone]),
				__("emails to {0}", [escape(receiver.email || __("no one"))]),
			];
			frm.dashboard.add_comment(
				parts.join("; "),
				receiver.recipient ? "blue" : "gray",
				true
			);
		});
}
