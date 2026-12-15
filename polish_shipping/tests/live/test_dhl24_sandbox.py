"""
DHL24's sandbox (sandbox.dhl24.com.pl), for real, through the app's own code: DHL24 Settings checking the
account, a price, and Shipments booked with the provider, their label and tracking, a courier booked for one,
a shipment found by its Shipment's reference when the booking didn't save it, and the Shipments cancelled,
which cancels the courier and deletes the DHL24 shipment. It is the sandbox, so nothing is sent; each shipment
also says it is a test, and is deleted at the end, whatever the test did. What the tests make in Frappe, the
settings included, is rolled back: the commit of a booking's attempt is left out.

Secrets: DHL_SANDBOX_USERNAME and DHL_SANDBOX_PASSWORD (the WebAPI username and password of a DHL24 sandbox
account, which DHL gives along with production access) and DHL_SANDBOX_ACCOUNT (its SAP Number).
"""

from contextlib import suppress
from datetime import date, timedelta
from unittest.mock import patch

import frappe
from erpnext_shipping.erpnext_shipping.providers import ShipmentContext
from frappe.utils import getdate, today

from polish_shipping.dhl24 import events
from polish_shipping.dhl24.batch import EarlierBookings, find_earlier_bookings, get_shipment_args
from polish_shipping.dhl24.client import SANDBOX_WSDL, get_wsdl
from polish_shipping.dhl24.courier import book_courier_for
from polish_shipping.dhl24.provider import DHL24_ERRORS, PROVIDER, DHL24Provider, booking_reference
from polish_shipping.dhl24.tests.utils import (
	SETTINGS,
	clear_settings_cache,
	make_address,
	make_contact,
	make_shipment,
)
from polish_shipping.install import make_parcel_service
from polish_shipping.tests.live import LiveTestCase

# What says, on the waybill and in the content, that a shipment is a test
TEST_MARK = "TEST"
COMMENT = "TEST: a live test of polish_shipping, not to be sent"


def next_working_day() -> date:
	"""The first day from tomorrow that isn't a weekend: a day DHL24 sends parcels on"""
	day = getdate(today()) + timedelta(days=1)
	while day.weekday() >= 5:
		day += timedelta(days=1)
	return day


class TestDHL24Sandbox(LiveTestCase):
	secrets = ("DHL_SANDBOX_USERNAME", "DHL_SANDBOX_PASSWORD", "DHL_SANDBOX_ACCOUNT")

	@classmethod
	def setUpClass(cls):
		# Added first, so that it runs last, after the class's rollback: the cached settings are the site's again
		cls.addClassCleanup(clear_settings_cache)
		super().setUpClass()
		make_parcel_service()
		# The sandbox account, in the test's transaction only. Saving checks the username and password with it.
		settings = frappe.get_doc("DHL24 Settings")
		settings.update(
			{
				**SETTINGS,
				"username": cls.secret("DHL_SANDBOX_USERNAME"),
				"password": cls.secret("DHL_SANDBOX_PASSWORD"),
				"account_number": cls.secret("DHL_SANDBOX_ACCOUNT"),
				"comment_template": COMMENT,
			}
		)
		settings.save()
		cls.provider = DHL24Provider()
		cls.pickup_date = next_working_day()

	def setUp(self):
		super().setUp()
		# A booking commits its attempt before asking DHL24, which would keep what the test made in Frappe
		patcher = patch.object(frappe.local.db, "commit")
		patcher.start()
		self.addCleanup(patcher.stop)

	def make_shipment(self):
		"""A submitted Shipment between two real addresses in Warsaw, which DHL24 delivers to"""
		return make_shipment(
			pickup_address_name=make_address("_Test DHL24 Live Pickup", "ul. Prosta 51", pincode="00-838"),
			delivery_address_name=make_address("_Test DHL24 Live Delivery", "Wąwozowa 2", pincode="02-796"),
			pickup_contact_name=make_contact("Jan"),
			delivery_contact_name=make_contact("Anna"),
			description_of_content=f"{TEST_MARK} live test",
			pickup_date=self.pickup_date,
		)

	def make_context(self, shipment) -> ShipmentContext:
		return ShipmentContext(**get_shipment_args(shipment), shipment=shipment.name)

	def book(self, shipment):
		"""Book a Shipment with DHL24, as erpnext_shipping keeps it, and delete it in DHL24 at the end"""
		booked = self.provider.create_shipment(
			self.make_context(shipment), {"service_id": "AH", "total_price": 0}
		)
		self.addCleanup(self.delete_in_dhl24, shipment)
		self.assertTrue(booked["shipment_id"].isdigit(), booked)
		shipment.db_set(
			{
				"service_provider": PROVIDER,
				"shipment_id": booked["shipment_id"],
				"awb_number": booked["awb_number"],
				"carrier": booked["carrier"],
				"carrier_service": booked["carrier_service"],
				"status": "Booked",
			}
		)
		return booked["shipment_id"]

	def delete_in_dhl24(self, shipment):
		"""Leave nothing in the sandbox: the courier and the shipment, if a test didn't delete them already"""
		shipment.reload()
		client = self.provider.get_client()
		with suppress(*DHL24_ERRORS):
			if shipment.courier_booking:
				client.cancel_courier_booking(shipment.courier_booking.split(", "))
			client.delete_shipments([shipment.shipment_id])

	def delete_shipment_in_dhl24(self, shipment_id: str):
		with suppress(*DHL24_ERRORS):
			self.provider.get_client().delete_shipments([shipment_id])

	def cancel(self, shipment):
		"""Cancel the Shipment as its on_cancel does, which mustn't say that DHL24 kept anything"""
		shipment.reload()
		with patch.object(events, "alert") as alert:
			events.delete_cancelled_shipment(shipment)
		alert.assert_not_called()

	def test_the_sandbox_takes_the_account(self):
		# A live test's client is the sandbox's, and the account the one saved above
		self.assertEqual(get_wsdl(), SANDBOX_WSDL)
		count = self.provider.get_client().get_my_shipments_count(today(), today())
		self.assertGreaterEqual(count, 0)

	def test_a_price(self):
		rate = self.provider.get_rate(self.make_context(self.make_shipment()), "AH")
		self.assertGreater(rate["total_price"], 0, rate)
		self.assertEqual(rate["service_id"], "AH")

	def test_a_shipment_is_booked_labelled_tracked_and_deleted(self):
		shipment = self.make_shipment()
		shipment_id = self.book(shipment)

		labels = self.provider.get_label_files([shipment_id])
		self.assertTrue(labels[shipment_id].startswith(b"%PDF"))

		shipment.reload()
		tracking = self.provider.get_tracking_data(shipment)
		self.assertEqual(tracking["awb_number"], shipment_id)

		self.cancel(shipment)

	def test_a_courier_is_booked_and_cancelled_with_the_shipment(self):
		shipment = self.make_shipment()
		self.book(shipment)
		shipment.reload()

		booking = book_courier_for([shipment], self.pickup_date, "10:00", "16:00", COMMENT)
		self.assertTrue(booking)
		self.assertEqual(frappe.db.get_value("Shipment", shipment.name, "courier_booking"), booking)

		self.cancel(shipment)

	def test_a_shipment_a_booking_didnt_save_is_found_by_its_reference(self):
		# DHL24 has the shipment, and the Shipment doesn't know it, as when a booking stops before saving
		shipment = self.make_shipment()
		booked = self.provider.create_shipment(
			self.make_context(shipment), {"service_id": "AH", "total_price": 0}
		)
		self.addCleanup(self.delete_shipment_in_dhl24, booked["shipment_id"])

		# The booking saved its attempt before asking DHL24
		shipment.reload()
		self.assertTrue(shipment.dhl24_booking_attempt)

		earlier = EarlierBookings()
		found, others = find_earlier_bookings(shipment, earlier)

		self.assertEqual(([str(data.shipmentId) for data in found], others), ([booked["shipment_id"]], []))
		[data] = found
		self.assertEqual(data.reference, booking_reference(shipment.name))
		self.assertEqual(data.service.product, "AH")
		self.assertEqual(str(data.shipmentTime.shipmentDate), self.pickup_date.isoformat())

		# Once deleted, it isn't listed, and getLabelsData says DHL24 doesn't have it
		self.provider.get_client().delete_shipments([booked["shipment_id"]])
		self.assertEqual(find_earlier_bookings(shipment, EarlierBookings()), ([], []))
		self.assertEqual(earlier.get_one(booked["shipment_id"]), None)
