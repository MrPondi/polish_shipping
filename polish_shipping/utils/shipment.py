"""What a Shipment delivers"""

import frappe


def get_delivery_notes(shipment) -> list[str]:
	"""The names of a Shipment's Delivery Notes, once each"""
	return sorted({row.delivery_note for row in shipment.shipment_delivery_note if row.delivery_note})


def get_sales_orders(delivery_notes: list[str]) -> dict[str, set[str]]:
	"""The Sales Orders the Delivery Notes deliver, each with the ones of them that deliver it"""
	if not delivery_notes:
		return {}
	rows = frappe.get_all(
		"Delivery Note Item",
		filters={
			"parenttype": "Delivery Note",
			"parent": ["in", delivery_notes],
			"against_sales_order": ["is", "set"],
		},
		fields=["parent", "against_sales_order"],
		distinct=True,
	)
	sales_orders = {}
	for row in rows:
		sales_orders.setdefault(row.against_sales_order, set()).add(row.parent)
	return sales_orders
