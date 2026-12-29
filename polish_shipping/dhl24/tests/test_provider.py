import json
import logging
from types import SimpleNamespace
from unittest.mock import patch

import frappe
from erpnext_shipping.erpnext_shipping.providers import ShipmentContext, get_provider
from erpnext_shipping.erpnext_shipping.shipping import create_shipment, fetch_shipping_rates
from frappe.utils import add_days, today

from polish_shipping.dhl24 import receiver
from polish_shipping.dhl24.batch import get_shipment_args
from polish_shipping.dhl24.client import DHL24Error, DHL24UnreachableError
from polish_shipping.dhl24.provider import (
	ATTEMPT_FIELD,
	TRACKING_STOPPED_FIELD,
	DHL24Provider,
	booking_reference,
	get_dhl24_provider,
	get_site_mark,
	get_tracking_status,
)
from polish_shipping.dhl24.receiver import get_receiver_preview
from polish_shipping.dhl24.tests.utils import (
	DHL24TestCase,
	live_switch,
	make_pdf,
	make_shipment,
	set_settings,
)

PROVIDER_PATH = "polish_shipping.dhl24.provider.DHL24Provider"


def make_context(shipment) -> ShipmentContext:
	"""The shipment as the Shipment form gives it to erpnext_shipping"""
	return ShipmentContext(**get_shipment_args(shipment), shipment=shipment.name)


def event(status: str, timestamp: str, description: str) -> SimpleNamespace:
	return SimpleNamespace(status=status, timestamp=timestamp, description=description, terminal="WA")


class TestRegistry(DHL24TestCase):
	def test_registered_and_enabled_by_its_settings(self):
		provider = get_provider("DHL24")
		self.assertIsInstance(provider, DHL24Provider)
		self.assertTrue(provider.is_enabled(None))

		set_settings(enabled=0)
		self.assertFalse(provider.is_enabled(None))

	def test_provider_of_a_shipment(self):
		self.assertIsInstance(get_dhl24_provider("DHL24"), DHL24Provider)
		self.assertIsNone(get_dhl24_provider("SendCloud"))
		self.assertIsNone(get_dhl24_provider("No such provider"))
		self.assertIsNone(get_dhl24_provider(None))


class TestRates(DHL24TestCase):
	def test_no_rates_on_the_shipment_form(self):
		self.assertEqual(DHL24Provider().get_rates(make_context(make_shipment())), [])
		self.client.get_price.assert_not_called()

	def test_rate_of_a_product(self):
		rate = DHL24Provider().get_rate(make_context(make_shipment()), "AH")

		self.assertEqual(
			rate,
			{
				"carrier": "DHL",
				"service_name": "Domestic",
				"total_price": 22.0,
				"currency": "PLN",
				"service_id": "AH",
			},
		)
		shipment = self.client.get_price.call_args.args[0]
		self.assertEqual(shipment["payment"], {"accountNumber": "1234567", "payerType": "SHIPPER"})
		self.assertEqual(shipment["shipper"]["country"], "PL")
		self.assertEqual(shipment["shipper"]["name"], "_Test DHL24 Pickup")
		self.assertEqual(
			(shipment["shipper"]["street"], shipment["shipper"]["apartmentNumber"]), ("Prosta", "4")
		)
		self.assertEqual(shipment["receiver"]["addressType"], "B")
		self.assertEqual(shipment["service"], {"product": "AH", "insurance": True, "insuranceValue": 1500.0})
		self.assertEqual(shipment["pieceList"]["item"][0]["height"], 11)

	def test_rate_dhl24_refuses_throws(self):
		self.client.get_price.side_effect = DHL24Error("Nieprawidłowy kod pocztowy")
		self.assertRaises(
			frappe.ValidationError, DHL24Provider().get_rate, make_context(make_shipment()), "AH"
		)


class TestBooking(DHL24TestCase):
	def test_shipment_is_booked(self):
		shipment = make_shipment()

		booked = DHL24Provider().create_shipment(
			make_context(shipment), {"service_id": "AH", "total_price": 22}
		)

		self.assertEqual(
			booked,
			{
				"shipment_id": "90000000001",
				"awb_number": "90000000001",
				"carrier": "DHL",
				"carrier_service": "Domestic",
				"shipment_amount": 22.0,
			},
		)
		[sent] = self.client.create_shipments.call_args.args[0]
		self.assertEqual(sent["reference"], f"{shipment.name}/{get_site_mark()}")
		self.assertEqual(sent["content"], "_Test robot")
		self.assertEqual(sent["shipmentDate"], add_days(today(), 1))
		self.assertEqual(sent["service"], {"product": "AH", "insurance": True, "insuranceValue": 1500.0})
		self.assertEqual(sent["shipper"]["contactPerson"], "Jan _Test Kowalska")
		self.assertEqual(sent["receiver"]["contactPhone"], "600100200")
		self.assertNotIn("country", sent["shipper"])

	def test_the_reference_tells_this_site_from_another(self):
		mark = get_site_mark()
		self.assertRegex(mark, r"^[0-9a-f]{6}$")
		self.assertEqual(booking_reference("SHIP-00001"), f"SHIP-00001/{mark}")

		with patch.dict(frappe.conf, {"db_name": "_another_site_s_database"}):
			self.assertNotEqual(get_site_mark(), mark)

	def test_attempt_is_committed_before_dhl24_is_asked(self):
		shipment = make_shipment()
		self.assertIsNone(frappe.db.get_value("Shipment", shipment.name, ATTEMPT_FIELD))

		def create_shipments(shipments):
			# Saved and committed by now
			self.assertTrue(frappe.db.get_value("Shipment", shipment.name, ATTEMPT_FIELD))
			self.commit.assert_called_once()
			return ["90000000001"]

		self.client.create_shipments.side_effect = create_shipments
		DHL24Provider().create_shipment(make_context(shipment), {"service_id": "AH"})

		self.client.create_shipments.assert_called_once()
		# Its caller saves DHL24's number with it
		attempt = frappe.db.get_value("Shipment", shipment.name, ATTEMPT_FIELD)
		self.assertRegex(attempt, rf"^{today()} \d\d:\d\d:\d\d")

	def test_attempt_dhl24_refused_is_cleared_and_one_it_may_have_booked_kept(self):
		cases = {
			"refused": (DHL24Error("Nieprawidłowy kod pocztowy"), False),
			"no answer": (DHL24UnreachableError(TimeoutError("Read timed out")), True),
		}
		for case, (error, kept) in cases.items():
			with self.subTest(case=case):
				shipment = make_shipment()
				self.client.create_shipments.side_effect = error

				with self.assertRaises(frappe.ValidationError) as raised:
					DHL24Provider().create_shipment(make_context(shipment), {"service_id": "AH"})

				attempt = frappe.db.get_value("Shipment", shipment.name, ATTEMPT_FIELD)
				self.assertEqual(bool(attempt), kept)
				if kept:
					self.assertIn("the next Book with DHL24 looks for it", str(raised.exception))

	def test_attempt_an_earlier_booking_left_is_booked_only_once_looked_for(self):
		shipment = make_shipment()
		shipment.db_set(ATTEMPT_FIELD, f"{today()} 09:00:00 _test")

		# Through erpnext_shipping's own create_shipment, which doesn't look for it
		self.assertRaises(
			frappe.ValidationError,
			DHL24Provider().create_shipment,
			make_context(shipment),
			{"service_id": "AH"},
		)
		self.client.create_shipments.assert_not_called()

		# The DHL24 Shipment list looked for it, and found none
		context = make_context(shipment)
		context.checked_attempt = f"{today()} 09:00:00 _test"
		DHL24Provider().create_shipment(context, {"service_id": "AH"})
		self.client.create_shipments.assert_called_once()

	def test_booking_that_started_meanwhile_or_a_cancel_ends_this_one(self):
		cases = {
			"another booking": {ATTEMPT_FIELD: f"{today()} 09:00:00 _another"},
			"cancelled": {"docstatus": 2},
			"booked": {"shipment_id": "90000000009"},
		}
		for case, values in cases.items():
			with self.subTest(case=case):
				shipment = make_shipment()
				# As the attempt is committed, and the Shipment isn't locked, another one gets to it
				self.commit.side_effect = lambda values=values, name=shipment.name: frappe.db.set_value(
					"Shipment", name, values, update_modified=False
				)

				self.assertRaises(
					frappe.ValidationError,
					DHL24Provider().create_shipment,
					make_context(shipment),
					{"service_id": "AH"},
				)
				self.client.create_shipments.assert_not_called()

	def test_booked_shipment_isnt_booked_again(self):
		shipment = make_shipment(service_provider="DHL24", shipment_id="90000000009")
		self.assertRaises(
			frappe.ValidationError,
			DHL24Provider().create_shipment,
			make_context(shipment),
			{"service_id": "AH"},
		)
		self.client.create_shipments.assert_not_called()

	def test_service_dhl24_settings_dont_offer_isnt_booked(self):
		self.assertRaises(
			frappe.ValidationError,
			DHL24Provider().create_shipment,
			make_context(make_shipment()),
			{"service_id": "09"},
		)

	def test_shipment_dhl24_refuses_throws(self):
		self.client.create_shipments.side_effect = DHL24Error("Nieprawidłowy kod pocztowy")
		self.assertRaises(
			frappe.ValidationError,
			DHL24Provider().create_shipment,
			make_context(make_shipment()),
			{"service_id": "AH"},
		)

	def test_comment_from_the_template(self):
		set_settings(comment_template="Zam. {{ doc.name }}")
		shipment = make_shipment()

		DHL24Provider().create_shipment(make_context(shipment), {"service_id": "AH"})

		[sent] = self.client.create_shipments.call_args.args[0]
		self.assertEqual(sent["comment"], f"Zam. {shipment.name}")

	def test_comment_with_the_sales_orders_of_the_delivery_notes(self):
		set_settings(comment_template="Zam. {{ sales_orders|map(attribute='name')|join(', ') }}")
		sales_order = frappe.new_doc("Sales Order")
		sales_order.name = "_Test-DHL24-SO"
		sales_order.db_insert()
		delivery_note = frappe.new_doc("Delivery Note")
		delivery_note.name = "_Test-DHL24-DN"
		delivery_note.db_insert()
		item = frappe.new_doc("Delivery Note Item")
		item.update(
			{
				"name": "_Test-DHL24-DNI",
				"parent": delivery_note.name,
				"parenttype": "Delivery Note",
				"parentfield": "items",
				"against_sales_order": sales_order.name,
			}
		)
		item.db_insert()

		shipment = make_shipment(shipment_delivery_note=[{"delivery_note": delivery_note.name}])

		DHL24Provider().create_shipment(make_context(shipment), {"service_id": "AH"})

		[sent] = self.client.create_shipments.call_args.args[0]
		self.assertEqual(sent["comment"], f"Zam. {sales_order.name}")


class TestLabelsAndTracking(DHL24TestCase):
	def test_labels(self):
		shipment = make_shipment(service_provider="DHL24", shipment_id="90000000001")

		self.assertEqual(DHL24Provider().get_labels(shipment), [make_pdf()])
		self.client.get_labels.assert_called_once_with(["90000000001"], "BLP")

	def test_tracking_from_the_latest_event(self):
		self.client.get_track_and_trace_info.return_value = SimpleNamespace(
			receivedBy=None,
			events=SimpleNamespace(
				item=[
					event("LK", "2026-11-04 08:00:00", "Przesyłka wydana do doręczenia"),
					event("SORT", "2026-11-03 20:00:00", "Przesyłka w sortowni"),
				]
			),
		)
		shipment = make_shipment(service_provider="DHL24", shipment_id="90000000001")

		self.assertEqual(
			DHL24Provider().get_tracking_data(shipment),
			{
				"awb_number": "90000000001",
				"tracking_url": "https://mojdhl.pl/sprawdz?paczki=90000000001",
				"tracking_status": "In Progress",
				"tracking_status_info": "Przesyłka wydana do doręczenia",
			},
		)

	def test_received_shipment_is_delivered(self):
		self.client.get_track_and_trace_info.return_value = SimpleNamespace(
			receivedBy="Anna Kowalska",
			events=[event("DOR", "2026-11-04 12:00:00", "Przesyłka doręczona")],
		)
		shipment = make_shipment(service_provider="DHL24", shipment_id="90000000001")

		tracking = DHL24Provider().get_tracking_data(shipment)

		self.assertEqual(tracking["tracking_status"], "Delivered")
		self.assertEqual(tracking["tracking_status_info"], "Przesyłka doręczona, received by Anna Kowalska")

	def test_tracking_without_events(self):
		shipment = make_shipment(service_provider="DHL24", shipment_id="90000000001")
		self.assertEqual(
			DHL24Provider().get_tracking_data(shipment),
			{"awb_number": "90000000001", "tracking_url": "https://mojdhl.pl/sprawdz?paczki=90000000001"},
		)


class TestThroughERPNextShipping(DHL24TestCase):
	def test_no_rates_and_booking_as_the_dhl24_shipment_list_books(self):
		shipment = make_shipment()
		args = get_shipment_args(shipment)

		with self.patch_hooks({"shipping_providers": {"DHL24": PROVIDER_PATH}}):
			self.assertEqual(fetch_shipping_rates(**args, shipment=shipment.name), [])

			rate = DHL24Provider().get_rate(make_context(shipment), "AH")
			args["shipment_parcel"] = args.pop("parcels")
			create_shipment(
				shipment=shipment.name, service_data=json.dumps({**rate, "service_provider": "DHL24"}), **args
			)

		shipment.reload()
		self.assertEqual(
			(
				shipment.service_provider,
				shipment.shipment_id,
				shipment.awb_number,
				shipment.carrier,
				shipment.carrier_service,
				shipment.shipment_amount,
				shipment.status,
			),
			("DHL24", "90000000001", "90000000001", "DHL", "Domestic", 22.0, "Booked"),
		)


def as_person():
	"""A person's request, such as the Update Tracking button's, rather than a job"""
	request = SimpleNamespace(path="/api/method/erpnext_shipping.erpnext_shipping.shipping.update_tracking")
	return patch.object(frappe.local, "request", request, create=True)


def track(*events, received_by=None) -> SimpleNamespace:
	return SimpleNamespace(receivedBy=received_by, events=list(events))


class TestTrackingStatus(DHL24TestCase):
	def test_codes_of_dhls_list(self):
		cases = {
			"Delivered": [
				"DOR",
				"DOR_LOK",
				"DOR_OTH",
				"DOR_OWL",
				"DOR_POC",
				"DOR_RDZ",
				"DOR_SAS",
				"PPDOR",
				"SP_DOR",
			],
			"Returned": ["ZWN", "ZWR", "ZWR_AN", "ZWR_OP", "ZWR_ZB", "ZWR_ZT"],
			# Not yet: on the way back, or waiting
			"In Progress": ["LP", "SORT", "LK", "AWI", "OWL", "SP_ZWR", "REZ", "OP", "DWP", "", None],
		}
		for status, codes in cases.items():
			for code in codes:
				with self.subTest(code=code):
					self.assertEqual(get_tracking_status(code), status)

	def test_codes_dhl_adds_to_delivered_and_returned(self):
		self.assertEqual(get_tracking_status("DOR_XYZ"), "Delivered")
		self.assertEqual(get_tracking_status("zwr_xyz"), "Returned")

	def test_a_damaged_or_lost_parcel_is_told_not_taken_for_a_status(self):
		# DHL lists no code for it: its words are the tracking info, and the parcel stays In Progress
		self.client.get_track_and_trace_info.return_value = track(
			event("XYZ", "2026-11-04 08:00:00", "Uszkodzone opakowanie, przesyłka w drodze")
		)
		shipment = make_shipment(service_provider="DHL24", shipment_id="90000000001")
		tracking = DHL24Provider().get_tracking_data(shipment)
		self.assertEqual(
			(tracking["tracking_status"], tracking["tracking_status_info"]),
			("In Progress", "Uszkodzone opakowanie, przesyłka w drodze"),
		)

	def test_received_is_delivered_whatever_the_code(self):
		self.assertEqual(get_tracking_status("LK", "Anna Kowalska"), "Delivered")

	def test_tracking_of_a_returned_shipment(self):
		self.client.get_track_and_trace_info.return_value = track(
			event("SORT", "2026-11-03 20:00:00", "Przesyłka w sortowni"),
			event("ZWR_OP", "2026-11-06 10:00:00", "Przesyłka zwrócona do nadawcy"),
		)
		shipment = make_shipment(service_provider="DHL24", shipment_id="90000000001")
		tracking = DHL24Provider().get_tracking_data(shipment)
		self.assertEqual(tracking["tracking_status"], "Returned")


class TestTrackingStops(DHL24TestCase):
	"""The daily update stops asking DHL24 once a Shipment is delivered or returned, or 30 days after its pickup"""

	def booked(self, pickup_date=None, **values):
		return make_shipment(
			service_provider="DHL24",
			shipment_id="90000000001",
			status="Booked",
			pickup_date=pickup_date or today(),
			**values,
		)

	def test_daily_update_asks_dhl24_until_the_shipment_is_done(self):
		for status in ("", "In Progress", "Lost"):
			with self.subTest(status=status):
				self.client.reset_mock()
				self.assertTrue(DHL24Provider().get_tracking_data(self.booked(tracking_status=status)))
				self.client.get_track_and_trace_info.assert_called_once()

		for status in ("Delivered", "Returned"):
			with self.subTest(status=status):
				self.client.reset_mock()
				self.assertIsNone(DHL24Provider().get_tracking_data(self.booked(tracking_status=status)))
				self.client.get_track_and_trace_info.assert_not_called()

	def test_daily_update_stops_30_days_after_the_pickup_and_says_so(self):
		recent = self.booked(add_days(today(), -30))
		old = self.booked(add_days(today(), -31))

		self.assertTrue(DHL24Provider().get_tracking_data(recent))
		self.client.reset_mock()

		self.assertIsNone(DHL24Provider().get_tracking_data(old))
		self.assertIsNone(DHL24Provider().get_tracking_data(old))
		self.client.get_track_and_trace_info.assert_not_called()
		self.assertEqual(str(frappe.db.get_value("Shipment", old.name, TRACKING_STOPPED_FIELD)), today())
		self.assertIsNone(frappe.db.get_value("Shipment", recent.name, TRACKING_STOPPED_FIELD))

	def test_a_persons_update_tracking_still_asks(self):
		old = self.booked(add_days(today(), -60), tracking_status="Returned")
		with as_person():
			self.assertTrue(DHL24Provider().get_tracking_data(old))
		self.client.get_track_and_trace_info.assert_called_once()

	def test_through_erpnext_shippings_daily_update(self):
		from erpnext_shipping.erpnext_shipping.utils import update_tracking_info_daily

		old = self.booked(add_days(today(), -40))
		with self.patch_hooks({"shipping_providers": {"DHL24": PROVIDER_PATH}}):
			update_tracking_info_daily()
		self.client.get_track_and_trace_info.assert_not_called()
		self.assertTrue(frappe.db.get_value("Shipment", old.name, TRACKING_STOPPED_FIELD))


class TestLiveSwitch(DHL24TestCase):
	"""A site whose config doesn't say integrations_live calls DHL24 for nothing"""

	def setUp(self):
		super().setUp()
		patcher = live_switch(False)
		patcher.start()
		self.addCleanup(patcher.stop)

	def test_a_persons_buttons_say_why(self):
		shipment = make_shipment()
		booked = make_shipment(service_provider="DHL24", shipment_id="90000000001")
		calls = {
			"rate": lambda: DHL24Provider().get_rate(make_context(shipment), "AH"),
			"booking": lambda: DHL24Provider().create_shipment(make_context(shipment), {"service_id": "AH"}),
			"labels": lambda: DHL24Provider().get_labels(booked),
		}
		for case, call in calls.items():
			with self.subTest(case=case):
				with self.assertRaisesRegex(frappe.ValidationError, "integrations_live"):
					call()
		with as_person():
			with self.assertRaisesRegex(frappe.ValidationError, "integrations_live"):
				DHL24Provider().get_tracking_data(booked)

		self.assertEqual([call for call in self.client.mock_calls if call[0]], [])
		# No booking started
		self.assertIsNone(frappe.db.get_value("Shipment", shipment.name, ATTEMPT_FIELD))

	def test_the_daily_update_skips_quietly_and_warns_once(self):
		shipments = [make_shipment(service_provider="DHL24", shipment_id=str(n)) for n in (1, 2)]
		frappe.flags.pop("dhl24_offline_skipped", None)
		self.addCleanup(frappe.flags.pop, "dhl24_offline_skipped", None)
		# A logger of a site that logs errors only, as production does
		logger = logging.getLogger("_test_polish_shipping")
		logger.setLevel(logging.ERROR)
		logger.propagate = False
		records = []
		handler = logging.Handler()
		handler.emit = records.append
		logger.addHandler(handler)
		self.addCleanup(logger.removeHandler, handler)

		with patch.object(frappe, "logger", return_value=logger):
			for shipment in shipments:
				self.assertIsNone(DHL24Provider().get_tracking_data(shipment))

		self.client.get_track_and_trace_info.assert_not_called()
		self.assertEqual(
			[(record.levelname, "integrations_live" in record.getMessage()) for record in records],
			[("WARNING", True)],
		)


class TestGiftRecipient(DHL24TestCase):
	"""
	An order shipped to someone else than its buyer goes to them: the Contact woocommerce_conduit links to its
	Delivery Note
	"""

	def setUp(self):
		super().setUp()
		self.field = receiver.RECIPIENT_FIELD
		if not receiver.has_recipient_field():
			# A site without woocommerce_conduit (CI's) has no such column, which a test can't add without a
			# commit: ERPNext's own Link to a Contact stands for it
			self.field = "contact_person"
			patcher = patch.object(receiver, "RECIPIENT_FIELD", self.field)
			patcher.start()
			self.addCleanup(patcher.stop)
		self.count = 0

	def make_recipient(self, phone: str | None = "+48 500 600 700") -> str:
		contact = frappe.get_doc(
			{
				"doctype": "Contact",
				"first_name": "Zofia",
				"last_name": "_Test Obdarowana",
				"phone_nos": [{"phone": phone, "is_primary_phone": 1}] if phone else [],
			}
		)
		return contact.insert().name

	def make_delivery_note(self, recipient: str | None = None, order_recipient: str | None = None) -> str:
		"""A Delivery Note naming `recipient`, of a Sales Order naming `order_recipient`"""
		self.count += 1
		sales_order = frappe.new_doc("Sales Order")
		sales_order.name = f"_Test-DHL24-SO-{self.count}"
		sales_order.set(self.field, order_recipient)
		sales_order.db_insert()
		delivery_note = frappe.new_doc("Delivery Note")
		delivery_note.name = f"_Test-DHL24-DN-{self.count}"
		delivery_note.set(self.field, recipient)
		delivery_note.db_insert()
		item = frappe.new_doc("Delivery Note Item")
		item.update(
			{
				"name": f"_Test-DHL24-DNI-{self.count}",
				"parent": delivery_note.name,
				"parenttype": "Delivery Note",
				"parentfield": "items",
				"against_sales_order": sales_order.name,
			}
		)
		item.db_insert()
		return delivery_note.name

	def make_shipment(self, *delivery_notes):
		return make_shipment(shipment_delivery_note=[{"delivery_note": name} for name in delivery_notes])

	def book(self, shipment) -> dict:
		DHL24Provider().create_shipment(make_context(shipment), {"service_id": "AH"})
		[sent] = self.client.create_shipments.call_args.args[0]
		return sent["receiver"]

	def test_the_label_names_the_recipient_with_their_phone_and_the_buyers_email(self):
		shipment = self.make_shipment(self.make_delivery_note(self.make_recipient()))

		sent = self.book(shipment)

		self.assertEqual(sent["name"], "Zofia _Test Obdarowana")
		self.assertEqual(sent["contactPerson"], "Zofia _Test Obdarowana")
		self.assertEqual(sent["contactPhone"], "500600700")
		# The buyer's, the Shipment's delivery Contact
		self.assertEqual(sent["contactEmail"], "anna@example.com")

	def test_the_buyers_phone_for_a_recipient_without_one_dhl24_takes(self):
		for phone in (None, "+49 30 1234567", "12345"):
			with self.subTest(phone=phone):
				self.client.reset_mock()
				shipment = self.make_shipment(self.make_delivery_note(self.make_recipient(phone)))

				sent = self.book(shipment)

				self.assertEqual(sent["contactPerson"], "Zofia _Test Obdarowana")
				self.assertEqual(sent["contactPhone"], "600100200")

	def test_orders_that_name_no_recipient_go_to_the_buyer(self):
		cases = {
			"no recipient": self.make_shipment(self.make_delivery_note()),
			"emptied on the Delivery Note": self.make_shipment(
				self.make_delivery_note(order_recipient=self.make_recipient())
			),
			"no Delivery Note": make_shipment(),
		}
		for case, shipment in cases.items():
			with self.subTest(case=case):
				sent = self.book(shipment)
				self.assertEqual(sent["name"], "_Test DHL24 Delivery")
				self.assertEqual(sent["contactPerson"], "Anna _Test Kowalska")

	def test_delivery_notes_for_different_people_arent_booked(self):
		recipient = self.make_recipient()
		cases = {
			"two recipients": (
				self.make_delivery_note(recipient),
				self.make_delivery_note(self.make_recipient()),
			),
			"a recipient and the buyer": (self.make_delivery_note(recipient), self.make_delivery_note()),
		}
		for case, delivery_notes in cases.items():
			with self.subTest(case=case):
				shipment = self.make_shipment(*delivery_notes)
				self.assertRaises(receiver.RecipientConflictError, self.book, shipment)
				self.assertIn("different people", get_receiver_preview(shipment.name)["error"])
		# The same recipient on two is one
		shipment = self.make_shipment(self.make_delivery_note(recipient), self.make_delivery_note(recipient))
		self.assertEqual(self.book(shipment)["contactPerson"], "Zofia _Test Obdarowana")

	def test_the_shipment_form_shows_what_is_sent(self):
		shipment = make_shipment()
		self.assertEqual(
			get_receiver_preview(shipment.name),
			{
				"name": "_Test DHL24 Delivery",
				"person": "Anna _Test Kowalska",
				"phone": "+48 600 100 200",
				"phone_from": None,
				"recipient_phone": None,
				"email": "anna@example.com",
				"recipient": None,
			},
		)

		recipient = self.make_recipient("+49 30 1234567")
		shipment = self.make_shipment(self.make_delivery_note(recipient))
		self.assertEqual(
			get_receiver_preview(shipment.name),
			{
				"name": "Zofia _Test Obdarowana",
				"person": "Zofia _Test Obdarowana",
				"phone": "+48 600 100 200",
				"phone_from": "buyer",
				"recipient_phone": "+49 30 1234567",
				"email": "anna@example.com",
				"recipient": recipient,
			},
		)

		shipment.db_set("shipment_id", "90000000001")
		self.assertIsNone(get_receiver_preview(shipment.name))
