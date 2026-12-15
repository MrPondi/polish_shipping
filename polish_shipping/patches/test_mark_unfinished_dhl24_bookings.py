from unittest.mock import patch

import frappe
from frappe.utils import add_days, now_datetime

from polish_shipping.dhl24 import client as dhl24_client
from polish_shipping.dhl24.provider import ATTEMPT_FIELD, LEGACY_ATTEMPT
from polish_shipping.dhl24.tests.utils import DHL24TestCase, make_shipment
from polish_shipping.patches import mark_unfinished_dhl24_bookings


class TestMarkUnfinishedDHL24Bookings(DHL24TestCase):
	def test_shipments_to_book_of_the_last_30_days_get_an_attempt(self):
		to_book = make_shipment()
		old = make_shipment()
		old.db_set("creation", add_days(now_datetime(), -31), update_modified=False)
		draft = make_shipment(docstatus=0)
		booked = make_shipment(service_provider="DHL24", shipment_id="90000000001", status="Booked")
		attempted = make_shipment()
		attempted.db_set(ATTEMPT_FIELD, "2026-12-15 09:00:00 _test", update_modified=False)

		with patch.object(dhl24_client, "get_soap_client") as get_soap_client:
			mark_unfinished_dhl24_bookings.execute()
		# Never DHL24, during a migrate
		get_soap_client.assert_not_called()
		self.client.assert_not_called()
		self.assertEqual(self.client.mock_calls, [])

		def attempt(doc):
			return frappe.db.get_value("Shipment", doc.name, ATTEMPT_FIELD)

		creation = frappe.db.get_value("Shipment", to_book.name, "creation")
		self.assertEqual(
			attempt(to_book), f"{creation.replace(microsecond=0).isoformat(sep=' ')} {LEGACY_ATTEMPT}"
		)
		for doc in (old, draft, booked):
			self.assertIsNone(attempt(doc))
		self.assertEqual(attempt(attempted), "2026-12-15 09:00:00 _test")
