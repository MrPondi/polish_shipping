import frappe
from frappe.tests import IntegrationTestCase

from polish_shipping.custom_fields import get_custom_fields


class TestInstall(IntegrationTestCase):
	def test_an_install_adds_the_shipments_fields_and_the_index_of_the_courier_booking(self):
		for field in get_custom_fields()["Shipment"]:
			with self.subTest(field=field["fieldname"]):
				self.assertTrue(frappe.db.has_column("Shipment", field["fieldname"]))
		# Without it, a cancel locks every Shipment, not only those of its courier (dhl24/events.py)
		self.assertTrue(frappe.db.get_column_index("tabShipment", "courier_booking"))
