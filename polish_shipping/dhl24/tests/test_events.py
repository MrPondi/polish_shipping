from types import SimpleNamespace
from unittest.mock import patch

import frappe

from polish_shipping.dhl24.client import DHL24Error
from polish_shipping.dhl24.events import delete_cancelled_shipment
from polish_shipping.dhl24.tests.utils import DHL24TestCase, live_switch, make_shipment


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

	def test_shipments_dhl24_didnt_book_are_left_alone(self):
		delete_cancelled_shipment(make_shipment(service_provider="SendCloud", shipment_id="1"))
		delete_cancelled_shipment(make_shipment())

		self.client.delete_shipments.assert_not_called()
