from frappe.custom.doctype.custom_field.custom_field import create_custom_fields

from polish_shipping.custom_fields import get_custom_fields


def execute():
	"""The Shipment's DHL24 Tracking Stopped, which sites that had the app before it don't have"""
	create_custom_fields(get_custom_fields())
