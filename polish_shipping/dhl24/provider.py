"""
DHL24, the WebAPI of DHL Parcel Poland (https://dhl24.com.pl), as a shipping provider of erpnext_shipping.
"""

import hashlib
import logging

import frappe
from erpnext_shipping.erpnext_shipping.providers import (
	ShippingProvider,
	get_provider,
	get_provider_paths,
)
from erpnext_shipping.erpnext_shipping.utils import get_tracking_url
from frappe import _
from frappe.utils import date_diff, flt, getdate, now_datetime, today

from polish_shipping.dhl24 import request
from polish_shipping.dhl24.client import (
	LIVE_SWITCH,
	DHL24Client,
	DHL24Error,
	DHL24OfflineError,
	DHL24UnreachableError,
	get_items,
	is_live,
)
from polish_shipping.dhl24.receiver import get_receiver_party
from polish_shipping.dhl24.request import CARRIER, CURRENCY, PRODUCTS

# What DHL24 answered instead of a result, that it didn't answer, or that the site doesn't call it, all of which the
# user is shown
DHL24_ERRORS = (DHL24Error, DHL24UnreachableError, DHL24OfflineError)

# The name the provider is registered under in hooks.py, which Shipments store as their service provider
PROVIDER = "DHL24"

# The codes of getTrackAndTraceInfo's events (ShipmentEvent.status), from DHL's list of them: "DHL24 WebAPI v2",
# WebAPI/WI-021/4 of 13.01.2021, pages 43-45 (README, "Tracking"). A shipment someone received (receivedBy) is
# delivered too, whatever its last code.
DELIVERED_CODES = {
	"DOR",  # delivered
	"DOR_LOK",  # to the agreed address
	"DOR_OTH",  # to another person
	"DOR_OWL",  # collected at a DHL terminal
	"DOR_POC",  # to a Postfiliale
	"DOR_RDZ",  # to a family member
	"DOR_SAS",  # to a neighbour
	"PPDOR",  # collected at a DHL terminal
	"SP_DOR",  # collected at a Parcelshop
}
RETURNED_CODES = {
	"ZWN",  # returned to the sender
	"ZWR",  # returned to the sender
	"ZWR_AN",  # wrongly addressed
	"ZWR_OP",  # refused by the receiver
	"ZWR_ZB",  # after two attempts and the time to collect it
	"ZWR_ZT",  # the same, after a call
}
# Codes DHL adds later to these two, as it did with the DOR_ and ZWR_ ones
DELIVERED_PREFIX, RETURNED_PREFIX = "DOR_", "ZWR_"
# DHL's list has no code that says a shipment is lost for good. One DHL adds joins this set; until then a lost or
# damaged parcel is In Progress, with DHL24's description of the event in the Shipment's tracking info. Words in a
# description aren't taken for a status: "damaged packaging, in transit" isn't a lost parcel.
LOST_CODES: set[str] = set()

# The pickup type of parcels the sender takes to DHL itself, for which no courier comes
SELF_DELIVERY = "Self delivery"

# Tracking statuses after which the daily update stops asking DHL24. Lost isn't one: a lost parcel can be found.
FINAL_STATUSES = ("Delivered", "Returned")
# The daily update stops asking DHL24 this many days after a Shipment's pickup date, and says so on it
TRACKING_DAYS = 30
# The Shipment's field that says when (custom_fields.py)
TRACKING_STOPPED_FIELD = "dhl24_tracking_stopped"

# The length of Shipment.tracking_status_info, a Data field
STATUS_INFO_LENGTH = 140

# The Shipment's field that says a booking with DHL24 started (custom_fields.py): see start_attempt
ATTEMPT_FIELD = "dhl24_booking_attempt"
# The end of an attempt a patch gave a Shipment that a booking may have left at DHL24 before attempts were saved
# (patches/mark_unfinished_dhl24_bookings.py), whose DHL24 shipment has the Shipment's name alone as its reference
LEGACY_ATTEMPT = "before-attempts"


class DHL24Provider(ShippingProvider):
	settings_doctype = "DHL24 Settings"

	def get_client(self) -> DHL24Client:
		return DHL24Client(self.get_settings())

	def get_rates(self, context):
		"""
		None: Shipments are booked with DHL24 in batches, from the DHL24 Shipment list, as an operator confirms
		them on the DHL24 site.
		"""
		return []

	def get_rate(self, context, product: str) -> dict:
		"""The rate of one product for the shipment: the net price with the fuel surcharge"""
		check_live()
		request.shipment_date(context.pickup_date)
		shipment = self.get_price_request(self.get_settings(), context)
		try:
			return get_rate(self.get_client(), shipment, product, context.value_of_goods)
		except DHL24_ERRORS as e:
			frappe.throw(e.message, title=_("DHL24"))

	def get_price_request(self, settings, context) -> dict:
		return request.price_request(
			payment=request.price_payment(settings),
			shipper=request.address(context.pickup_address, get_pickup_name(context)),
			receiver=request.receiver(
				request.address(context.delivery_address, get_receiver_party(context).name)
			),
			pieces=request.pieces(context.parcels, has_pallets(context)),
		)

	def create_shipment(self, context, service):
		doc = context.doc
		if doc and doc.shipment_id:
			frappe.throw(_("Shipment {0} is booked already, as {1}.").format(doc.name, doc.shipment_id))
		# Before the attempt is saved: a site that doesn't call DHL24 doesn't start one
		check_live()

		settings = self.get_settings()
		# The service is what the browser sent back, so the product is one to check
		product = service.get("service_id")
		if product not in settings.get_products():
			frappe.throw(_("{0} isn't one of the services of DHL24 Settings.").format(product))

		shipment = request.shipment(
			shipper=self.get_shipper(context),
			receiver=self.get_receiver(context),
			pieces=request.pieces(context.parcels, has_pallets(context)),
			payment=request.payment(settings),
			service=request.service(product, context.value_of_goods),
			shipment_date=request.shipment_date(context.pickup_date),
			content=request.content(context.description_of_content),
			comment=render_comment(settings, doc),
			reference=booking_reference(context.shipment) if context.shipment else None,
		)

		attempt = start_attempt(context) if doc else None
		try:
			shipment_ids = self.get_client().create_shipments([shipment])
		except DHL24Error as e:
			# DHL24 refused it, so it created nothing
			end_attempt(doc, attempt)
			frappe.throw(e.message, title=_("DHL24"))
		except DHL24UnreachableError as e:
			# DHL24 may have created it without its answer coming back: the attempt is kept, for the next Book
			frappe.throw(
				_("{0} DHL24 may have booked it all the same: the next Book with DHL24 looks for it.").format(
					e.message
				),
				title=_("DHL24"),
			)

		if not shipment_ids:
			end_attempt(doc, attempt)
			frappe.throw(_("DHL24 created no shipment, and gave no reason."), title=_("DHL24"))

		return get_booking(shipment_ids[0], product, service.get("total_price"))

	def get_shipper(self, context) -> dict:
		address = request.address(context.pickup_address, get_pickup_name(context))
		contact = context.pickup_contact if context.pickup_contact_name else None
		return {**address, **request.contact(contact, context.pickup_address)}

	def get_receiver(self, context) -> dict:
		"""The receiver: a gift's recipient when the delivery Address has one, else the Shipment's delivery party"""
		party = get_receiver_party(context)
		address = request.address(context.delivery_address, party.name)
		return request.receiver({**address, **request.contact(party.contact, context.delivery_address)})

	def get_labels(self, shipment):
		return list(self.get_label_files([shipment.shipment_id]).values())

	def get_label_files(self, shipment_ids: list[str]) -> dict[str, bytes]:
		"""The labels of DHL24 shipments by number, of the type DHL24 Settings has"""
		check_live()
		try:
			return self.get_client().get_labels(shipment_ids, self.get_settings().label_type or "BLP")
		except DHL24_ERRORS as e:
			frappe.throw(e.message, title=_("DHL24"))

	def get_tracking_data(self, shipment):
		"""
		Where the shipment is, from DHL24. A person's Update Tracking always asks DHL24; the daily update (no
		request) doesn't once the Shipment is delivered or returned, or TRACKING_DAYS after its pickup date, nor
		when the site doesn't call DHL24, and then writes nothing.
		"""
		by_person = is_person_request()
		if not by_person and tracking_stopped(shipment):
			return None
		if not is_live():
			if by_person:
				check_live()
			log_offline_skip("tracking")
			return None

		try:
			info = self.get_client().get_track_and_trace_info(shipment.shipment_id)
		except DHL24_ERRORS as e:
			frappe.throw(e.message, title=_("DHL24"))

		tracking = {
			"awb_number": shipment.shipment_id,
			"tracking_url": get_tracking_url(CARRIER, shipment.shipment_id),
		}
		events = sorted(get_items(info.events), key=lambda event: event.timestamp or "")
		if events or info.receivedBy:
			tracking.update(get_status(events[-1] if events else None, info.receivedBy))
		return tracking


def get_dhl24_provider(service_provider: str | None) -> DHL24Provider | None:
	"""The provider of a Shipment when it is DHL24, under whichever name an app registered it"""
	if not service_provider or service_provider not in get_provider_paths():
		return None
	provider = get_provider(service_provider)
	return provider if isinstance(provider, DHL24Provider) else None


def is_person_request() -> bool:
	"""Whether a person's request runs this, rather than a background or scheduled job"""
	return bool(getattr(frappe.local, "request", None))


def check_live():
	"""Tell a person, by throwing, that the site doesn't call DHL24"""
	if not is_live():
		frappe.throw(DHL24OfflineError().message, title=_("DHL24"))


def log_offline_skip(what: str):
	"""
	Say in the app's log, once per job and what it skipped, that a job skipped DHL24 as the site doesn't call it: a
	warning, which the log keeps whatever level the site logs at
	"""
	skipped = frappe.flags.setdefault("dhl24_offline_skipped", set())
	if what in skipped:
		return
	skipped.add(what)
	logger = frappe.logger("polish_shipping")
	if not logger.isEnabledFor(logging.WARNING):
		logger.setLevel(logging.WARNING)
	logger.warning(f"{LIVE_SWITCH} is off on this site, so it doesn't call DHL24: skipped {what}")


def tracking_stopped(shipment) -> bool:
	"""
	Whether the daily update leaves a Shipment's tracking as it is: it is delivered or returned, or its pickup
	date is TRACKING_DAYS ago, which the Shipment is marked with the first time
	"""
	if shipment.tracking_status in FINAL_STATUSES or shipment.get(TRACKING_STOPPED_FIELD):
		return True
	sent = shipment.pickup_date or shipment.creation
	if not sent or date_diff(today(), getdate(sent)) <= TRACKING_DAYS:
		return False
	shipment.db_set(TRACKING_STOPPED_FIELD, today(), update_modified=False)
	return True


def booking_reference(shipment: str) -> str:
	"""
	The reference of a Shipment's DHL24 shipment, by which a booking that stopped before saving it finds it: the
	Shipment's name and a mark of the site's database. Another site on the same DHL24 account, or a copy of this
	site restored from a backup, has Shipments of the same names, and a database of its own.
	"""
	return f"{shipment}/{get_site_mark()}"


def get_site_mark() -> str:
	"""Six characters that tell this site's database from another's, the name of which isn't printed on waybills"""
	database = frappe.conf.db_name or frappe.local.site
	return hashlib.sha256(database.encode()).hexdigest()[:6]


def start_attempt(context) -> str:
	"""
	Save that a booking of the Shipment with DHL24 starts, before DHL24 is asked to create its shipment: when
	the booking stops before DHL24's answer is saved (the worker stopped, say), the next one knows to look for
	it at DHL24. The attempt is committed, and the Shipment locked again until DHL24's answer is saved, so that a
	second booking of it waits; one that started meanwhile ends this one. An attempt that an earlier booking
	left is looked for at DHL24 first (batch.EarlierBookings), and the caller says so with
	`context.checked_attempt`: without it, the Shipment isn't booked.
	"""
	name = context.shipment
	shipment = get_attempt_state(name)
	if shipment.shipment_id:
		frappe.throw(_("Shipment {0} is booked already, as {1}.").format(name, shipment.shipment_id))
	if shipment.attempt and shipment.attempt != getattr(context, "checked_attempt", None):
		frappe.throw(
			_(
				"An earlier booking of Shipment {0} stopped before saving what DHL24 answered, so DHL24 may have it already. Book it from the DHL24 Shipment list, which looks for it there."
			).format(name),
			title=_("DHL24"),
		)

	attempt = f"{now_datetime().isoformat(sep=' ')} {frappe.generate_hash(length=8)}"
	frappe.db.set_value("Shipment", name, ATTEMPT_FIELD, attempt, update_modified=False)
	frappe.db.commit()  # nosemgrep: frappe-manual-commit

	# The commit let go of the Shipment: it is locked again, and checked for what changed meanwhile
	shipment = get_attempt_state(name)
	if shipment.attempt != attempt or shipment.shipment_id or shipment.docstatus != 1:
		frappe.throw(
			_(
				"Shipment {0} was booked or cancelled by someone else as this booking started. It isn't booked again here."
			).format(name),
			title=_("DHL24"),
		)
	return attempt


def end_attempt(doc, attempt: str | None):
	"""Clear an attempt that DHL24 answered without creating a shipment, unless another booking started since"""
	if not (doc and attempt):
		return
	if frappe.db.get_value("Shipment", doc.name, ATTEMPT_FIELD) == attempt:
		frappe.db.set_value("Shipment", doc.name, ATTEMPT_FIELD, None, update_modified=False)
		frappe.db.commit()  # nosemgrep: frappe-manual-commit


def get_attempt_state(name: str) -> frappe._dict:
	"""What says whether a Shipment can be booked, read with a lock on it"""
	return frappe.db.get_value(
		"Shipment",
		name,
		["docstatus", "shipment_id", f"{ATTEMPT_FIELD} as attempt"],
		as_dict=True,
		for_update=True,
	) or frappe.throw(_("Shipment {0} doesn't exist.").format(name))


def get_booking(shipment_id: str, product: str, total_price: float | None) -> dict:
	"""What erpnext_shipping keeps of a DHL24 shipment on its Shipment, as a provider's create_shipment returns it"""
	return {
		"shipment_id": shipment_id,
		# The shipment number is the number of its waybill
		"awb_number": shipment_id,
		"carrier": CARRIER,
		"carrier_service": PRODUCTS.get(product, product),
		"shipment_amount": flt(total_price),
	}


def get_rate(client, shipment: dict, product: str, value_of_goods: float) -> dict:
	"""The service rate of a product for a GetPriceRequest: the net price with the fuel surcharge"""
	price, fuel_surcharge = client.get_price(
		{**shipment, "service": request.service(product, value_of_goods)}
	)
	return {
		"carrier": CARRIER,
		"service_name": PRODUCTS[product],
		"total_price": flt(price * (1 + fuel_surcharge / 100), 2),
		"currency": CURRENCY,
		"service_id": product,
	}


def get_status(event, received_by: str | None) -> dict:
	"""The tracking status of a shipment, from its latest event"""
	info = (event.description if event else None) or ""
	status = get_tracking_status(event.status if event else None, received_by)

	if received_by:
		info = (
			_("{0}, received by {1}").format(info, received_by)
			if info
			else _("Received by {0}").format(received_by)
		)
	return {"tracking_status": status, "tracking_status_info": info[:STATUS_INFO_LENGTH]}


def get_tracking_status(code: str | None, received_by: str | None = None) -> str:
	"""The Shipment's tracking status of a DHL24 event's code"""
	code = (code or "").strip().upper()
	if received_by or code in DELIVERED_CODES or code.startswith(DELIVERED_PREFIX):
		return "Delivered"
	if code in RETURNED_CODES or code.startswith(RETURNED_PREFIX):
		return "Returned"
	if code in LOST_CODES:
		return "Lost"
	return "In Progress"


def get_pickup_name(context) -> str | None:
	"""The name of the Company, Customer or Supplier the parcels are sent from"""
	doc = context.doc
	if not doc:
		return None

	party_type = doc.pickup_from_type
	party = doc.get(f"pickup_{party_type.lower()}") if party_type else None
	if not party:
		return None

	name_field = {"Company": "company_name", "Customer": "customer_name", "Supplier": "supplier_name"}
	return frappe.db.get_value(party_type, party, name_field[party_type]) or party


def has_pallets(context) -> bool:
	return bool(context.doc and context.doc.pallets == "Yes")


def render_comment(settings, doc) -> str | None:
	"""The comment printed on the waybill, from the template of DHL24 Settings"""
	if not (settings.comment_template and doc):
		return None
	# Only a System Manager can change the template, and Frappe renders it in a sandbox
	return frappe.render_template(  # nosemgrep: frappe-ssti
		settings.comment_template, {"doc": doc, "sales_orders": get_sales_orders(doc)}
	).strip()


def get_sales_orders(doc) -> list:
	"""The Sales Orders of a Shipment's Delivery Notes"""
	delivery_notes = [row.delivery_note for row in doc.shipment_delivery_note if row.delivery_note]
	if not delivery_notes:
		return []

	names = frappe.get_all(
		"Delivery Note Item",
		filters={"parent": ["in", delivery_notes], "against_sales_order": ["is", "set"]},
		pluck="against_sales_order",
		distinct=True,
		order_by="against_sales_order",
	)
	return [frappe.get_doc("Sales Order", name) for name in names]
