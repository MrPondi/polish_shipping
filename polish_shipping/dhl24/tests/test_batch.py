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
from polish_shipping.dhl24.courier import book_courier
from polish_shipping.dhl24.provider import ATTEMPT_FIELD, booking_reference, get_site_mark
from polish_shipping.dhl24.tests.utils import (
	DHL24TestCase,
	live_switch,
	made_at,
	make_address,
	make_shipment,
	set_settings,
)
from polish_shipping.patches.mark_unfinished_dhl24_bookings import legacy_attempt

COURIER = {"from": "10:00", "to": "14:00", "note": "Szkło"}

# What the job's commits are in a test that emulates its transactions
SAVEPOINT = "dhl24_job"


# DHL24's answer for a shipment it doesn't have
NO_SUCH_SHIPMENT = "Błędy walidacji przesyłki: Brak przesyłki o podanym numerze"


def listed(shipment_id: str, postcode: str | None, status: str = "Nowa") -> SimpleNamespace:
	"""A shipment of getMyShipments (ShipmentBasicData)"""
	return SimpleNamespace(
		shipmentId=shipment_id,
		created=today(),
		receiver=SimpleNamespace(postalCode=postcode),
		orderStatus=status,
	)


def labels_data(
	shipment_id: str,
	shipment: str,
	shipment_date: str,
	product: str = "AH",
	postcode: str = "00-001",
	weights: tuple = (2.0,),
	reference: str | None = None,
) -> SimpleNamespace:
	"""
	A shipment of getLabelsData (ItemToLabelDataResponse), made for a Shipment of this site, to make_shipment's
	address and parcel: a piece of 2 kg
	"""
	return SimpleNamespace(
		shipmentId=shipment_id,
		reference=reference or booking_reference(shipment),
		shipmentTime=SimpleNamespace(shipmentDate=shipment_date),
		service=SimpleNamespace(product=product),
		receiver=SimpleNamespace(postalCode=postcode),
		pieceList=SimpleNamespace(
			item=[SimpleNamespace(type="PACKAGE", weight=weight, quantity=1) for weight in weights]
		),
	)


def leave_attempt(shipment, day: str | None = None):
	"""What a booking that stopped before saving DHL24's answer leaves on the Shipment"""
	shipment.db_set(ATTEMPT_FIELD, f"{day or today()} 09:00:00 _earlier", update_modified=False)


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
			pickup_date=self.day,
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
		# No booking of them stopped midway, so DHL24 isn't asked what one left
		self.client.get_my_shipments.assert_not_called()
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
		# The attempt is over
		self.assertIsNone(to_book.get(ATTEMPT_FIELD))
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
		# Said on the Shipment too, as the summary is shown once
		self.assertEqual(
			self.get_comments(shipment.name, "Comment"),
			[
				"Booked with DHL24, but no courier was booked for it: Kurier niedostępny w tych godzinach. Book one with Book Courier in the DHL24 Shipment list."
			],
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

	def test_a_booking_is_told_as_booked_when_its_failure_after_it_cant_be_logged(self):
		shipment = make_shipment(shipment_delivery_note=[{"delivery_note": "_Test DN 1"}])
		# The database went away after the booking was committed
		frappe.local.db.rollback.side_effect = frappe.db.OperationalError(2006, "MySQL server has gone away")

		with (
			patch(
				"polish_shipping.dhl24.batch.update_delivery_note",
				side_effect=frappe.db.OperationalError(2006, "MySQL server has gone away"),
			),
			patch("polish_shipping.dhl24.batch.update_tracking", side_effect=ConnectionError("gone")),
			patch.object(frappe, "log_error", return_value=frappe._dict(name="_Test Log")),
		):
			book_shipments([shipment.name], "AH", self.day)

		summary = self.get_summary()
		self.assertEqual((summary["booked"], summary["failed"]), ([shipment.name], []))
		[warning] = summary["warnings"]
		self.assertIn("couldn't be logged", warning["message"])

	def test_a_booking_that_stopped_before_saving_is_taken_up_next_time(self):
		shipment = make_shipment()
		self.emulate_transactions()

		# The worker is stopped as DHL24's answer is committed, after the attempt was: the Shipment is left as
		# it was, but for the attempt
		savepoint = frappe.local.db.commit.side_effect
		commits = []

		def commit(*args, **kwargs):
			commits.append(1)
			if len(commits) == 2:
				raise ConnectionError("Lost connection to MariaDB")
			savepoint()

		frappe.local.db.commit.side_effect = commit
		with patch.object(frappe, "log_error", return_value=frappe._dict(name="_Test Log")):
			book_shipments([shipment.name], "AH", self.day)

		self.assertEqual([row["shipment"] for row in self.get_summary()["failed"]], [shipment.name])
		shipment.reload()
		self.assertEqual((shipment.shipment_id, shipment.status), (None, "Submitted"))
		self.assertTrue(shipment.get(ATTEMPT_FIELD))

		# DHL24 has it all the same, under the Shipment's name
		self.client.get_my_shipments.return_value = [listed("90000000001", "00-001")]
		self.client.get_labels_data.return_value = [labels_data("90000000001", shipment.name, self.day)]

		book_shipments([shipment.name], "AH", self.day)

		self.client.create_shipments.assert_called_once()
		self.client.get_labels_data.assert_called_once_with(["90000000001"])
		shipment.reload()
		self.assertEqual((shipment.shipment_id, shipment.status), ("90000000001", "Booked"))
		self.assertIsNone(shipment.get(ATTEMPT_FIELD))
		self.assertEqual(self.get_summary()["booked"], [shipment.name])

	def test_a_shipment_an_earlier_booking_left_at_dhl24_is_taken(self):
		shipment = make_shipment()
		leave_attempt(shipment, add_days(today(), -3))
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
			# A Shipment of the same name, of another site on the account
			labels_data("90000000008", shipment.name, earlier_day, reference=f"{shipment.name}/ffffff"),
		]

		book_shipments([shipment.name], "AH", self.day)

		self.client.create_shipments.assert_not_called()
		# Asked of the shipments made since the day before the attempt
		self.client.get_my_shipments.assert_called_once_with(add_days(today(), -4), today())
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

	def test_a_booking_from_before_attempts_is_found_by_the_shipments_name(self):
		shipment, other = make_shipment(), make_shipment()
		# As the patch marks a Shipment made before attempts were saved
		for doc in (shipment, other):
			doc.db_set(ATTEMPT_FIELD, legacy_attempt(doc.creation), update_modified=False)
		self.client.get_my_shipments.return_value = [listed("90000000007", "00-001")]
		self.client.get_labels_data.return_value = [
			labels_data("90000000007", shipment.name, self.day, reference=shipment.name)
		]

		book_shipments([shipment.name, other.name], "AH", self.day)

		self.assertEqual(frappe.db.get_value("Shipment", shipment.name, "shipment_id"), "90000000007")
		# Another Shipment's name isn't this one's: it is booked anew
		self.assertEqual(frappe.db.get_value("Shipment", other.name, "shipment_id"), "90000000001")
		self.client.create_shipments.assert_called_once()

	def test_a_shipment_by_its_name_alone_isnt_taken_for_an_attempt_of_today(self):
		shipment = make_shipment()
		leave_attempt(shipment)
		self.client.get_my_shipments.return_value = [listed("90000000007", "00-001")]
		self.client.get_labels_data.return_value = [
			labels_data("90000000007", shipment.name, self.day, reference=shipment.name)
		]

		book_shipments([shipment.name], "AH", self.day)

		self.assertEqual(frappe.db.get_value("Shipment", shipment.name, "shipment_id"), "90000000001")

	def test_only_a_shipment_with_an_attempt_waits_for_dhl24_to_say_what_it_has(self):
		stopped, other = make_shipment(), make_shipment()
		leave_attempt(stopped)
		self.client.get_my_shipments.side_effect = DHL24Error("Serwis chwilowo niedostępny")

		book_shipments([stopped.name, other.name], "AH", self.day)

		summary = self.get_summary()
		self.assertEqual([row["shipment"] for row in summary["failed"]], [stopped.name])
		self.assertIn("Serwis chwilowo niedostępny", summary["failed"][0]["error"])
		self.assertEqual(summary["booked"], [other.name])
		self.client.get_my_shipments.assert_called_once()
		self.client.create_shipments.assert_called_once()
		# Its attempt is kept, for the next Book
		self.assertTrue(frappe.db.get_value("Shipment", stopped.name, ATTEMPT_FIELD))

	def test_what_another_booking_left_while_this_one_ran_is_found(self):
		"""
		Another user's booking of the second Shipment stops after DHL24 created its shipment, while this one
		books the first: the second is looked for again once this one gets to it, and isn't booked twice. The
		first was looked for at DHL24 before that, as an earlier booking of it stopped too.
		"""
		first, second = make_shipment(), make_shipment()
		leave_attempt(first)
		self.emulate_transactions()

		def create_shipments(shipments):
			if shipments[0]["reference"] == booking_reference(first.name):
				# Meanwhile, the other booking's worker stopped after DHL24 created 90000000002
				frappe.db.set_value(
					"Shipment",
					second.name,
					ATTEMPT_FIELD,
					f"{today()} 09:00:00 _other",
					update_modified=False,
				)
				self.client.get_my_shipments.return_value = [listed("90000000002", "00-001")]
				self.client.get_labels_data.return_value = [labels_data("90000000002", second.name, self.day)]
				return ["90000000001"]
			return ["90000000003"]

		self.client.create_shipments.side_effect = create_shipments

		book_shipments([first.name, second.name], "AH", self.day)

		self.assertEqual(self.client.create_shipments.call_count, 1)
		# Asked for each, once it was locked
		self.assertEqual(self.client.get_my_shipments.call_count, 2)
		self.assertEqual(frappe.db.get_value("Shipment", first.name, "shipment_id"), "90000000001")
		self.assertEqual(frappe.db.get_value("Shipment", second.name, "shipment_id"), "90000000002")
		summary = self.get_summary()
		self.assertEqual((summary["booked"], summary["failed"]), ([first.name, second.name], []))

	def test_a_booking_that_started_as_this_one_did_ends_this_one(self):
		"""Another booking takes the Shipment between this one's commit of its attempt and its lock again"""
		shipment = make_shipment()
		self.emulate_transactions()
		savepoint = frappe.local.db.commit.side_effect
		commits = []

		def commit(*args, **kwargs):
			commits.append(1)
			if len(commits) == 1:
				frappe.db.set_value(
					"Shipment",
					shipment.name,
					ATTEMPT_FIELD,
					f"{today()} 09:00:00 _other",
					update_modified=False,
				)
			savepoint()

		frappe.local.db.commit.side_effect = commit

		book_shipments([shipment.name], "AH", self.day)

		self.client.create_shipments.assert_not_called()
		[failed] = self.get_summary()["failed"]
		self.assertIn("booked or cancelled by someone else", failed["error"])
		# The other booking's attempt stays
		self.assertEqual(
			frappe.db.get_value("Shipment", shipment.name, ATTEMPT_FIELD), f"{today()} 09:00:00 _other"
		)

	def test_more_than_one_shipment_earlier_bookings_left_takes_none(self):
		shipment, other = make_shipment(), make_shipment()
		leave_attempt(shipment)
		self.client.get_my_shipments.return_value = [
			listed("90000000007", "00-001"),
			listed("90000000008", "00-001"),
		]
		self.client.get_labels_data.return_value = [
			labels_data("90000000007", shipment.name, self.day),
			labels_data("90000000008", shipment.name, self.day),
		]
		self.client.create_shipments.return_value = ["90000000009"]

		book_shipments([shipment.name, other.name], "AH", self.day)

		summary = self.get_summary()
		[failed] = summary["failed"]
		self.assertEqual(failed["shipment"], shipment.name)
		self.assertIn("90000000007, 90000000008", failed["error"])
		self.assertEqual(summary["booked"], [other.name])
		# Neither is taken, nor another booked, and the attempt stays until it is settled in DHL24
		shipment.reload()
		self.assertEqual((shipment.shipment_id, shipment.status), (None, "Submitted"))
		self.assertTrue(shipment.get(ATTEMPT_FIELD))
		self.client.create_shipments.assert_called_once()
		[sent] = self.client.create_shipments.call_args.args[0]
		self.assertEqual(sent["reference"], booking_reference(other.name))

	def test_a_shipment_with_its_reference_that_goes_elsewhere_isnt_taken(self):
		shipment = make_shipment()
		leave_attempt(shipment)
		self.client.get_my_shipments.return_value = [
			listed("90000000007", "00-001"),
			listed("90000000008", "00-001"),
			listed("90000000009", None),
		]
		self.client.get_labels_data.return_value = [
			# To another postcode, which getMyShipments didn't give
			labels_data("90000000009", shipment.name, self.day, postcode="31-000"),
			# Other parcels
			labels_data("90000000007", shipment.name, self.day, weights=(2.0, 5.0)),
			labels_data("90000000008", shipment.name, self.day, weights=(3.0,)),
		]

		book_shipments([shipment.name], "AH", self.day)

		# Booked anew, and the user told of them
		self.client.create_shipments.assert_called_once()
		self.assertEqual(frappe.db.get_value("Shipment", shipment.name, "shipment_id"), "90000000001")
		messages = [row["message"] for row in self.get_summary()["warnings"]]
		self.assertEqual(len(messages), 3)
		for shipment_id in ("90000000007", "90000000008", "90000000009"):
			self.assertTrue(any(shipment_id in message for message in messages), shipment_id)

	def test_parcels_a_row_counts_are_a_piece_each(self):
		shipment = make_shipment(
			parcels=[
				{"length": 30, "width": 20, "height": 10, "weight": 2, "count": 2},
				{"length": 10, "width": 10, "height": 10, "weight": 1.25, "count": 1},
			]
		)
		leave_attempt(shipment)
		self.client.get_my_shipments.return_value = [listed("90000000007", "00-001")]
		self.client.get_labels_data.return_value = [
			labels_data("90000000007", shipment.name, self.day, weights=(2.0, 2.0, 1.25))
		]

		book_shipments([shipment.name], "AH", self.day)

		self.client.create_shipments.assert_not_called()
		self.assertEqual(frappe.db.get_value("Shipment", shipment.name, "shipment_id"), "90000000007")

	def test_deleted_shipments_are_left_out(self):
		shipment = make_shipment()
		leave_attempt(shipment)
		self.client.get_my_shipments.return_value = [
			listed("90000000006", "00-001", status="Usunięta"),
			listed("90000000007", "00-001"),
			# Deleted as the lookup ran: getLabelsData faults for all three it is asked of
			listed("90000000008", "00-001", status="Zamówiony kurier"),
		]

		def get_labels_data(shipment_ids):
			if "90000000008" in shipment_ids:
				raise DHL24Error(NO_SUCH_SHIPMENT)
			return [labels_data("90000000007", shipment.name, self.day)]

		self.client.get_labels_data.side_effect = get_labels_data

		book_shipments([shipment.name], "AH", self.day)

		self.assertEqual(
			[call.args[0] for call in self.client.get_labels_data.call_args_list],
			[["90000000007", "90000000008"], ["90000000007"], ["90000000008"]],
		)
		self.client.create_shipments.assert_not_called()
		self.assertEqual(frappe.db.get_value("Shipment", shipment.name, "shipment_id"), "90000000007")

	def test_a_fault_of_one_shipment_at_dhl24_holds_only_the_shipments_it_may_be_for(self):
		held = make_shipment()
		elsewhere = make_shipment(
			delivery_address_name=make_address("_Test DHL24 Kraków", "Wąwozowa 2", pincode="31-000")
		)
		for shipment in (held, elsewhere):
			leave_attempt(shipment)
		self.client.get_my_shipments.return_value = [listed("90000000007", "00-001")]
		self.client.get_labels_data.side_effect = DHL24Error("Błąd wewnętrzny")
		self.client.create_shipments.return_value = ["90000000009"]

		book_shipments([held.name, elsewhere.name], "AH", self.day)

		summary = self.get_summary()
		[failed] = summary["failed"]
		self.assertEqual(failed["shipment"], held.name)
		self.assertIn("90000000007: Błąd wewnętrzny", failed["error"])
		# 90000000007 goes to Warsaw: the Shipment to Kraków is booked, without asking of it
		self.assertEqual(summary["booked"], [elsewhere.name])
		self.client.get_labels_data.assert_called_with(["90000000007"])
		self.assertEqual(self.client.get_labels_data.call_count, 2)

	def test_no_courier_for_a_shipment_dhl24_has_sent_on_another_day(self):
		taken, booked = (
			make_shipment(pickup_address_name=self.warehouse),
			make_shipment(pickup_address_name=self.warehouse),
		)
		leave_attempt(taken)
		other_day = add_days(today(), 1)
		self.client.get_my_shipments.return_value = [listed("90000000007", "00-001")]
		self.client.get_labels_data.return_value = [labels_data("90000000007", taken.name, other_day)]
		self.client.create_shipments.return_value = ["90000000008"]

		book_shipments([taken.name, booked.name], "AH", self.day, COURIER)

		summary = self.get_summary()
		self.assertEqual(summary["couriers"], [{"booking": "ORDER-1", "shipments": [booked.name]}])
		self.client.book_courier.assert_called_once_with(self.day, "10:00", "14:00", ["90000000008"], "Szkło")
		# The taken one keeps its day, and the user is told to book its courier
		self.assertEqual(
			(str(frappe.db.get_value("Shipment", taken.name, "pickup_date")), None),
			(other_day, frappe.db.get_value("Shipment", taken.name, "courier_booking")),
		)
		courier_warnings = [
			row["message"] for row in summary["warnings"] if row["message"].startswith("No courier")
		]
		self.assertEqual(len(courier_warnings), 1)
		self.assertIn(other_day, courier_warnings[0])

	def test_no_day_that_has_passed_is_offered_for_the_courier_of_a_shipment_taken(self):
		taken = make_shipment(pickup_address_name=self.warehouse)
		past_day = add_days(today(), -2)
		leave_attempt(taken, past_day)
		self.client.get_my_shipments.return_value = [listed("90000000007", "00-001")]
		self.client.get_labels_data.return_value = [labels_data("90000000007", taken.name, past_day)]

		book_shipments([taken.name], "AH", self.day, COURIER)

		self.client.book_courier.assert_not_called()
		self.assertIn(
			"No courier was booked for it with the others: DHL24 has it sent on a day that has passed. Book its courier with Book Courier.",
			[row["message"] for row in self.get_summary()["warnings"]],
		)

	def test_a_shipment_is_taken_without_its_price(self):
		shipment = make_shipment()
		leave_attempt(shipment)
		self.client.get_my_shipments.return_value = [listed("90000000007", "00-001")]
		self.client.get_labels_data.return_value = [labels_data("90000000007", shipment.name, self.day)]
		self.client.get_price.side_effect = DHL24Error("Cennik niedostępny")

		book_shipments([shipment.name], "AH", self.day)

		summary = self.get_summary()
		self.assertEqual(summary["booked"], [shipment.name])
		self.assertEqual(
			frappe.db.get_value("Shipment", shipment.name, ["shipment_id", "shipment_amount"]),
			("90000000007", 0.0),
		)
		self.assertTrue(any("Cennik niedostępny" in row["message"] for row in summary["warnings"]))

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

	def test_same_day_pickup_only_before_the_cut_off(self):
		with (
			self.change_settings("Shipping Settings", {"same_day_pickup_until": "12:00"}),
			patch("frappe.enqueue") as enqueue,
		):
			with made_at("2026-11-10 11:00"):
				book(self.shipments, "AH", "2026-11-10", 0)
				self.assertEqual(enqueue.call_args.kwargs["pickup_date"], "2026-11-10")

			enqueue.reset_mock()
			with made_at("2026-11-10 12:30"):
				with self.assertRaisesRegex(frappe.ValidationError, "only before 12:00"):
					book(self.shipments, "AH", "2026-11-10", 0)
			enqueue.assert_not_called()

	def test_parcels_taken_to_dhl_can_go_today_after_the_cut_off(self):
		self_delivery = json.dumps([make_shipment(pickup_type="Self delivery").name])
		with_pickup = json.dumps([*json.loads(self_delivery), *json.loads(self.shipments)])
		with (
			self.change_settings("Shipping Settings", {"same_day_pickup_until": "12:00"}),
			patch("frappe.enqueue") as enqueue,
			made_at("2026-11-10 12:30"),
		):
			book(self_delivery, "AH", "2026-11-10", 0)
			self.assertEqual(enqueue.call_args.kwargs["pickup_date"], "2026-11-10")

			enqueue.reset_mock()
			cases = {
				"with a courier": (self_delivery, "AH", "2026-11-10", 1, "13:00", "16:00"),
				"with a Shipment a courier picks up": (with_pickup, "AH", "2026-11-10", 0),
				"past day": (self_delivery, "AH", "2026-11-09", 0),
			}
			for case, args in cases.items():
				with self.subTest(case=case):
					self.assertRaises(frappe.ValidationError, book, *args)
			enqueue.assert_not_called()

	def test_a_site_that_doesnt_call_dhl24_books_nothing(self):
		booked = make_shipment(service_provider="DHL24", shipment_id="90000000001", status="Booked")
		with patch("frappe.enqueue") as enqueue, live_switch(False):
			with self.assertRaisesRegex(frappe.ValidationError, "integrations_live"):
				book(self.shipments, "AH", self.tomorrow, 0)
			with self.assertRaisesRegex(frappe.ValidationError, "integrations_live"):
				book_courier(json.dumps([booked.name]), self.tomorrow, "10:00", "14:00")
		enqueue.assert_not_called()
		self.client.book_courier.assert_not_called()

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

	def test_a_site_that_doesnt_call_dhl24_prints_nothing(self):
		booked = make_shipment(service_provider="DHL24", shipment_id="90000000001")
		with live_switch(False):
			with self.assertRaisesRegex(frappe.ValidationError, "integrations_live"):
				download_labels(json.dumps([booked.name]))
			with self.assertRaisesRegex(frappe.ValidationError, "integrations_live"):
				download_pnp("2026-11-03")
		self.client.get_labels.assert_not_called()
		self.client.get_pnp.assert_not_called()

	def test_pnp(self):
		download_pnp("2026-11-03")

		self.client.get_pnp.assert_called_once_with("2026-11-03")
		self.assertEqual(frappe.local.response.type, "pdf")
		self.assertEqual(frappe.local.response.filename, "DHL24 PNP 2026-11-03.pdf")
