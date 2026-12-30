from erpnext_shipping.utils import identity as _


def get_custom_fields():
	return {
		"Shipment": [
			{
				"fieldname": "courier_booking",
				"label": _("Courier Booking"),
				"fieldtype": "Data",
				"description": _("The number of the courier booked for the parcels"),
				"read_only": 1,
				"allow_on_submit": 1,
				"no_copy": 1,
				"translatable": 0,
				"depends_on": "courier_booking",
				# The Shipments of a booking are locked by it when one is cancelled (dhl24/events.py): indexed, a
				# lock takes only theirs
				"search_index": 1,
				"insert_after": "awb_number",
				# Removed with the app
				"module": "Polish Shipping",
			},
			{
				"fieldname": "dhl24_booking_attempt",
				"label": _("DHL24 Booking Attempt"),
				"fieldtype": "Data",
				"description": _(
					"When a booking with DHL24 started, saved before DHL24 is asked to create the shipment. A Shipment that has it and isn't booked may have a DHL24 shipment all the same, which the next Book looks for."
				),
				"read_only": 1,
				"hidden": 1,
				"print_hide": 1,
				"allow_on_submit": 1,
				"no_copy": 1,
				"translatable": 0,
				"insert_after": "courier_booking",
				"module": "Polish Shipping",
			},
			{
				"fieldname": "dhl24_courier_attempt",
				"label": _("DHL24 Courier Attempt"),
				"fieldtype": "Data",
				"description": _(
					"When the booking of a courier with DHL24 started, saved before DHL24 is asked. A Shipment that has it and no courier may have one at DHL24 all the same, which a person looks for before booking another."
				),
				"read_only": 1,
				"hidden": 1,
				"print_hide": 1,
				"allow_on_submit": 1,
				"no_copy": 1,
				"translatable": 0,
				"insert_after": "dhl24_booking_attempt",
				"module": "Polish Shipping",
			},
			{
				"fieldname": "dhl24_tracking_stopped",
				"label": _("DHL24 Tracking Stopped"),
				"fieldtype": "Date",
				"description": _(
					"When the daily tracking update stopped asking DHL24 where the parcel is, 30 days after its pickup date. Update Tracking still asks."
				),
				"read_only": 1,
				"allow_on_submit": 1,
				"no_copy": 1,
				"depends_on": "dhl24_tracking_stopped",
				"insert_after": "tracking_status_info",
				"module": "Polish Shipping",
			},
		]
	}
