from frappe.custom.doctype.custom_field.custom_field import create_custom_fields

from polish_shipping.custom_fields import get_custom_fields


def execute():
	"""The index of Shipment.courier_booking, which a cancel locks the Shipments of a booking by"""
	create_custom_fields(get_custom_fields())
