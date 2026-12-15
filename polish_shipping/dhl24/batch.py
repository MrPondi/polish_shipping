"""
Booking Shipments with DHL24 in batches from the DHL24 Shipment list, as an operator confirms them on the DHL24
site, and printing their labels and DHL24's protocol of the day in one PDF each
"""

from io import BytesIO

import frappe
from erpnext_shipping.erpnext_shipping.providers import ShipmentContext
from erpnext_shipping.erpnext_shipping.shipping import update_delivery_note, update_tracking
from frappe import _
from frappe.utils import add_days, cint, getdate, strip_html, today
from frappe.utils.data import get_link_to_form
from pypdf import PdfWriter

from polish_shipping.dhl24.courier import book_courier_for, check_pickup_date, check_pickup_time
from polish_shipping.dhl24.provider import DHL24_ERRORS, PROVIDER, get_booking, get_dhl24_provider
from polish_shipping.dhl24.request import PRODUCTS
from polish_shipping.utils.address import postcode_digits

# The realtime event the booking job ends with, which the DHL24 Shipment list waits for
BOOKING_DONE = "dhl24_booking_done"

# getMyShipments lists the shipments created in at most 90 days
LOOKUP_DAYS = 90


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

	if product not in get_enabled_settings().get_products():
		frappe.throw(_("{0} isn't one of the services of DHL24 Settings.").format(product))

	day = check_pickup_date(pickup_date)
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
	earlier = EarlierBookings(shipments)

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
		for docs in get_courier_groups(summary["labels"]):
			names = [doc.name for doc in docs]
			try:
				booking = book_courier_for(
					docs, getdate(pickup_date), courier["from"], courier["to"], courier.get("note")
				)
				frappe.db.commit()
				summary["couriers"].append({"booking": booking, "shipments": names})
			except Exception as e:
				frappe.db.rollback()
				summary["courier_errors"].append({"shipments": names, "error": get_error(e)})

	# Committed before BOOKING_DONE, on which the list reloads
	frappe.db.commit()  # nosemgrep: frappe-manual-commit
	frappe.publish_progress(100, title=_("DHL24"))
	frappe.publish_realtime(BOOKING_DONE, summary, user=frappe.session.user)


def book_shipment(
	name: str,
	product: str,
	pickup_date: str,
	earlier: "EarlierBookings | None" = None,
	warnings: list | None = None,
) -> bool:
	"""
	Book a Shipment with a DHL24 product, to be sent on a day. Returns False when it was booked with DHL24
	already, and throws when it can't be booked. A DHL24 shipment an earlier booking of it left behind
	(`earlier`) is taken instead of booking another. What the user should know of a booking that went through
	is added to `warnings`.
	"""
	doc = frappe.get_doc("Shipment", name, for_update=True)
	if doc.docstatus != 1:
		frappe.throw(_("It isn't submitted."))
	if doc.shipment_id:
		if get_dhl24_provider(doc.service_provider):
			return False
		frappe.throw(_("It is booked with {0}.").format(doc.service_provider))

	provider = get_dhl24_provider(PROVIDER)
	args = {**get_shipment_args(doc), "pickup_date": pickup_date}

	def make_context():
		# Each call gets a context of its own, as a provider may change it
		return ShipmentContext(**args, shipment=name)

	notes = []
	found = earlier.get(name) if earlier else None
	if found:
		booking, pickup_date, notes = adopt_earlier_booking(provider, make_context(), found, pickup_date)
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
		}
	)
	for note in notes:
		doc.add_comment("Info", note)
	frappe.db.commit()  # nosemgrep: frappe-manual-commit

	if problem := update_delivery_notes(doc, booking):
		notes.append(problem)
	if warnings is not None:
		warnings += [{"shipment": name, "message": note} for note in notes]

	try:
		update_tracking(name)
		frappe.db.commit()
	except Exception:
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
	rate = provider.get_rate(context, product) if product in PRODUCTS else {}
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
	booking = get_booking(str(found.shipmentId), product, rate.get("total_price"))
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
		frappe.db.rollback()
		log = frappe.log_error(
			title=f"Delivery Notes of Shipment {doc.name} weren't updated after booking with DHL24",
			reference_doctype="Shipment",
			reference_name=doc.name,
		)
		message = _(
			"Booked with DHL24 as {0}, but Delivery Notes {1} weren't given its parcel service: see Error Log {2}."
		).format(booking["shipment_id"], ", ".join(sorted(set(delivery_notes))), log.name)
		doc.add_comment("Comment", message)
		frappe.db.commit()  # nosemgrep: frappe-manual-commit
		return message


class EarlierBookings:
	"""
	The DHL24 shipments that earlier bookings of Shipments left behind: DHL24 created them, and the booking
	failed before their numbers were saved (the worker stopped, say). DHL24 is asked once, for all the
	Shipments of a batch, when the first of them is about to be booked.
	"""

	def __init__(self, shipments: list[str]):
		self.shipments = shipments
		self.found: dict | None = None
		self.error: str | None = None

	def get(self, name: str):
		"""The DHL24 shipment (getLabelsData's item) an earlier booking of a Shipment left, if any"""
		if self.found is None and self.error is None:
			try:
				self.found = find_earlier_bookings(self.shipments)
			except DHL24_ERRORS as e:
				self.error = e.message
		if self.error:
			frappe.throw(
				_("DHL24 couldn't say whether an earlier booking left it booked: {0}").format(self.error),
				title=_("DHL24"),
			)
		return self.found.get(name)


def find_earlier_bookings(names: list[str]) -> dict:
	"""
	The DHL24 shipments of Shipments that aren't booked, by the Shipment they are for. A DHL24 shipment's
	reference is the name of its Shipment, which getLabelsData gives, but getMyShipments, which lists them,
	doesn't: getLabelsData is asked only of the shipments created since the oldest of these Shipments that no
	Shipment has, and that go to one of their postcodes.
	"""
	to_book = frappe.get_all(
		"Shipment",
		filters={"name": ["in", names], "docstatus": 1, "shipment_id": ["is", "not set"]},
		fields=["name", "creation", "delivery_address_name"],
	)
	if not to_book:
		return {}

	oldest = min(getdate(row.creation) for row in to_book)
	created_from = max(oldest, getdate(add_days(today(), 1 - LOOKUP_DAYS)))
	client = get_dhl24_provider(PROVIDER).get_client()
	listed = [item for item in client.get_my_shipments(created_from.isoformat(), today()) if item.shipmentId]
	if not listed:
		return {}

	known = set(
		frappe.get_all(
			"Shipment",
			filters={"shipment_id": ["in", [str(item.shipmentId) for item in listed]]},
			pluck="shipment_id",
		)
	)
	addresses = [row.delivery_address_name for row in to_book if row.delivery_address_name]
	postcodes = {
		postcode_digits(pincode, None)
		for pincode in frappe.get_all("Address", filters={"name": ["in", addresses]}, pluck="pincode")
	}

	def may_be_for_one(item) -> bool:
		postcode = item.receiver.postalCode if item.receiver else None
		return not postcode or postcode_digits(postcode, None) in postcodes

	candidates = [
		str(item.shipmentId) for item in listed if str(item.shipmentId) not in known and may_be_for_one(item)
	]
	if not candidates:
		return {}

	names = {row.name for row in to_book}
	return {data.reference: data for data in client.get_labels_data(candidates) if data.reference in names}


def get_courier_groups(shipments: list[str]) -> list[list]:
	"""The Shipments without a courier, by the address a courier would pick them up at"""
	groups = {}
	for name in shipments:
		doc = frappe.get_doc("Shipment", name)
		if not doc.courier_booking:
			groups.setdefault(doc.pickup_address_name, []).append(doc)
	return list(groups.values())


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
