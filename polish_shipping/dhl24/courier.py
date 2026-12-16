"""Couriers DHL24 sends for the parcels of Shipments booked with it"""

from collections.abc import Iterable
from datetime import date

import frappe
from erpnext_shipping.erpnext_shipping.shipment_defaults import get_pickup_date, is_workday
from frappe import _
from frappe.utils import formatdate, get_time, getdate, today

from polish_shipping.dhl24.provider import DHL24_ERRORS, SELF_DELIVERY, check_live, get_dhl24_provider
from polish_shipping.dhl24.request import truncate

# What DHL24 takes at most for the note to the courier
NOTE_LENGTH = 50


@frappe.whitelist(methods=["POST"])
def book_courier(
	shipments: list[str] | str,
	pickup_date: str,
	pickup_from: str | None,
	pickup_to: str | None,
	additional_info: str | None = None,
):
	"""Book one courier for Shipments booked with DHL24 that are sent from one address"""
	shipments = frappe.parse_json(shipments)
	if not shipments:
		frappe.throw(_("Select the Shipments to book a courier for."))

	docs = []
	for name in shipments:
		frappe.has_permission("Shipment", "write", doc=name, throw=True)
		docs.append(get_shipment(name))

	if len({doc.pickup_address_name for doc in docs}) > 1:
		frappe.throw(_("A courier picks parcels up at one address, and these Shipments have more than one."))

	day = check_pickup_date(pickup_date, {doc.pickup_company for doc in docs})
	time_from, time_to = check_pickup_time(pickup_from, pickup_to)
	check_live()
	return book_courier_for(docs, day, time_from, time_to, additional_info)


def book_courier_for(docs: list, day: date, time_from: str, time_to: str, note: str | None = None) -> str:
	"""
	Book one courier for Shipments booked with DHL24 that are sent from one address. The booking's number, day
	and hours are kept on the Shipments.
	"""
	provider = get_dhl24_provider(docs[0].service_provider)
	try:
		order_ids = provider.get_client().book_courier(
			day.isoformat(),
			time_from,
			time_to,
			[doc.shipment_id for doc in docs],
			truncate(note, NOTE_LENGTH) or None,
		)
	except DHL24_ERRORS as e:
		frappe.throw(e.message, title=_("DHL24"))

	if not order_ids:
		frappe.throw(_("DHL24 booked no courier, and gave no reason."), title=_("DHL24"))

	booking = ", ".join(order_ids)
	for doc in docs:
		doc.db_set(
			{"courier_booking": booking, "pickup_date": day, "pickup_from": time_from, "pickup_to": time_to}
		)
	return booking


def get_shipment(name: str):
	"""A Shipment to book a courier for"""
	doc = frappe.get_doc("Shipment", name)
	if doc.docstatus != 1 or not doc.shipment_id or not get_dhl24_provider(doc.service_provider):
		frappe.throw(_("Shipment {0} isn't booked with DHL24.").format(name))
	if doc.courier_booking:
		frappe.throw(
			_("A courier is booked for Shipment {0} already: {1}.").format(name, doc.courier_booking)
		)
	return doc


@frappe.whitelist()
def get_pickup(shipment: str) -> dict:
	"""
	The pickup day and hours the Book and Book Courier dialogs start with, from a Shipment: its own day, unless
	parcels can't be picked up on it any more, when it is the first day they can be (get_first_pickup_date). Parcels
	the shop takes to DHL itself wait for no courier, and can go today whatever the time.
	"""
	frappe.has_permission("Shipment", "read", doc=shipment, throw=True)
	doc = frappe.db.get_value(
		"Shipment",
		shipment,
		["pickup_date", "pickup_from", "pickup_to", "pickup_type", "pickup_company"],
		as_dict=True,
	)
	day = getdate(doc.pickup_date) if doc.pickup_date else None
	if doc.pickup_type == SELF_DELIVERY:
		first = getdate(today())
	else:
		first = get_first_pickup_date(doc.pickup_company)
	if first and (not day or day < first):
		day = first
	elif not first and day and day <= getdate(today()):
		# No workday in the next two weeks: the user picks one
		day = None
	return {
		"pickup_date": day.isoformat() if day else None,
		"pickup_from": format_time(doc.pickup_from) if doc.pickup_from else "09:00",
		"pickup_to": format_time(doc.pickup_to) if doc.pickup_to else "17:00",
		"pickup_type": doc.pickup_type,
	}


def get_first_pickup_date(company: str | None = None) -> date | None:
	"""
	The first day parcels sent from a Company can be picked up: today, on a workday before the cut-off of
	Shipping Settings, else the next workday, as ERPNext Shipping gives a new Shipment its pickup date
	"""
	return get_pickup_date(get_holiday_list(company))


def get_holiday_list(company: str | None) -> str | None:
	"""The Holiday List that says a Company's workdays, as ERPNext Shipping reads it"""
	return frappe.get_cached_value("Company", company, "default_holiday_list") if company else None


def check_pickup_date(pickup_date, companies: Iterable[str | None] = (None,)) -> date:
	"""
	The day parcels are sent, which can't be in the past, nor today once parcels can't be picked up today any
	more: after the cut-off of Shipping Settings, or on a day that isn't a workday of the Companies they are sent
	from (a pickup from a Customer or Supplier has no Company: Monday to Friday)
	"""
	day = check_not_past(pickup_date)
	if day == getdate(today()):
		for company in set(companies) or {None}:
			check_same_day_pickup(day, get_holiday_list(company))
	return day


def check_not_past(pickup_date) -> date:
	"""The day parcels are sent, which can't be in the past"""
	day = getdate(pickup_date)
	if day < getdate(today()):
		frappe.throw(_("The pickup date, {0}, is in the past.").format(formatdate(day)))
	return day


def check_same_day_pickup(day: date, holiday_list: str | None):
	"""Throw, saying why, when parcels can't be picked up today any more"""
	first = get_pickup_date(holiday_list)
	if first == day:
		return

	first_day = (
		_("The first day they can be is {0}.").format(formatdate(first))
		if first
		else _("There is no workday in the next two weeks.")
	)
	cutoff = frappe.get_cached_doc("Shipping Settings").same_day_pickup_until
	if not is_workday(day, holiday_list):
		reason = _("Parcels aren't picked up today, as it isn't a workday.")
	elif cutoff:
		reason = _(
			"Parcels can't be picked up today any more: Shipping Settings allow a same-day pickup only before {0}."
		).format(format_time(cutoff))
	else:
		reason = _(
			"Parcels can't be picked up on the day they are booked: Shipping Settings set no cut-off for it."
		)
	frappe.throw(f"{reason} {first_day}", title=_("Pickup Date"))


def check_pickup_time(pickup_from, pickup_to) -> tuple[str, str]:
	"""The hours a courier can come, as DHL24 takes them"""
	if not (pickup_from and pickup_to):
		frappe.throw(_("Say from when the parcels are ready, and until when the courier can come."))

	time_from, time_to = format_time(pickup_from), format_time(pickup_to)
	if time_from >= time_to:
		frappe.throw(_("The parcels should be ready before the courier's time ends."))
	return time_from, time_to


def format_time(value) -> str:
	"""A time as DHL24 takes it, such as 09:00"""
	return get_time(value).strftime("%H:%M")
