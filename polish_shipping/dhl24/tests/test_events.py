from types import SimpleNamespace
from unittest.mock import patch

import frappe
from erpnext_shipping.erpnext_shipping.shipping import set_tracking_data
from frappe.utils import today

from polish_shipping.dhl24 import events
from polish_shipping.dhl24.client import DHL24Error
from polish_shipping.dhl24.events import ShipmentCourierLock, delete_cancelled_shipment
from polish_shipping.dhl24.provider import ATTEMPT_FIELD, booking_reference
from polish_shipping.dhl24.tests.utils import (
	DHL24TestCase,
	labels_data,
	leave_attempt,
	listed,
	live_switch,
	make_shipment,
)
from polish_shipping.patches.mark_unfinished_dhl24_bookings import legacy_attempt


def make_booked_shipment(shipment_id: str, **values):
	return make_shipment(service_provider="DHL24", shipment_id=shipment_id, status="Booked", **values)


def cancel(shipment):
	"""Cancel a Shipment as Frappe does before on_cancel: on_cancel finds it cancelled"""
	shipment.db_set({"docstatus": 2, "status": "Cancelled"})
	delete_cancelled_shipment(shipment)


def comments(shipment) -> list[str]:
	return frappe.get_all(
		"Comment",
		filters={"reference_doctype": "Shipment", "reference_name": shipment.name, "comment_type": "Comment"},
		pluck="content",
	)


def refused(*ids, error="Kurier w drodze"):
	return [SimpleNamespace(id=id, result=False, error=error) for id in ids]


class TestDeleteCancelledShipment(DHL24TestCase):
	def setUp(self):
		super().setUp()
		# A real Error Log outlives the test's rollback
		patcher = patch.object(frappe, "log_error", return_value=frappe._dict(name="_Test Log"))
		self.log_error = patcher.start()
		self.addCleanup(patcher.stop)

	def test_registered_for_cancelled_shipments(self):
		self.assertIn(
			"polish_shipping.dhl24.events.delete_cancelled_shipment",
			frappe.get_hooks("doc_events")["Shipment"]["on_cancel"],
		)

	def test_shipment_is_deleted(self):
		shipment = make_booked_shipment("90000000001")
		cancel(shipment)

		self.client.delete_shipments.assert_called_once_with(["90000000001"])
		self.client.cancel_courier_booking.assert_not_called()
		self.log_error.assert_not_called()
		self.assertEqual(comments(shipment), [])

	def test_courier_stays_while_other_shipments_use_it(self):
		cancelled = make_booked_shipment("1", courier_booking="ORDER-1")
		same_courier = make_booked_shipment("2", courier_booking="ORDER-1")
		other_courier = make_booked_shipment("3", courier_booking="ORDER-2")

		cancel(cancelled)

		self.client.cancel_courier_booking.assert_not_called()
		# DHL24 deletes no shipment a courier is booked for
		self.client.delete_shipments.assert_not_called()
		self.assertEqual(frappe.db.get_value("Shipment", same_courier.name, "courier_booking"), "ORDER-1")
		self.assertEqual(frappe.db.get_value("Shipment", other_courier.name, "courier_booking"), "ORDER-2")
		[comment] = comments(cancelled)
		self.assertIn("1", comment)
		self.assertIn(same_courier.name, comment)
		self.assertNotIn(other_courier.name, comment)

	def test_the_last_shipment_cancels_the_courier_and_deletes_the_shipments_left_on_it(self):
		first = make_booked_shipment("1", courier_booking="ORDER-1")
		second = make_booked_shipment("2", courier_booking="ORDER-1")
		unrelated = make_booked_shipment("3", courier_booking="ORDER-2")
		cancel(unrelated)
		self.client.reset_mock()

		cancel(first)
		self.client.cancel_courier_booking.assert_not_called()

		cancel(second)

		self.client.cancel_courier_booking.assert_called_once_with(["ORDER-1"])
		self.client.delete_shipments.assert_called_once_with(["2", "1"])
		# For the record
		for shipment in (first, second):
			self.assertEqual(frappe.db.get_value("Shipment", shipment.name, "courier_booking"), "ORDER-1")
		self.log_error.assert_not_called()

	def test_a_courier_dhl24_keeps_is_logged_and_commented(self):
		self.client.cancel_courier_booking.side_effect = None
		self.client.cancel_courier_booking.return_value = refused("ORDER-1")
		shipment = make_booked_shipment("90000000001", courier_booking="ORDER-1")

		cancel(shipment)

		self.client.delete_shipments.assert_not_called()
		self.log_error.assert_called_once()
		self.assertEqual(self.log_error.call_args.kwargs["reference_name"], shipment.name)
		self.assertIn("Kurier w drodze", self.log_error.call_args.kwargs["message"])
		[comment] = comments(shipment)
		for text in ("ORDER-1", "Kurier w drodze", "90000000001", "_Test Log"):
			self.assertIn(text, comment)

	def test_a_courier_dhl24_keeps_at_the_last_cancel_is_told_to_every_shipment_left_on_it(self):
		first = make_booked_shipment("1", courier_booking="ORDER-1")
		last = make_booked_shipment("2", courier_booking="ORDER-1")
		cancel(first)
		self.client.cancel_courier_booking.side_effect = None
		self.client.cancel_courier_booking.return_value = refused("ORDER-1")

		cancel(last)

		self.client.delete_shipments.assert_not_called()
		self.assertEqual(
			[call.kwargs["reference_name"] for call in self.log_error.call_args_list], [last.name, first.name]
		)
		# The first was told its shipment goes with the last; now it is told that it didn't
		kept, refused_now = comments(first)[::-1]
		self.assertIn("when the last of them is cancelled", kept)
		for text in ("ORDER-1", "Kurier w drodze", last.name, "Waybill: 1"):
			self.assertIn(text, refused_now)
		self.assertTrue(any("Waybill: 2" in comment for comment in comments(last)))

	def test_dhl24_unreachable_at_the_last_cancel_is_told_to_every_shipment_left_on_it(self):
		first = make_booked_shipment("1", courier_booking="ORDER-1")
		last = make_booked_shipment("2", courier_booking="ORDER-1")
		cancel(first)
		self.client.cancel_courier_booking.side_effect = DHL24Error("Serwis niedostępny")

		cancel(last)

		self.assertEqual(self.log_error.call_count, 2)
		self.assertTrue(any("Serwis niedostępny" in comment for comment in comments(first)))
		self.assertTrue(any("Serwis niedostępny" in comment for comment in comments(last)))

	def test_a_shipment_dhl24_keeps_is_logged_and_commented_on_its_shipment(self):
		first = make_booked_shipment("1", courier_booking="ORDER-1")
		second = make_booked_shipment("2", courier_booking="ORDER-1")
		cancel(first)
		self.client.delete_shipments.side_effect = lambda shipment_ids: [
			SimpleNamespace(id="2", result=True, error=None),
			*refused("1", error="Przesyłka w drodze"),
		]

		cancel(second)

		self.log_error.assert_called_once()
		self.assertEqual(self.log_error.call_args.kwargs["reference_name"], first.name)
		self.assertTrue(any("Przesyłka w drodze" in comment for comment in comments(first)))
		self.assertEqual(comments(second), [])

	def test_errors_dont_stop_the_cancel_and_are_logged_and_commented(self):
		for error in (DHL24Error("Przesyłka w drodze"), ConnectionError("DHL24 is down")):
			with self.subTest(error=error):
				self.log_error.reset_mock()
				shipment = make_booked_shipment("90000000001")
				self.client.delete_shipments.side_effect = error

				cancel(shipment)

				self.log_error.assert_called_once()
				[comment] = comments(shipment)
				self.assertIn("90000000001", comment)

	def test_a_site_that_doesnt_call_dhl24_cancels_and_says_what_dhl24_keeps(self):
		shipment = make_booked_shipment("90000000001", courier_booking="ORDER-1")

		with live_switch(False):
			cancel(shipment)

		self.client.cancel_courier_booking.assert_not_called()
		self.client.delete_shipments.assert_not_called()
		[comment] = comments(shipment)
		self.assertIn("90000000001", comment)
		self.assertIn("ORDER-1", comment)

	def test_the_last_cancel_on_a_site_that_doesnt_call_dhl24_tells_every_shipment_left_on_it(self):
		first = make_booked_shipment("1", courier_booking="ORDER-1")
		last = make_booked_shipment("2", courier_booking="ORDER-1")
		cancel(first)

		with live_switch(False):
			cancel(last)

		self.client.cancel_courier_booking.assert_not_called()
		self.assertTrue(
			any(last.name in comment and "integrations_live" in comment for comment in comments(first))
		)
		self.assertTrue(any("integrations_live" in comment for comment in comments(last)))

	def test_shipments_dhl24_didnt_book_are_left_alone(self):
		delete_cancelled_shipment(make_shipment(service_provider="SendCloud", shipment_id="1"))
		delete_cancelled_shipment(make_shipment())

		self.client.delete_shipments.assert_not_called()
		# Nor looked for at DHL24: no booking of it started
		self.client.get_my_shipments.assert_not_called()


def comments_of_type(shipment, comment_type: str) -> list[str]:
	return frappe.get_all(
		"Comment",
		filters={
			"reference_doctype": "Shipment",
			"reference_name": shipment.name,
			"comment_type": comment_type,
		},
		pluck="content",
	)


class TestDeleteEarlierBooking(DHL24TestCase):
	"""The cancel of a Shipment that isn't booked, whose booking stopped before DHL24's answer was saved"""

	def setUp(self):
		super().setUp()
		# A real Error Log outlives the test's rollback
		patcher = patch.object(frappe, "log_error", return_value=frappe._dict(name="_Test Log"))
		self.log_error = patcher.start()
		self.addCleanup(patcher.stop)
		self.day = today()
		self.shipment = make_shipment()
		leave_attempt(self.shipment)

	def at_dhl24(self, *shipments):
		"""DHL24 has these shipments (getLabelsData's items), listed by getMyShipments"""
		self.client.get_my_shipments.return_value = [
			listed(data.shipmentId, data.receiver.postalCode) for data in shipments
		]
		self.client.get_labels_data.return_value = list(shipments)

	def test_the_shipment_an_earlier_booking_left_is_deleted(self):
		self.at_dhl24(labels_data("90000000007", self.shipment.name, self.day))

		cancel(self.shipment)

		self.client.delete_shipments.assert_called_once_with(["90000000007"])
		self.log_error.assert_not_called()
		self.assertEqual(comments(self.shipment), [])
		[info] = comments_of_type(self.shipment, "Info")
		self.assertIn("90000000007", info)

	def test_only_a_shipment_that_is_surely_this_shipments_is_deleted(self):
		other = make_shipment(service_provider="DHL24", shipment_id="90000000005", status="Booked")
		self.at_dhl24(
			# Another Shipment's, though it carries this one's reference
			labels_data("90000000005", self.shipment.name, self.day),
			# Of another site on the DHL24 account, whose Shipment has the same name
			labels_data(
				"90000000006", self.shipment.name, self.day, reference=f"{self.shipment.name}/ffffff"
			),
			# Another Shipment's of this site
			labels_data("90000000008", other.name, self.day),
			# This Shipment's reference, to another postcode, or with other parcels
			labels_data("90000000009", self.shipment.name, self.day, postcode="31-000"),
			labels_data("90000000010", self.shipment.name, self.day, weights=(5.0,)),
			# This Shipment's
			labels_data("90000000007", self.shipment.name, self.day),
		)
		# getMyShipments gave no postcode of the one to another postcode, so getLabelsData is asked of it too
		self.client.get_my_shipments.return_value[3].receiver.postalCode = None

		cancel(self.shipment)

		self.client.delete_shipments.assert_called_once_with(["90000000007"])
		[comment] = comments(self.shipment)
		for shipment_id in ("90000000009", "90000000010"):
			self.assertIn(shipment_id, comment)
		for shipment_id in ("90000000005", "90000000006", "90000000007", "90000000008"):
			self.assertNotIn(shipment_id, comment)

	def test_a_shipment_found_by_the_shipments_name_alone_isnt_deleted(self):
		# A booking from before the reference had the site's mark: another site's Shipment could have the name
		self.shipment.db_set(ATTEMPT_FIELD, legacy_attempt(self.shipment.creation), update_modified=False)
		self.at_dhl24(labels_data("90000000007", self.shipment.name, self.day, reference=self.shipment.name))

		cancel(self.shipment)

		self.client.delete_shipments.assert_not_called()
		[comment] = comments(self.shipment)
		self.assertIn("90000000007", comment)

	def test_nothing_at_dhl24_is_said(self):
		cancel(self.shipment)

		self.client.get_my_shipments.assert_called_once()
		self.client.delete_shipments.assert_not_called()
		self.assertEqual(comments(self.shipment), [])
		[info] = comments_of_type(self.shipment, "Info")
		self.assertIn(booking_reference(self.shipment.name), info)

	def test_the_attempt_is_read_from_the_database(self):
		# A booking saves its attempt without changing the modified time: a document read before has none
		self.shipment.set(ATTEMPT_FIELD, None)
		self.at_dhl24(labels_data("90000000007", self.shipment.name, self.day))

		cancel(self.shipment)

		self.client.delete_shipments.assert_called_once_with(["90000000007"])

	def test_dhl24_that_cant_say_doesnt_stop_the_cancel_and_the_reference_is_commented(self):
		for error in (DHL24Error("Serwis chwilowo niedostępny"), ConnectionError("DHL24 is down")):
			with self.subTest(error=error):
				self.log_error.reset_mock()
				shipment = make_shipment()
				leave_attempt(shipment)
				self.client.get_my_shipments.side_effect = error

				cancel(shipment)

				self.client.delete_shipments.assert_not_called()
				self.log_error.assert_called_once()
				self.assertEqual(self.log_error.call_args.kwargs["reference_name"], shipment.name)
				[comment] = comments(shipment)
				self.assertIn(booking_reference(shipment.name), comment)
				self.assertIn("_Test Log", comment)

	def test_a_shipment_dhl24_keeps_or_cant_delete_is_logged_and_commented(self):
		for side_effect in (refused("90000000007"), DHL24Error("Przesyłka w drodze")):
			with self.subTest(side_effect=side_effect):
				self.log_error.reset_mock()
				shipment = make_shipment()
				leave_attempt(shipment)
				self.at_dhl24(labels_data("90000000007", shipment.name, self.day))
				self.client.delete_shipments.side_effect = (
					side_effect if isinstance(side_effect, Exception) else lambda ids, s=side_effect: s
				)

				cancel(shipment)

				self.log_error.assert_called_once()
				[comment] = comments(shipment)
				self.assertIn("90000000007", comment)
				self.assertEqual(comments_of_type(shipment, "Info"), [])

	def test_a_site_that_doesnt_call_dhl24_comments_the_reference(self):
		with live_switch(False):
			cancel(self.shipment)

		self.client.get_my_shipments.assert_not_called()
		self.client.delete_shipments.assert_not_called()
		[comment] = comments(self.shipment)
		self.assertIn(booking_reference(self.shipment.name), comment)
		self.assertIn("integrations_live", comment)

	def test_a_real_cancel_isnt_stopped_when_dhl24_cant_be_asked(self):
		self.client.get_my_shipments.side_effect = DHL24Error("Serwis chwilowo niedostępny")
		self.shipment.reload()
		self.shipment.flags.ignore_links = True

		self.shipment.cancel()

		self.assertEqual(frappe.db.get_value("Shipment", self.shipment.name, "docstatus"), 2)
		self.client.get_my_shipments.assert_called_once()
		self.assertIn(booking_reference(self.shipment.name), comments(self.shipment)[0])


class TestCourierLock(DHL24TestCase):
	"""Two Shipments of one courier cancelled at once: the last is decided under a lock"""

	def test_shipment_cancels_take_the_lock_before_frappe_locks_the_shipment(self):
		shipment = make_booked_shipment("1", courier_booking="ORDER-1")
		doc = frappe.get_doc("Shipment", shipment.name)
		self.assertIsInstance(doc, ShipmentCourierLock)

		order = []

		def check_if_latest():
			# Where Frappe locks the Shipment's row: the cancel goes no further here
			order.append(("frappe", doc.name))
			raise frappe.ValidationError

		with (
			patch.object(
				events, "lock_courier_shipments", side_effect=lambda name: order.append(("lock", name))
			),
			patch.object(type(doc), "check_if_latest", side_effect=check_if_latest),
		):
			self.assertRaises(frappe.ValidationError, doc.cancel)

		self.assertEqual(order, [("lock", doc.name), ("frappe", doc.name)])

	def test_the_lock_takes_the_shipments_of_the_courier_in_order(self):
		make_booked_shipment("1", courier_booking="ORDER-1")
		second = make_booked_shipment("2", courier_booking="ORDER-1")
		make_booked_shipment("3", courier_booking="ORDER-2")

		with patch.object(frappe.db, "get_values", wraps=frappe.db.get_values) as get_values:
			events.lock_courier_shipments(second.name)
			events.lock_courier_shipments(make_booked_shipment("4").name)

		# frappe.db.get_value reads through get_values too, without a lock
		[call] = [call for call in get_values.call_args_list if call.kwargs.get("for_update")]
		self.assertEqual(call.args[1], {"courier_booking": "ORDER-1"})
		self.assertEqual((call.kwargs["for_update"], call.kwargs["order_by"]), (True, "name asc"))

	def test_the_cancel_reads_the_others_with_a_lock(self):
		cancelled = make_booked_shipment("1", courier_booking="ORDER-1")
		with patch.object(frappe.db, "get_values", wraps=frappe.db.get_values) as get_values:
			self.assertEqual(events.get_courier_shipments(cancelled), [])
		self.assertTrue(get_values.call_args.kwargs["for_update"])


def add_record(doctype: str, name: str):
	"""A Sales Order or Delivery Note that is only there to be commented on, as a Comment's reference must exist"""
	if not frappe.db.exists(doctype, name):
		frappe.get_doc({"doctype": doctype, "name": name}).db_insert()


def add_delivery_note_row(delivery_note: str, sales_order: str | None = None):
	"""A row of a Delivery Note, which is all that is read of it: the Sales Order it delivers"""
	add_record("Delivery Note", delivery_note)
	if sales_order:
		add_record("Sales Order", sales_order)
	row = frappe.get_doc(
		{
			"doctype": "Delivery Note Item",
			"parent": delivery_note,
			"parenttype": "Delivery Note",
			"parentfield": "items",
			"item_code": "_Test DHL24 Item",
			"against_sales_order": sales_order,
		}
	)
	row.name = frappe.generate_hash(length=10)
	row.db_insert()


def comments_on(doctype: str, name: str) -> list[str]:
	return frappe.get_all(
		"Comment",
		filters={"reference_doctype": doctype, "reference_name": name, "comment_type": "Comment"},
		pluck="content",
	)


class TestReportReturnedParcel(DHL24TestCase):
	def setUp(self):
		super().setUp()
		add_delivery_note_row("_Test DHL24 DN 1", "_Test DHL24 SO 1")
		add_delivery_note_row("_Test DHL24 DN 1", "_Test DHL24 SO 1")
		add_delivery_note_row("_Test DHL24 DN 2", "_Test DHL24 SO 1")
		add_delivery_note_row("_Test DHL24 DN 3")
		self.delivery_notes = [
			{"delivery_note": name} for name in ("_Test DHL24 DN 1", "_Test DHL24 DN 2", "_Test DHL24 DN 3")
		]

	def set_status(self, shipment: str, status: str):
		"""Write a tracking status as ERPNext Shipping's tracking update does, leaving the Delivery Notes alone"""
		set_tracking_data(
			shipment,
			{"tracking_status": status, "tracking_status_info": "Odmowa przyjęcia"},
			delivery_notes=[],
		)

	def test_registered_for_shipments(self):
		self.assertIn(
			"polish_shipping.dhl24.events.report_returned_parcel",
			frappe.get_hooks("doc_events")["Shipment"]["on_change"],
		)

	def test_a_returned_parcel_is_said_on_its_sales_orders_once(self):
		shipment = make_booked_shipment(
			"90000000001", awb_number="90000000001", shipment_delivery_note=self.delivery_notes
		).name

		self.set_status(shipment, "In Progress")
		self.assertEqual(comments_on("Sales Order", "_Test DHL24 SO 1"), [])

		self.set_status(shipment, "Returned")

		[comment] = comments_on("Sales Order", "_Test DHL24 SO 1")
		for text in (
			shipment,
			"90000000001",
			"came back",
			"Odmowa przyjęcia",
			"_Test DHL24 DN 1",
			"_Test DHL24 DN 2",
		):
			self.assertIn(text, comment)
		# A Delivery Note without a Sales Order is told itself
		[comment] = comments_on("Delivery Note", "_Test DHL24 DN 3")
		self.assertIn("came back", comment)
		self.assertEqual(comments_on("Delivery Note", "_Test DHL24 DN 1"), [])

		# Tracking it again says nothing more
		self.set_status(shipment, "Returned")
		self.assertEqual(len(comments_on("Sales Order", "_Test DHL24 SO 1")), 1)
		self.assertEqual(len(comments_on("Delivery Note", "_Test DHL24 DN 3")), 1)

	def test_other_shipments_are_left_alone(self):
		delivered = make_booked_shipment("1", shipment_delivery_note=self.delivery_notes).name
		self.set_status(delivered, "Delivered")
		other_provider = make_shipment(
			service_provider="SendCloud",
			shipment_id="2",
			status="Booked",
			shipment_delivery_note=self.delivery_notes,
		).name
		self.set_status(other_provider, "Returned")

		self.assertEqual(comments_on("Sales Order", "_Test DHL24 SO 1"), [])
		self.assertEqual(comments_on("Delivery Note", "_Test DHL24 DN 3"), [])
