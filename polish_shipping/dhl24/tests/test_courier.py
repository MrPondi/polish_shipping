from unittest.mock import patch

import frappe
from frappe.utils import add_days, today

from polish_shipping.dhl24 import courier
from polish_shipping.dhl24.client import DHL24Error, DHL24UnreachableError
from polish_shipping.dhl24.courier import book_courier, get_pickup, get_unanswered
from polish_shipping.dhl24.tests.utils import DHL24TestCase, made_at, make_address, make_shipment

# A Tuesday, the day after it, and the Saturday of that week
TUESDAY, WEDNESDAY, SATURDAY = "2026-11-10", "2026-11-11", "2026-11-14"


def make_holiday_list(holidays: list[str]) -> str:
	return (
		frappe.get_doc(
			{
				"doctype": "Holiday List",
				"holiday_list_name": f"_Test DHL24 {frappe.generate_hash(length=8)}",
				"from_date": "2026-11-01",
				"to_date": "2026-11-30",
				"holidays": [{"holiday_date": day, "description": "_Test"} for day in holidays],
			}
		)
		.insert()
		.name
	)


class TestBookCourier(DHL24TestCase):
	def setUp(self):
		super().setUp()
		self.pickup_address = make_address("_Test DHL24 Warehouse")
		self.tomorrow = add_days(today(), 1)

	def make_booked_shipment(self, shipment_id: str, **values):
		return make_shipment(
			service_provider="DHL24",
			shipment_id=shipment_id,
			status="Booked",
			pickup_address_name=self.pickup_address,
			**values,
		)

	def test_one_courier_for_shipments_from_one_address(self):
		shipments = [self.make_booked_shipment("1"), self.make_booked_shipment("2")]

		booking = book_courier(
			[shipment.name for shipment in shipments], self.tomorrow, "10:00:00", "14:00", "Szkło"
		)

		self.assertEqual(booking, "ORDER-1")
		self.client.book_courier.assert_called_once_with(self.tomorrow, "10:00", "14:00", ["1", "2"], "Szkło")
		for shipment in shipments:
			values = frappe.db.get_value(
				"Shipment", shipment.name, ["courier_booking", "pickup_date", "pickup_from", "pickup_to"]
			)
			self.assertEqual(
				(values[0], str(values[1]), str(values[2]), str(values[3])),
				("ORDER-1", self.tomorrow, "10:00:00", "14:00:00"),
			)

	def test_note_is_cut_to_fit(self):
		book_courier([self.make_booked_shipment("1").name], self.tomorrow, "10:00", "14:00", "x" * 60)
		self.assertEqual(self.client.book_courier.call_args.args[4], "x" * 50)

	def test_shipments_a_courier_cant_be_booked_for(self):
		cases = {
			"not booked": make_shipment(pickup_address_name=self.pickup_address),
			"draft": self.make_booked_shipment("1", docstatus=0),
			"booked with another provider": make_shipment(
				service_provider="SendCloud", shipment_id="2", pickup_address_name=self.pickup_address
			),
			"courier booked already": self.make_booked_shipment("3", courier_booking="ORDER-0"),
		}
		for case, shipment in cases.items():
			with self.subTest(case=case):
				self.assertRaises(
					frappe.ValidationError, book_courier, [shipment.name], self.tomorrow, "10:00", "14:00"
				)
		self.client.book_courier.assert_not_called()

	def test_shipments_from_more_than_one_address(self):
		shipments = [self.make_booked_shipment("1"), make_shipment(service_provider="DHL24", shipment_id="2")]
		self.assertRaises(
			frappe.ValidationError,
			book_courier,
			[shipment.name for shipment in shipments],
			self.tomorrow,
			"10:00",
			"14:00",
		)

	def test_times(self):
		name = self.make_booked_shipment("1").name
		self.assertRaises(
			frappe.ValidationError, book_courier, [name], add_days(today(), -1), "10:00", "14:00"
		)
		self.assertRaises(frappe.ValidationError, book_courier, [name], self.tomorrow, "14:00", "10:00")
		self.assertRaises(frappe.ValidationError, book_courier, [name], self.tomorrow, "10:00", None)
		self.assertRaises(frappe.ValidationError, book_courier, [], self.tomorrow, "10:00", "14:00")

	def test_booking_dhl24_refuses_throws(self):
		shipment = self.make_booked_shipment("1")
		self.client.book_courier.side_effect = DHL24Error("Kurier niedostępny w tych godzinach")

		self.assertRaises(
			frappe.ValidationError, book_courier, [shipment.name], self.tomorrow, "10:00", "14:00"
		)
		self.assertIsNone(frappe.db.get_value("Shipment", shipment.name, "courier_booking"))
		# DHL24 answered, so there is nothing to look for
		self.assertEqual(get_unanswered([shipment.name]), [])

	def test_after_a_lost_answer_another_is_booked_only_once_a_person_looked(self):
		shipments = [self.make_booked_shipment("1").name, self.make_booked_shipment("2").name]
		self.client.book_courier.side_effect = DHL24UnreachableError(TimeoutError("timed out"))
		with self.assertRaisesRegex(frappe.ValidationError, "look there before booking another"):
			book_courier(shipments, self.tomorrow, "10:00", "14:00")
		self.assertEqual(get_unanswered(shipments), sorted(shipments))

		self.client.book_courier.reset_mock(side_effect=True)
		with self.assertRaisesRegex(frappe.ValidationError, "never answered"):
			book_courier(shipments[:1], self.tomorrow, "10:00", "14:00")
		self.client.book_courier.assert_not_called()

		book_courier(shipments, self.tomorrow, "10:00", "14:00", checked=1)
		self.client.book_courier.assert_called_once()
		self.assertEqual(get_unanswered(shipments), [])

	def test_the_attempt_is_committed_before_dhl24_is_asked_and_the_courier_after(self):
		shipment = self.make_booked_shipment("1")
		commits = []

		def ask(*args):
			self.assertTrue(frappe.db.get_value("Shipment", shipment.name, courier.COURIER_ATTEMPT_FIELD))
			commits.append(self.commit.call_count)
			return ["ORDER-1"]

		self.client.book_courier.side_effect = ask
		self.commit.reset_mock()
		book_courier([shipment.name], self.tomorrow, "10:00", "14:00")
		self.assertEqual((commits, self.commit.call_count), ([1], 2))

	def test_a_courier_someone_else_booked_meanwhile_is_not_booked_again(self):
		shipment = self.make_booked_shipment("1")
		stale = frappe.get_doc("Shipment", shipment.name)
		# Booked by another user while this booking waited for the Shipment
		shipment.db_set("courier_booking", "ORDER-0")
		with self.assertRaisesRegex(frappe.ValidationError, "ORDER-0"):
			courier.book_courier_for([stale], self.tomorrow, "10:00", "14:00")
		self.client.book_courier.assert_not_called()

	def test_same_day_pickup_only_before_the_cut_off(self):
		with self.change_settings("Shipping Settings", {"same_day_pickup_until": "12:00"}):
			with made_at(f"{TUESDAY} 11:59"):
				book_courier([self.make_booked_shipment("1").name], TUESDAY, "13:00", "16:00")
				self.client.book_courier.assert_called_once()

			with made_at(f"{TUESDAY} 12:00"):
				name = self.make_booked_shipment("2").name
				with self.assertRaisesRegex(frappe.ValidationError, "only before 12:00"):
					book_courier([name], TUESDAY, "13:00", "16:00")
				# A later day can be booked
				book_courier([name], WEDNESDAY, "10:00", "14:00")
			self.assertEqual(self.client.book_courier.call_count, 2)

	def test_no_same_day_pickup_on_a_day_off(self):
		with self.change_settings("Shipping Settings", {"same_day_pickup_until": "12:00"}):
			name = self.make_booked_shipment("1").name
			with made_at(f"{SATURDAY} 09:00"):
				with self.assertRaisesRegex(frappe.ValidationError, "isn't a workday"):
					book_courier([name], SATURDAY, "10:00", "14:00")

			# A holiday of the Company's Holiday List
			holiday_list = make_holiday_list([WEDNESDAY])
			with (
				patch.object(courier, "get_holiday_list", return_value=holiday_list),
				made_at(f"{WEDNESDAY} 09:00"),
			):
				with self.assertRaisesRegex(frappe.ValidationError, "isn't a workday"):
					book_courier([name], WEDNESDAY, "10:00", "14:00")
		self.client.book_courier.assert_not_called()

	def test_no_same_day_pickup_without_a_cut_off(self):
		with self.change_settings("Shipping Settings", {"same_day_pickup_until": None}):
			name = self.make_booked_shipment("1").name
			with made_at(f"{TUESDAY} 08:00"):
				with self.assertRaisesRegex(frappe.ValidationError, "no cut-off"):
					book_courier([name], TUESDAY, "10:00", "14:00")
		self.client.book_courier.assert_not_called()

	def test_dialogs_start_with_the_first_day_parcels_can_be_picked_up(self):
		def pickup_date(now: str, shipment_day: str) -> str:
			with made_at(now):
				return get_pickup(self.make_booked_shipment("1", pickup_date=shipment_day).name)[
					"pickup_date"
				]

		with self.change_settings("Shipping Settings", {"same_day_pickup_until": "12:00"}):
			# A day that passed, or today after the cut-off, gives the first day parcels can be picked up
			self.assertEqual(pickup_date(f"{TUESDAY} 11:00", "2026-11-09"), TUESDAY)
			self.assertEqual(pickup_date(f"{TUESDAY} 13:00", "2026-11-09"), WEDNESDAY)
			self.assertEqual(pickup_date(f"{TUESDAY} 13:00", TUESDAY), WEDNESDAY)
			self.assertEqual(pickup_date(f"{SATURDAY} 09:00", "2026-11-13"), "2026-11-16")
			# A later day stays
			self.assertEqual(pickup_date(f"{TUESDAY} 13:00", "2026-11-20"), "2026-11-20")
			# Parcels taken to DHL wait for no courier: today, whatever the time or day
			for now in (f"{TUESDAY} 13:00", f"{SATURDAY} 09:00"):
				with made_at(now):
					shipment = self.make_booked_shipment(
						"2", pickup_date="2026-11-09", pickup_type="Self delivery"
					)
					self.assertEqual(get_pickup(shipment.name)["pickup_date"], now[:10])

		pickup = get_pickup(self.make_booked_shipment("2").name)
		self.assertEqual(
			(pickup["pickup_from"], pickup["pickup_to"], pickup["pickup_type"]),
			("09:00:00", "17:00:00", "Pickup"),
		)
