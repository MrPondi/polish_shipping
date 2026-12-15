"""
Bookings with DHL24 that stopped before DHL24's answer was saved, before the app saved that a booking started
(provider.start_attempt), left no mark: the next Book would book their Shipments again, when DHL24 may have their
shipments already. Each Shipment that waits to be booked and was made in the last 30 days is given an attempt, so
that its next Book looks for its shipment at DHL24 first (batch.EarlierBookings), by the Shipment's name, the
reference DHL24 shipments had then. DHL24 isn't called here.
"""

import frappe
from frappe.utils import add_days, get_datetime, now_datetime

from polish_shipping.dhl24.provider import ATTEMPT_FIELD, LEGACY_ATTEMPT

DAYS = 30


def execute():
	shipments = frappe.get_all(
		"Shipment",
		filters={
			"docstatus": 1,
			# To Book in the DHL24 Shipment list
			"status": "Submitted",
			"shipment_id": ["is", "not set"],
			ATTEMPT_FIELD: ["is", "not set"],
			"creation": [">=", add_days(now_datetime(), -DAYS)],
		},
		fields=["name", "creation"],
	)
	for shipment in shipments:
		frappe.db.set_value(
			"Shipment", shipment.name, ATTEMPT_FIELD, legacy_attempt(shipment.creation), update_modified=False
		)


def legacy_attempt(creation) -> str:
	"""
	An attempt that started when the Shipment was made: DHL24 shipments made since then are looked among, as
	a booking can't have been earlier
	"""
	return f"{get_datetime(creation).replace(microsecond=0).isoformat(sep=' ')} {LEGACY_ATTEMPT}"
