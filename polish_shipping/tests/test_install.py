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

	def test_a_migrate_adds_a_field_the_site_lacks(self):
		field = {"dt": "Shipment", "fieldname": "dhl24_courier_attempt"}
		frappe.delete_doc("Custom Field", frappe.db.get_value("Custom Field", field))
		self.assertFalse(frappe.db.exists("Custom Field", field))

		for method in frappe.get_hooks("after_migrate", app_name="polish_shipping"):
			frappe.get_attr(method)()

		self.assertTrue(frappe.db.exists("Custom Field", field))
