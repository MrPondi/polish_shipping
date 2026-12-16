"""
Booking Shipments with DHL24 in batches from the DHL24 Shipment list, as an operator confirms them on the DHL24
site, and printing their labels and DHL24's protocol of the day in one PDF each
"""

from contextlib import suppress
from io import BytesIO

import frappe
from erpnext_shipping.erpnext_shipping.providers import ShipmentContext
from erpnext_shipping.erpnext_shipping.shipping import update_delivery_note, update_tracking
from frappe import _
from frappe.utils import add_days, cint, flt, getdate, strip_html, today
from frappe.utils.data import get_link_to_form
from pypdf import PdfWriter

from polish_shipping.dhl24.client import DHL24Error, get_items
from polish_shipping.dhl24.courier import (
	book_courier_for,
	check_not_past,
	check_pickup_date,
	check_pickup_time,
)
from polish_shipping.dhl24.provider import (
	ATTEMPT_FIELD,
	DHL24_ERRORS,
	LEGACY_ATTEMPT,
	PROVIDER,
	SELF_DELIVERY,
	booking_reference,
	check_live,
	get_booking,
	get_dhl24_provider,
	has_pallets,
)
from polish_shipping.dhl24.request import PRODUCTS, pieces
from polish_shipping.utils.address import postcode_digits

# The realtime event the booking job ends with, which the DHL24 Shipment list waits for
BOOKING_DONE = "dhl24_booking_done"

# getMyShipments lists the shipments created in at most 90 days
LOOKUP_DAYS = 90

# What getLabelsData answers for a shipment DHL24 doesn't have, deleted say
NO_SUCH_SHIPMENT = "Brak przesyłki"

# Words of getMyShipments' orderStatus that say a shipment is deleted or cancelled. DHL24 documents it as whether
# a courier is booked for the shipment: "Nowa" or "Zamówiony kurier" as seen in its sandbox, where a deleted
# shipment isn't listed at all.
DELETED_STATUSES = ("usunię", "usunie", "anulowana")


@frappe.whitelist()
def get_booking_options() -> dict:
	"""The DHL24 services to book Shipments with, and the default one"""
	frappe.has_permission("Shipment", "write", throw=True)
	settings = get_enabled_settings()
	return {
		"products": [{"value": product, "label": PRODUCTS[product]} for product in settings.get_products()],
		"default": settings.default_product,
	}


@frappe.whitelist(methods=["POST"])
def book(
	shipments: list[str] | str,
	product: str,
	pickup_date: str,
	book_courier: int = 1,
	pickup_from: str | None = None,
	pickup_to: str | None = None,
	note: str | None = None,
):
	"""
	Book the Shipments that aren't booked yet with a DHL24 product, to be sent on `pickup_date`. With
	`book_courier`, a courier comes for them and for the others without one. It is done in a background job,
	which ends with the BOOKING_DONE event.
	"""
	shipments = frappe.parse_json(shipments)
	if not shipments:
		frappe.throw(_("Select the Shipments to book."))
	for name in shipments:
		frappe.has_permission("Shipment", "write", doc=name, throw=True)

	check_live()
	if product not in get_enabled_settings().get_products():
		frappe.throw(_("{0} isn't one of the services of DHL24 Settings.").format(product))

	# The same-day cut-off is for a courier to come: parcels the shop takes to DHL itself, with no courier booked,
	# can go today whatever the time. With any other Shipment among them, it holds.
	if strict := [
		row.pickup_company
		for row in frappe.get_all(
			"Shipment", filters={"name": ["in", shipments]}, fields=["pickup_company", "pickup_type"]
		)
		if cint(book_courier) or row.pickup_type != SELF_DELIVERY
	]:
		day = check_pickup_date(pickup_date, strict)
	else:
		day = check_not_past(pickup_date)
	courier = None
	if cint(book_courier):
		time_from, time_to = check_pickup_time(pickup_from, pickup_to)
		courier = {"from": time_from, "to": time_to, "note": note}

	job = frappe.enqueue(
		"polish_shipping.dhl24.batch.book_shipments",
		queue="long",
		job_id=f"dhl24-booking-{frappe.session.user}",
		deduplicate=True,
		shipments=shipments,
		product=product,
		pickup_date=day.isoformat(),
		courier=courier,
	)
	if not job:
		frappe.throw(_("The Shipments you picked before are still being booked. Try again once they are."))


def book_shipments(shipments: list[str], product: str, pickup_date: str, courier: dict | None = None):
	"""The job of `book`"""
	summary = {
		"booked": [],
		"failed": [],
		"couriers": [],
		"courier_errors": [],
		"labels": [],
		# Shipments booked, with something the user should know: {"shipment", "message"}
		"warnings": [],
		"pickup_date": pickup_date,
	}
	steps = len(shipments) + 1
	earlier = EarlierBookings()

	for step, name in enumerate(shipments, start=1):
		frappe.publish_progress(
			step * 100 / steps, title=_("DHL24"), description=_("Booking Shipment {0}").format(name)
		)
		try:
			if book_shipment(name, product, pickup_date, earlier, summary["warnings"]):
				summary["booked"].append(name)
			summary["labels"].append(name)
		except Exception as e:
			frappe.db.rollback()
			summary["failed"].append({"shipment": name, "error": get_error(e, name)})

	if courier and summary["labels"]:
		frappe.publish_progress(
			len(shipments) * 100 / steps, title=_("DHL24"), description=_("Booking the courier")
		)
		groups, other_days = get_courier_groups(summary["labels"], pickup_date)
		for doc in other_days:
			summary["warnings"].append(
				{"shipment": doc.name, "message": get_other_day_warning(doc, pickup_date)}
			)
		for docs in groups:
			names = [doc.name for doc in docs]
			try:
				booking = book_courier_for(
					docs, getdate(pickup_date), courier["from"], courier["to"], courier.get("note")
				)
				frappe.db.commit()
				summary["couriers"].append({"booking": booking, "shipments": names})
			except Exception as e:
				frappe.db.rollback()
				error = get_error(e)
				summary["courier_errors"].append({"shipments": names, "error": error})
				comment_courier_refusal(docs, error)

	# Committed before BOOKING_DONE, on which the list reloads
	frappe.db.commit()  # nosemgrep: frappe-manual-commit
	frappe.publish_progress(100, title=_("DHL24"))
	frappe.publish_realtime(BOOKING_DONE, summary, user=frappe.session.user)


def get_other_day_warning(doc, pickup_date: str) -> str:
	"""
	What the user is told of a Shipment that DHL24 has sent on another day than the courier's, which didn't come
	for it. A day that has passed isn't offered: Book Courier starts with the first day a courier can come.
	"""
	if getdate(doc.pickup_date) < getdate(today()):
		return _(
			"No courier was booked for it with the others: DHL24 has it sent on a day that has passed. Book its courier with Book Courier."
		)
	return _(
		"No courier was booked for it with the others: DHL24 has it sent on {0}, not on {1}. Book its courier for {0} with Book Courier."
	).format(doc.pickup_date, pickup_date)


def comment_courier_refusal(docs: list, error: str):
	"""
	Say on each Shipment that no courier was booked for it, and why, as the summary is shown once: it stays in the
	DHL24 Shipment list, where Book Courier books one. It never throws, as the user is told by the summary.
	"""
	message = _(
		"Booked with DHL24, but no courier was booked for it: {0} Book one with Book Courier in the DHL24 Shipment list."
	).format(error if error.endswith(".") else f"{error}.")
	try:
		for doc in docs:
			doc.add_comment("Comment", message)
		frappe.db.commit()  # nosemgrep: frappe-manual-commit
	except Exception:
		with suppress(Exception):
			frappe.db.rollback()


def book_shipment(
	name: str,
	product: str,
	pickup_date: str,
	earlier: "EarlierBookings | None" = None,
	warnings: list | None = None,
) -> bool:
	"""
	Book a Shipment with a DHL24 product, to be sent on a day. Returns False when it was booked with DHL24
	already, and throws when it can't be booked. When an earlier booking of it stopped before saving DHL24's
	answer, the DHL24 shipment it left is looked for (`earlier`), and taken instead of booking another. What the
	user should know of a booking that went through is added to `warnings`.
	"""
	# Locked until DHL24's answer is saved: another booking of it waits, and then finds it booked
	doc = frappe.get_doc("Shipment", name, for_update=True)
	if doc.docstatus != 1:
		frappe.throw(_("It isn't submitted."))
	if doc.shipment_id:
		if get_dhl24_provider(doc.service_provider):
			return False
		frappe.throw(_("It is booked with {0}.").format(doc.service_provider))

	provider = get_dhl24_provider(PROVIDER)
	args = {**get_shipment_args(doc), "pickup_date": pickup_date}
	attempt = doc.get(ATTEMPT_FIELD)

	def make_context():
		# Each call gets a context of its own, as a provider may change it. The attempt an earlier booking left
		# is looked for below, before any booking.
		context = ShipmentContext(**args, shipment=name)
		context.checked_attempt = attempt
		return context

	notes = []
	found = None
	if attempt:
		# Looked for now that the Shipment is locked: what another booking of it left is at DHL24 by now
		found, notes = (earlier or EarlierBookings()).get(doc)

	if found:
		booking, pickup_date, adopted_notes = adopt_earlier_booking(
			provider, make_context(), found, pickup_date
		)
		notes += adopted_notes
	else:
		rate = provider.get_rate(make_context(), product)
		booking = provider.create_shipment(make_context(), rate)

	# DHL24 has the shipment now: its number is saved before anything else can fail, so that a booking that
	# fails from here on doesn't book it again
	doc.db_set(
		{
			"service_provider": provider.name,
			"carrier": booking["carrier"],
			"carrier_service": booking["carrier_service"],
			"shipment_id": booking["shipment_id"],
			"shipment_amount": booking["shipment_amount"],
			"awb_number": booking["awb_number"],
			"status": "Booked",
			# The day DHL24 has the shipment sent on
			"pickup_date": pickup_date,
			ATTEMPT_FIELD: None,
		}
	)
	for note in notes:
		doc.add_comment("Info", note)
	frappe.db.commit()  # nosemgrep: frappe-manual-commit

	# The Shipment is booked whatever fails from here on, and is told as booked
	if problem := update_delivery_notes(doc, booking):
		notes.append(problem)
	if warnings is not None:
		warnings += [{"shipment": name, "message": note} for note in notes]

	try:
		update_tracking(name)
		frappe.db.commit()  # nosemgrep: frappe-manual-commit
	except Exception:
		with suppress(Exception):
			frappe.db.rollback()
			frappe.log_error(title=f"Tracking of Shipment {name} couldn't be updated")
	return True


def adopt_earlier_booking(provider, context, found, pickup_date: str) -> tuple[dict, str, list[str]]:
	"""
	The booking of a DHL24 shipment an earlier booking of the Shipment left behind (getLabelsData's item), the
	day DHL24 has it sent on, and what the user is told of it
	"""
	product = found.service.product if found.service and found.service.product else None
	shipment_date = found.shipmentTime.shipmentDate if found.shipmentTime else None
	notes = [
		_(
			"DHL24 had this Shipment booked already, as {0}, by an earlier booking that failed before saving it. That shipment is kept instead of booking another."
		).format(found.shipmentId)
	]
	if shipment_date and str(shipment_date) != str(pickup_date):
		notes.append(
			_("DHL24 has shipment {0} sent on {1}, not on {2}.").format(
				found.shipmentId, shipment_date, pickup_date
			)
		)

	# Its price is only for the record: one DHL24 can't give now doesn't stop the shipment being kept
	total_price = None
	if product in PRODUCTS:
		try:
			total_price = provider.get_rate(context, product).get("total_price")
		except frappe.ValidationError as e:
			frappe.clear_last_message()
			notes.append(
				_("Its price is left empty, as DHL24 couldn't give it: {0}").format(strip_html(str(e)))
			)

	booking = get_booking(str(found.shipmentId), product, total_price)
	return booking, str(shipment_date or pickup_date), notes


def update_delivery_notes(doc, booking: dict) -> str | None:
	"""
	Set the parcel service of a booked Shipment's Delivery Notes. It never throws, as the Shipment is booked
	whatever happens to them: what went wrong is logged and commented on the Shipment, and returned.
	"""
	delivery_notes = [row.delivery_note for row in doc.shipment_delivery_note if row.delivery_note]
	if not delivery_notes:
		return None

	try:
		update_delivery_note(delivery_notes=delivery_notes, shipment_info=booking)
		frappe.db.commit()  # nosemgrep: frappe-manual-commit
		return None
	except Exception:
		return report_delivery_notes_failure(doc, booking, delivery_notes)


def report_delivery_notes_failure(doc, booking: dict, delivery_notes: list[str]) -> str:
	"""Log why a booked Shipment's Delivery Notes weren't updated (in the except that caught it), and comment it"""
	delivery_notes = ", ".join(sorted(set(delivery_notes)))
	try:
		frappe.db.rollback()
		log = frappe.log_error(
			title=f"Delivery Notes of Shipment {doc.name} weren't updated after booking with DHL24",
			reference_doctype="Shipment",
			reference_name=doc.name,
		)
		message = _(
			"Booked with DHL24 as {0}, but Delivery Notes {1} weren't given its parcel service: see Error Log {2}."
		).format(booking["shipment_id"], delivery_notes, log.name)
		doc.add_comment("Comment", message)
		frappe.db.commit()  # nosemgrep: frappe-manual-commit
	except Exception:
		# The database may be gone: the user is still told, by the summary
		message = _(
			"Booked with DHL24 as {0}, but Delivery Notes {1} weren't given its parcel service, and the error couldn't be logged."
		).format(booking["shipment_id"], delivery_notes)
	return message


class EarlierBookings:
	"""
	The DHL24 shipments that earlier bookings of Shipments left behind: DHL24 created them, and the booking
	stopped before their numbers were saved (the worker stopped, say). They are looked for only for a Shipment
	whose booking attempt was saved and that isn't booked, each time anew, once the Shipment is locked: a
	booking of it that another job made until then is at DHL24 by then. What getLabelsData said of a shipment is
	kept for the batch, as its reference and parcels don't change.
	"""

	def __init__(self):
		self.client = None
		self.labels_data: dict[str, object | None] = {}

	def get(self, doc) -> tuple[object | None, list[str]]:
		"""
		The DHL24 shipment (getLabelsData's item) an earlier booking of a Shipment left, if any, and what the user
		is told of others that carry its reference. Throws when DHL24 can't say, or has more than one.
		"""
		try:
			found, others = find_earlier_bookings(doc, self)
		except DHL24_ERRORS as e:
			frappe.throw(
				_("DHL24 couldn't say whether an earlier booking left it booked: {0}").format(e.message),
				title=_("DHL24"),
			)

		if len(found) > 1:
			frappe.throw(
				_(
					"DHL24 has {0} shipments that earlier bookings made for it: {1}. None is kept: delete the ones not wanted in DHL24, then book it again."
				).format(len(found), ", ".join(str(data.shipmentId) for data in found)),
				title=_("DHL24"),
			)

		notes = [
			_(
				"DHL24 shipment {0} carries this Shipment's reference, but goes elsewhere or has other parcels, so it isn't taken as this Shipment's."
			).format(data.shipmentId)
			for data in others
		]
		return (found[0] if found else None), notes

	def get_client(self):
		if not self.client:
			self.client = get_dhl24_provider(PROVIDER).get_client()
		return self.client

	def get_labels_data(self, shipment_ids: list[str]) -> list:
		"""
		getLabelsData of the shipments, leaving out those DHL24 doesn't have. A fault on one, besides that it
		doesn't exist, raises, naming it.
		"""
		missing = [shipment_id for shipment_id in shipment_ids if shipment_id not in self.labels_data]
		if missing:
			try:
				for data in self.get_client().get_labels_data(missing):
					self.labels_data[str(data.shipmentId)] = data
			except DHL24Error:
				# DHL24 faults for all of a request when one of its shipments faults: each is asked alone
				for shipment_id in missing:
					self.labels_data[shipment_id] = self.get_one(shipment_id)
			for shipment_id in missing:
				self.labels_data.setdefault(shipment_id, None)
		return [
			self.labels_data[shipment_id] for shipment_id in shipment_ids if self.labels_data[shipment_id]
		]

	def get_one(self, shipment_id: str):
		try:
			data = self.get_client().get_labels_data([shipment_id])
		except DHL24Error as e:
			if NO_SUCH_SHIPMENT in e.message:
				return None
			raise DHL24Error(f"{shipment_id}: {e.message}") from None
		return data[0] if data else None


def find_earlier_bookings(doc, earlier: EarlierBookings | None = None) -> tuple[list, list]:
	"""
	The DHL24 shipments made for a Shipment whose booking attempt was saved, and those that carry its reference
	but go elsewhere or have other parcels. A DHL24 shipment's reference is the Shipment's (booking_reference),
	which getLabelsData gives, but getMyShipments, which lists them, doesn't: getLabelsData is asked only of the
	shipments created since the attempt that no Shipment has, and that go to the Shipment's postcode.
	"""
	earlier = earlier or EarlierBookings()
	started = getdate(str(doc.get(ATTEMPT_FIELD))[:10])
	# A day earlier, in case DHL24 dates them in another time zone
	created_from = max(add_days(started, -1), getdate(add_days(today(), 1 - LOOKUP_DAYS)))
	listed = [
		item
		for item in earlier.get_client().get_my_shipments(created_from.isoformat(), today())
		if item.shipmentId and not is_deleted(item)
	]
	if not listed:
		return [], []

	known = set(
		frappe.get_all(
			"Shipment",
			filters={"shipment_id": ["in", [str(item.shipmentId) for item in listed]]},
			pluck="shipment_id",
		)
	)
	postcode = get_delivery_postcode(doc)

	def may_be_for_it(item) -> bool:
		listed_postcode = item.receiver.postalCode if item.receiver else None
		return not (listed_postcode and postcode) or postcode_digits(listed_postcode, None) == postcode

	candidates = [
		str(item.shipmentId) for item in listed if str(item.shipmentId) not in known and may_be_for_it(item)
	]
	if not candidates:
		return [], []

	references = {booking_reference(doc.name)}
	if str(doc.get(ATTEMPT_FIELD)).endswith(LEGACY_ATTEMPT):
		# Booked before the reference had the site's mark: by the Shipment's name alone
		references.add(doc.name)
	carrying = [data for data in earlier.get_labels_data(candidates) if data.reference in references]
	found = [data for data in carrying if is_for_shipment(data, doc, postcode)]
	return found, [data for data in carrying if data not in found]


def is_deleted(item) -> bool:
	"""Whether getMyShipments says a shipment is deleted or cancelled"""
	status = (item.orderStatus or "").lower()
	return any(word in status for word in DELETED_STATUSES)


def get_delivery_postcode(doc) -> str | None:
	pincode = frappe.db.get_value("Address", doc.delivery_address_name, "pincode")
	return postcode_digits(pincode, None) or None


def is_for_shipment(data, doc, postcode: str | None) -> bool:
	"""
	Whether a DHL24 shipment (getLabelsData's item) goes where a Shipment does, with its parcels: as many
	pieces, of the same weight in all. DHL24 lists a piece for each parcel a row of the Shipment counts.
	"""
	receiver_postcode = data.receiver.postalCode if data.receiver else None
	if postcode and receiver_postcode and postcode_digits(receiver_postcode, None) != postcode:
		return False

	listed = get_items(data.pieceList)
	if not listed:
		return True
	sent = pieces(get_shipment_args(doc)["parcels"], has_pallets(frappe._dict(doc=doc)))["item"]

	def totals(items, get) -> tuple[int, float]:
		count = sum(cint(get(item, "quantity")) or 1 for item in items)
		weight = sum(flt(get(item, "weight")) * (cint(get(item, "quantity")) or 1) for item in items)
		return count, flt(weight, 2)

	return totals(listed, lambda item, key: getattr(item, key, None)) == totals(sent, dict.get)


def get_courier_groups(shipments: list[str], pickup_date: str) -> tuple[list[list], list]:
	"""
	The Shipments without a courier, by the address a courier would pick them up at, and those that DHL24 has
	sent on another day than the courier's, which can't come for them
	"""
	groups, other_days = {}, []
	for name in shipments:
		doc = frappe.get_doc("Shipment", name)
		if doc.courier_booking:
			continue
		if doc.pickup_date and getdate(doc.pickup_date) != getdate(pickup_date):
			other_days.append(doc)
		else:
			groups.setdefault(doc.pickup_address_name, []).append(doc)
	return list(groups.values()), other_days


def get_shipment_args(doc) -> dict:
	"""What the Shipment form sends to erpnext_shipping about a Shipment"""
	return {
		"pickup_from_type": doc.pickup_from_type,
		"delivery_to_type": doc.delivery_to_type,
		"pickup_address_name": doc.pickup_address_name,
		"delivery_address_name": doc.delivery_address_name,
		"parcels": [
			{field: row.get(field) for field in ("length", "width", "height", "weight", "count")}
			for row in doc.shipment_parcel
		],
		"description_of_content": doc.description_of_content,
		"pickup_date": str(doc.pickup_date),
		"value_of_goods": doc.value_of_goods,
		# For a pickup from the Company, the contact is a User
		"pickup_contact_name": doc.pickup_contact_person
		if doc.pickup_from_type == "Company"
		else doc.pickup_contact_name,
		"delivery_contact_name": doc.delivery_contact_name,
	}


@frappe.whitelist(methods=["GET"])
def download_labels(shipments: list[str] | str):
	"""The labels of Shipments booked with DHL24, fetched from DHL24, in one PDF"""
	shipment_ids = []
	for name in frappe.parse_json(shipments):
		frappe.has_permission("Shipment", "read", doc=name, throw=True)
		shipment = frappe.db.get_value("Shipment", name, ["shipment_id", "service_provider"], as_dict=True)
		if not (shipment and shipment.shipment_id and get_dhl24_provider(shipment.service_provider)):
			frappe.throw(_("Shipment {0} isn't booked with DHL24.").format(name))
		shipment_ids.append(shipment.shipment_id)

	if not shipment_ids:
		frappe.throw(_("Select the Shipments to print the labels of."))

	labels = get_dhl24_provider(PROVIDER).get_label_files(shipment_ids)
	send_pdf(
		f"DHL24 labels {today()}.pdf", merge_pdfs(labels.get(shipment_id) for shipment_id in shipment_ids)
	)


@frappe.whitelist(methods=["GET"])
def download_pnp(date: str | None = None):
	"""DHL24's protocol of the shipments sent on a day (PNP), which the courier signs"""
	frappe.has_permission("Shipment", "read", throw=True)
	check_live()
	day = getdate(date or today())
	try:
		pnp = get_dhl24_provider(PROVIDER).get_client().get_pnp(day.isoformat())
	except DHL24_ERRORS as e:
		frappe.throw(e.message, title=_("DHL24"))
	send_pdf(f"DHL24 PNP {day.isoformat()}.pdf", pnp)


def merge_pdfs(pdfs) -> bytes:
	writer = PdfWriter()
	for pdf in pdfs:
		if pdf:
			writer.append(BytesIO(pdf))
	if not writer.pages:
		frappe.throw(_("DHL24 gave no labels."), title=_("DHL24"))

	content = BytesIO()
	writer.write(content)
	return content.getvalue()


def send_pdf(filename: str, content: bytes):
	"""Answer the request with a PDF, which the browser shows"""
	frappe.local.response.filename = filename
	frappe.local.response.filecontent = content
	frappe.local.response.type = "pdf"


def get_error(error: Exception, shipment: str | None = None) -> str:
	"""What went wrong, in words for the user. An error no one expected is logged."""
	frappe.clear_messages()
	if isinstance(error, (frappe.ValidationError, frappe.PermissionError, *DHL24_ERRORS)):
		return strip_html(str(error))

	title = f"DHL24 couldn't book Shipment {shipment}" if shipment else "DHL24 couldn't book a courier"
	log = frappe.log_error(title=title)
	return _("An unexpected error, logged as Error Log {0}.").format(log.name)


def get_enabled_settings():
	settings = frappe.get_cached_doc("DHL24 Settings")
	if not settings.enabled:
		frappe.throw(
			_("Enable DHL24 in {0} first.").format(get_link_to_form("DHL24 Settings", "DHL24 Settings"))
		)
	return settings
