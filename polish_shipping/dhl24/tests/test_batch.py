import json
from io import BytesIO
from types import SimpleNamespace
from unittest.mock import patch

import frappe
from frappe.utils import add_days, today
from pypdf import PdfReader

from polish_shipping.dhl24.batch import (
	book,
	book_shipments,
	download_labels,
	download_pnp,
	get_booking_options,
)
from polish_shipping.dhl24.client import DHL24Error
from polish_shipping.dhl24.tests.utils import DHL24TestCase, make_address, make_shipment, set_settings

COURIER = {"from": "10:00", "to": "14:00", "note": "Szkło"}

# What the job's commits are in a test that emulates its transactions
SAVEPOINT = "dhl24_job"


def listed(shipment_id: str, postcode: str | None) -> SimpleNamespace:
	"""A shipment of getMyShipments (ShipmentBasicData)"""
	return SimpleNamespace(
		shipmentId=shipment_id,
		created=today(),
		receiver=SimpleNamespace(postalCode=postcode),
		orderStatus="Nowa",
	)


def labels_data(shipment_id: str, reference: str, shipment_date: str, product: str = "AH") -> SimpleNamespace:
	"""A shipment of getLabelsData (ItemToLabelDataResponse)"""
	return SimpleNamespace(
		shipmentId=shipment_id,
		reference=reference,
		shipmentTime=SimpleNamespace(shipmentDate=shipment_date),
		service=SimpleNamespace(product=product),
	)


class TestBookShipments(DHL24TestCase):
	def setUp(self):
		super().setUp()
		# The job commits after each booking and rolls back after each failure, which would end the test's
		# transaction
		for method in ("commit", "rollback"):
			patcher = patch.object(frappe.local.db, method)
			patcher.start()
			self.addCleanup(patcher.stop)

		self.publish_realtime = self.patch("frappe.publish_realtime")
		self.patch("frappe.publish_progress")
		self.day = add_days(today(), 2)
		self.warehouse = make_address("_Test DHL24 Warehouse")

	def patch(self, target: str):
		patcher = patch(target)
		self.addCleanup(patcher.stop)
		return patcher.start()

	def emulate_transactions(self):
		"""
		Make the job's commits savepoints of the test's transaction, and its rollbacks go back to the last one: a
		rollback undoes what the job wrote since it last committed, as it would outside a test
		"""
		frappe.db.savepoint(SAVEPOINT)

		def rollback(*args, **kwargs):
			frappe.db.sql(f"rollback to savepoint {SAVEPOINT}")
			frappe.db.value_cache.clear()

		frappe.local.db.commit.side_effect = lambda *args, **kwargs: frappe.db.savepoint(SAVEPOINT)
		frappe.local.db.rollback.side_effect = rollback

	def get_comments(self, shipment: str, comment_type: str) -> list[str]:
		return frappe.get_all(
			"Comment",
			filters={
				"reference_doctype": "Shipment",
				"reference_name": shipment,
				"comment_type": comment_type,
			},
			pluck="content",
		)

	def get_summary(self) -> dict:
		event, summary = self.publish_realtime.call_args.args
		self.assertEqual(event, "dhl24_booking_done")
		return summary

	def test_shipments_are_booked_for_the_day_with_a_courier(self):
		to_book = make_shipment(pickup_address_name=self.warehouse, pickup_date=today())
		booked_before = make_shipment(
			service_provider="DHL24",
			shipment_id="90000000009",
			status="Booked",
			pickup_address_name=self.warehouse,
		)
		draft = make_shipment(docstatus=0)
		booked_elsewhere = make_shipment(service_provider="SendCloud", shipment_id="123", status="Booked")

		book_shipments(
			[to_book.name, booked_before.name, draft.name, booked_elsewhere.name], "AH", self.day, COURIER
		)

		self.assertEqual(
			self.get_summary(),
			{
				"booked": [to_book.name],
				"failed": [
					{"shipment": draft.name, "error": "It isn't submitted."},
					{"shipment": booked_elsewhere.name, "error": "It is booked with SendCloud."},
				],
				"couriers": [{"booking": "ORDER-1", "shipments": [to_book.name, booked_before.name]}],
				"courier_errors": [],
				"labels": [to_book.name, booked_before.name],
				"warnings": [],
				"pickup_date": self.day,
			},
		)
		# DHL24 is asked once for what earlier bookings left, since the Shipments to book were made
		self.client.get_my_shipments.assert_called_once_with(today(), today())
		self.client.get_labels_data.assert_not_called()

		[sent] = self.client.create_shipments.call_args.args[0]
		self.assertEqual(sent["shipmentDate"], self.day)
		self.client.book_courier.assert_called_once_with(
			self.day, "10:00", "14:00", ["90000000001", "90000000009"], "Szkło"
		)

		to_book.reload()
		self.assertEqual(
			(to_book.service_provider, to_book.shipment_id, to_book.carrier_service, to_book.status),
			("DHL24", "90000000001", "Domestic", "Booked"),
		)
		self.assertEqual(
			(str(to_book.pickup_date), str(to_book.pickup_from), to_book.courier_booking),
			(self.day, "10:00:00", "ORDER-1"),
		)
		self.assertEqual(to_book.shipment_amount, 22.0)

	def test_one_courier_per_pickup_address(self):
		from_warehouse = make_shipment(pickup_address_name=self.warehouse)
		from_shop = make_shipment(pickup_address_name=make_address("_Test DHL24 Shop"))
		self.client.create_shipments.side_effect = [["90000000001"], ["90000000002"]]
		self.client.book_courier.side_effect = [["ORDER-1"], ["ORDER-2"]]

		book_shipments([from_warehouse.name, from_shop.name], "AH", self.day, COURIER)

		self.assertEqual(
			self.get_summary()["couriers"],
			[
				{"booking": "ORDER-1", "shipments": [from_warehouse.name]},
				{"booking": "ORDER-2", "shipments": [from_shop.name]},
			],
		)

	def test_no_courier_unless_asked(self):
		shipment = make_shipment()

		book_shipments([shipment.name], "AH", self.day)

		self.client.book_courier.assert_not_called()
		self.assertEqual(self.get_summary()["couriers"], [])
		self.assertIsNone(frappe.db.get_value("Shipment", shipment.name, "courier_booking"))

	def test_courier_dhl24_refuses(self):
		shipment = make_shipment()
		self.client.book_courier.side_effect = DHL24Error("Kurier niedostępny w tych godzinach")

		book_shipments([shipment.name], "AH", self.day, COURIER)

		summary = self.get_summary()
		self.assertEqual(summary["booked"], [shipment.name])
		self.assertEqual(
			summary["courier_errors"],
			[{"shipments": [shipment.name], "error": "Kurier niedostępny w tych godzinach"}],
		)

	def test_a_shipment_dhl24_refuses_doesnt_stop_the_others(self):
		refused, booked = make_shipment(), make_shipment()
		self.client.create_shipments.side_effect = [DHL24Error("Nieprawidłowy kod pocztowy"), ["90000000002"]]

		book_shipments([refused.name, booked.name], "AH", self.day)

		summary = self.get_summary()
		self.assertEqual(
			summary["failed"], [{"shipment": refused.name, "error": "Nieprawidłowy kod pocztowy"}]
		)
		self.assertEqual((summary["booked"], summary["labels"]), ([booked.name], [booked.name]))

	def test_delivery_notes_that_fail_after_dhl24_booked_dont_lose_the_booking(self):
		shipment = make_shipment(shipment_delivery_note=[{"delivery_note": "_Test DN 1"}])
		self.emulate_transactions()

		def lock_wait_timeout(delivery_notes, shipment_info):
			# Half way through, as the next Delivery Note waits for its lock
			frappe.db.set_value("Shipment", shipment.name, "description_of_content", "_Test half updated")
			raise frappe.QueryTimeoutError("Lock wait timeout exceeded")

		# An Error Log is kept whatever the transaction does, so a test mustn't write one
		with (
			patch(
				"polish_shipping.dhl24.batch.update_delivery_note", side_effect=lock_wait_timeout
			) as update,
			patch.object(frappe, "log_error", return_value=frappe._dict(name="_Test Log")) as log_error,
		):
			book_shipments([shipment.name], "AH", self.day)

		self.assertEqual(update.call_args.kwargs["delivery_notes"], ["_Test DN 1"])
		self.assertEqual(update.call_args.kwargs["shipment_info"]["carrier"], "DHL")

		# The booking is kept, and what the Delivery Notes got of it is undone
		shipment.reload()
		self.assertEqual(
			(shipment.shipment_id, shipment.status, shipment.description_of_content),
			("90000000001", "Booked", "_Test robot"),
		)

		# The failure is logged, commented on the Shipment and told in the summary
		self.assertEqual(
			log_error.call_args_list[0].kwargs,
			{
				"title": f"Delivery Notes of Shipment {shipment.name} weren't updated after booking with DHL24",
				"reference_doctype": "Shipment",
				"reference_name": shipment.name,
			},
		)
		[comment] = self.get_comments(shipment.name, "Comment")
		self.assertIn("_Test DN 1", comment)
		self.assertIn("_Test Log", comment)
		summary = self.get_summary()
		self.assertEqual((summary["booked"], summary["failed"]), ([shipment.name], []))
		self.assertEqual(summary["warnings"], [{"shipment": shipment.name, "message": comment}])

		# Booking it again doesn't book another
		book_shipments([shipment.name], "AH", self.day)
		self.client.create_shipments.assert_called_once()
		self.assertEqual(self.get_summary()["labels"], [shipment.name])

	def test_a_booking_that_stopped_before_saving_is_taken_up_next_time(self):
		shipment = make_shipment()
		self.emulate_transactions()

		# The worker is stopped as DHL24's answer is committed: the Shipment is left as it was
		savepoint = frappe.local.db.commit.side_effect
		commits = []

		def commit(*args, **kwargs):
			commits.append(1)
			if len(commits) == 1:
				raise ConnectionError("Lost connection to MariaDB")
			savepoint()

		frappe.local.db.commit.side_effect = commit
		with patch.object(frappe, "log_error", return_value=frappe._dict(name="_Test Log")):
			book_shipments([shipment.name], "AH", self.day)

		self.assertEqual([row["shipment"] for row in self.get_summary()["failed"]], [shipment.name])
		shipment.reload()
		self.assertEqual((shipment.shipment_id, shipment.status), (None, "Submitted"))

		# DHL24 has it all the same, under the Shipment's name
		self.client.get_my_shipments.return_value = [listed("90000000001", "00-001")]
		self.client.get_labels_data.return_value = [labels_data("90000000001", shipment.name, self.day)]

		book_shipments([shipment.name], "AH", self.day)

		self.client.create_shipments.assert_called_once()
		self.client.get_labels_data.assert_called_once_with(["90000000001"])
		shipment.reload()
		self.assertEqual((shipment.shipment_id, shipment.status), ("90000000001", "Booked"))
		self.assertEqual(self.get_summary()["booked"], [shipment.name])

	def test_a_shipment_an_earlier_booking_left_at_dhl24_is_taken(self):
		shipment = make_shipment()
		make_shipment(service_provider="DHL24", shipment_id="90000000005", status="Booked")
		earlier_day = add_days(today(), 1)
		self.client.get_my_shipments.return_value = [
			# Another Shipment's
			listed("90000000005", "00-001"),
			# To a postcode none of the Shipments go to
			listed("90000000006", "31-000"),
			# The one, to the Shipment's postcode; and one DHL24 gave no postcode of
			listed("90000000007", "00-001"),
			listed("90000000008", None),
		]
		self.client.get_labels_data.return_value = [
			labels_data("90000000007", shipment.name, earlier_day, "AH"),
			labels_data("90000000008", "SHIPMENT-OF-ANOTHER-SITE", earlier_day),
		]

		book_shipments([shipment.name], "AH", self.day)

		self.client.create_shipments.assert_not_called()
		self.client.get_labels_data.assert_called_once_with(["90000000007", "90000000008"])
		shipment.reload()
		self.assertEqual(
			(shipment.shipment_id, shipment.awb_number, shipment.carrier_service, shipment.status),
			("90000000007", "90000000007", "Domestic", "Booked"),
		)
		# On the day DHL24 has it sent, and at the price of its product
		self.assertEqual((str(shipment.pickup_date), shipment.shipment_amount), (earlier_day, 22.0))

		summary = self.get_summary()
		self.assertEqual(summary["booked"], [shipment.name])
		messages = [row["message"] for row in summary["warnings"]]
		self.assertEqual(len(messages), 2)
		self.assertIn("90000000007", messages[0])
		self.assertIn(earlier_day, messages[1])
		self.assertCountEqual(self.get_comments(shipment.name, "Info"), messages)

	def test_nothing_is_booked_when_dhl24_cant_say_what_it_has(self):
		shipments = [make_shipment().name, make_shipment().name]
		self.client.get_my_shipments.side_effect = DHL24Error("Serwis chwilowo niedostępny")

		book_shipments(shipments, "AH", self.day)

		summary = self.get_summary()
		self.assertEqual([row["shipment"] for row in summary["failed"]], shipments)
		self.assertIn("Serwis chwilowo niedostępny", summary["failed"][0]["error"])
		# Asked once for the batch
		self.client.get_my_shipments.assert_called_once()
		self.client.create_shipments.assert_not_called()

	def test_dhl24_isnt_asked_when_nothing_is_to_book(self):
		booked = make_shipment(service_provider="DHL24", shipment_id="90000000009", status="Booked")

		book_shipments([booked.name], "AH", self.day)

		self.client.get_my_shipments.assert_not_called()
		self.assertEqual(self.get_summary()["labels"], [booked.name])

	def test_unexpected_error_is_logged(self):
		shipment = make_shipment()
		self.client.create_shipments.side_effect = ConnectionError("DHL24 is down")

		with patch.object(frappe, "log_error", return_value=frappe._dict(name="_Test Log")) as log_error:
			book_shipments([shipment.name], "AH", self.day, COURIER)

		log_error.assert_called_once()
		summary = self.get_summary()
		self.assertIn("_Test Log", summary["failed"][0]["error"])
		self.assertEqual(summary["labels"], [])
		self.client.book_courier.assert_not_called()


class TestBookRequest(DHL24TestCase):
	def setUp(self):
		super().setUp()
		self.shipments = json.dumps([make_shipment().name])
		self.tomorrow = add_days(today(), 1)

	def test_job_is_queued_once_per_user(self):
		with patch("frappe.enqueue") as enqueue:
			book(self.shipments, "AH", self.tomorrow, 1, "10:00:00", "14:00", "Szkło")

			kwargs = enqueue.call_args.kwargs
			self.assertEqual(kwargs["job_id"], f"dhl24-booking-{frappe.session.user}")
			self.assertTrue(kwargs["deduplicate"])
			self.assertEqual(
				(kwargs["shipments"], kwargs["product"], kwargs["pickup_date"], kwargs["courier"]),
				(json.loads(self.shipments), "AH", self.tomorrow, COURIER),
			)

			book(self.shipments, "AH", self.tomorrow, 0)
			self.assertIsNone(enqueue.call_args.kwargs["courier"])

			enqueue.return_value = None
			self.assertRaises(frappe.ValidationError, book, self.shipments, "AH", self.tomorrow, 0)

	def test_what_is_checked_before_booking(self):
		cases = {
			"service not offered": (self.shipments, "09", self.tomorrow, 0),
			"no Shipments": (json.dumps([]), "AH", self.tomorrow, 0),
			"past day": (self.shipments, "AH", add_days(today(), -1), 0),
			"courier without hours": (self.shipments, "AH", self.tomorrow, 1),
		}
		with patch("frappe.enqueue") as enqueue:
			for case, args in cases.items():
				with self.subTest(case=case):
					self.assertRaises(frappe.ValidationError, book, *args)

			set_settings(enabled=0)
			self.assertRaises(frappe.ValidationError, book, self.shipments, "AH", self.tomorrow, 0)
		enqueue.assert_not_called()

	def test_booking_options(self):
		set_settings(product_12=1, default_product="12")
		self.assertEqual(
			get_booking_options(),
			{
				"products": [{"value": "AH", "label": "Domestic"}, {"value": "12", "label": "Domestic 12"}],
				"default": "12",
			},
		)


class TestPrinting(DHL24TestCase):
	def setUp(self):
		super().setUp()
		self.addCleanup(
			lambda: [frappe.local.response.pop(key, None) for key in ("filename", "filecontent", "type")]
		)

	def test_labels_in_one_pdf(self):
		shipments = [
			make_shipment(service_provider="DHL24", shipment_id=f"9000000000{number}", status="Booked")
			for number in range(1, 5)
		]

		download_labels(json.dumps([shipment.name for shipment in shipments]))

		self.client.get_labels.assert_called_once_with(
			["90000000001", "90000000002", "90000000003", "90000000004"], "BLP"
		)
		self.assertEqual(frappe.local.response.type, "pdf")
		self.assertEqual(len(PdfReader(BytesIO(frappe.local.response.filecontent)).pages), 4)

	def test_labels_of_shipments_dhl24_didnt_book(self):
		for shipment in (make_shipment(), make_shipment(service_provider="SendCloud", shipment_id="123")):
			with self.subTest(shipment=shipment.name):
				self.assertRaises(frappe.ValidationError, download_labels, json.dumps([shipment.name]))
		self.client.get_labels.assert_not_called()

	def test_pnp(self):
		download_pnp("2026-11-03")

		self.client.get_pnp.assert_called_once_with("2026-11-03")
		self.assertEqual(frappe.local.response.type, "pdf")
		self.assertEqual(frappe.local.response.filename, "DHL24 PNP 2026-11-03.pdf")
