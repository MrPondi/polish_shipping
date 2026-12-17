import frappe
from frappe import _
from frappe.utils.data import get_link_to_form

from polish_shipping.dhl24.batch import find_earlier_bookings
from polish_shipping.dhl24.client import is_live
from polish_shipping.dhl24.provider import (
	ATTEMPT_FIELD,
	DHL24_ERRORS,
	LEGACY_ATTEMPT,
	PROVIDER,
	booking_reference,
	get_dhl24_provider,
)

# The tracking status of a parcel that came back to the sender
RETURNED = "Returned"


class ShipmentCourierLock:
	"""
	Shipment, as extended by this app (hooks.py, extend_doctype_class): a cancel first locks the Shipments that share
	its courier booking, so that two of them cancelled at once are cancelled one after the other, and the second
	finds the first cancelled. Frappe locks the Shipment's own row before any hook runs, so the lock is taken here,
	before that: two cancels that each held their own row and waited for the other's would deadlock.
	"""

	def _cancel(self):
		lock_courier_shipments(self.name)
		return super()._cancel()


def lock_courier_shipments(name: str):
	"""Lock the Shipments of a Shipment's courier booking, by name, which every cancel of them does first"""
	if booking := frappe.db.get_value("Shipment", name, "courier_booking"):
		frappe.db.get_values(
			"Shipment", {"courier_booking": booking}, "name", order_by="name asc", for_update=True
		)


def delete_cancelled_shipment(doc, method=None):
	"""
	Delete the DHL24 shipment of a cancelled Shipment. It never throws: a parcel on its way can't be deleted,
	and the Shipment is cancelled all the same.

	A courier is booked for all the parcels of a day at an address, and DHL24 deletes no shipment a courier is
	booked for. So while other booked Shipments keep the Shipment's courier, the courier and the DHL24 shipment
	stay; the cancel of the last of them cancels the courier, then deletes its shipment and those of the
	Shipments cancelled before it. What DHL24 keeps, or isn't asked to delete, is commented on each Shipment it
	belongs to with its number, and what DHL24 refused is logged too, so that no waybill is forgotten in DHL24.

	A Shipment that isn't booked, but whose booking with DHL24 stopped before DHL24's answer was saved, may have
	a DHL24 shipment all the same: it is looked for and deleted (delete_earlier_booking).
	"""
	if not doc.shipment_id:
		delete_earlier_booking(doc)
		return
	if not (provider := get_dhl24_provider(doc.service_provider)):
		return

	booking = doc.get("courier_booking")
	on_courier = get_courier_shipments(doc) if booking else []
	if others := [row.name for row in on_courier if row.docstatus == 1 and row.shipment_id]:
		if is_live():
			keep_courier(doc, booking, others)
		else:
			report_offline(doc, [doc], booking)
		return

	# The last on its courier: its DHL24 shipment goes with those the Shipments cancelled before it left
	cancelled = [doc] + [
		frappe.get_doc("Shipment", row.name) for row in on_courier if row.docstatus == 2 and row.shipment_id
	]
	if not is_live():
		report_offline(doc, cancelled, booking)
		return

	try:
		client = provider.get_client()
		if booking and not cancel_courier_booking(client, doc, cancelled):
			return
		delete_shipments(client, cancelled)
	except DHL24_ERRORS as e:
		for shipment in cancelled:
			report_refused(
				shipment,
				_("DHL24 shipment {0} couldn't be deleted: {1}. Delete it in DHL24.").format(
					shipment.shipment_id, e.message
				),
			)
	except Exception:
		for shipment in cancelled:
			report_refused(
				shipment,
				_(
					"DHL24 shipment {0} couldn't be deleted, for an unexpected error. Delete it in DHL24."
				).format(shipment.shipment_id),
				with_traceback=True,
			)


def delete_earlier_booking(doc):
	"""
	Delete the DHL24 shipment that an earlier booking of a cancelled Shipment, one that isn't booked, may have
	left: DHL24 created it, and the booking stopped before its answer was saved (it didn't answer in time, or
	the worker stopped). Without this, an amendment of the Shipment, which has a reference of its own, would be
	booked as a second DHL24 shipment. It never throws.

	The shipment is found as the next Book finds one to keep (batch.find_earlier_bookings): created since the
	booking started, on no Shipment of the site, carrying this Shipment's reference (its name and the site's
	mark), to its postcode with its parcels. Only such a shipment is deleted. One that carries the reference but
	goes elsewhere or has other parcels, or carries the Shipment's name alone (a booking from before the site's
	mark, which another site's Shipment of the same name could have made), is named in a comment for a person
	to check. When DHL24 can't be asked, a comment names the reference to look for in DHL24.
	"""
	# Read anew: a booking saves its attempt without changing the Shipment's modified time, so the cancelled
	# document may not have it
	if not (attempt := frappe.db.get_value("Shipment", doc.name, ATTEMPT_FIELD)):
		return
	references = get_references(doc.name, attempt)
	look_for = " {0} ".format(_("or")).join(references)

	if not is_live():
		message = _(
			"Shipment {0} was cancelled on a site that doesn't call DHL24 (integrations_live is off). An earlier booking of it stopped before saving DHL24's answer, so DHL24 may have a shipment of it: look in DHL24 for reference {1}, and delete it."
		).format(doc.name, look_for)
		doc.add_comment("Comment", message)
		frappe.msgprint(message, title=_("DHL24"), indicator="orange")
		return

	try:
		found, others = find_earlier_bookings(frappe.get_doc("Shipment", doc.name))
	except Exception as e:
		report_earlier_booking(
			doc,
			_(
				"An earlier booking of this Shipment stopped before saving DHL24's answer, and DHL24 couldn't say whether it has a shipment of it: {0}. Look in DHL24 for reference {1}, and delete it."
			).format(get_message(e), look_for),
			with_traceback=not isinstance(e, DHL24_ERRORS),
		)
		return

	# Only a shipment with the site's mark is surely this Shipment's
	own = [str(data.shipmentId) for data in found if data.reference == references[0]]
	unsure = [str(data.shipmentId) for data in found + others if str(data.shipmentId) not in own]
	if own:
		delete_earlier_shipments(doc, own)
	if unsure:
		doc.add_comment(
			"Comment",
			_(
				"DHL24 shipment {0} carries this Shipment's name as its reference, but may not be this Shipment's (it goes elsewhere, has other parcels, or has no mark of this site), so it isn't deleted. Check it in DHL24, and delete it there if it is this Shipment's."
			).format(", ".join(unsure)),
		)
	if not own and not unsure:
		doc.add_comment(
			"Info",
			_("DHL24 has no shipment that an earlier booking of this Shipment left (reference {0}).").format(
				look_for
			),
		)


def get_references(name: str, attempt: str) -> list[str]:
	"""
	The references a DHL24 shipment of a Shipment's booking attempt can carry: the Shipment's, and its name alone
	for an attempt from before the reference had the site's mark
	"""
	references = [booking_reference(name)]
	if str(attempt).endswith(LEGACY_ATTEMPT):
		references.append(name)
	return references


def delete_earlier_shipments(doc, shipment_ids: list[str]):
	"""Delete the DHL24 shipments an earlier booking of a cancelled Shipment left, saying so on it. It never throws."""
	try:
		results = get_dhl24_provider(PROVIDER).get_client().delete_shipments(shipment_ids)
	except Exception as e:
		report_earlier_booking(
			doc,
			_(
				"DHL24 shipment {0}, which an earlier booking of this Shipment left before saving DHL24's answer, couldn't be deleted: {1}. Delete it in DHL24."
			).format(", ".join(shipment_ids), get_message(e)),
			with_traceback=not isinstance(e, DHL24_ERRORS),
		)
		return

	by_id = {str(result.id): result for result in results if getattr(result, "id", None)}
	if not by_id and len(results) == len(shipment_ids):
		by_id = dict(zip(shipment_ids, results, strict=True))

	for shipment_id in shipment_ids:
		result = by_id.get(shipment_id)
		if result and result.result:
			message = _(
				"DHL24 shipment {0}, which an earlier booking of this Shipment left before saving DHL24's answer, is deleted."
			).format(shipment_id)
			doc.add_comment("Info", message)
			frappe.msgprint(message, indicator="green", alert=True)
			continue
		report_earlier_booking(
			doc,
			_(
				"DHL24 kept shipment {0}, which an earlier booking of this Shipment left before saving DHL24's answer: {1}. Delete it in DHL24."
			).format(shipment_id, (result.error if result else None) or _("no reason given")),
		)


def get_message(error: Exception) -> str:
	"""What the user is told of an error: DHL24's words, or that it was unexpected (the traceback is logged)"""
	return error.message if isinstance(error, DHL24_ERRORS) else _("an unexpected error")


def report_earlier_booking(doc, message: str, with_traceback: bool = False):
	"""What may be left in DHL24 of an earlier booking of a cancelled Shipment: logged, commented and shown"""
	log = frappe.log_error(
		title=f"DHL24 may keep a shipment of cancelled Shipment {doc.name}",
		message=None if with_traceback else message,
		reference_doctype="Shipment",
		reference_name=doc.name,
	)
	doc.add_comment("Comment", _("{0} Error Log: {1}.").format(message, log.name if log else "-"))
	alert(message)


def get_courier_shipments(doc) -> list[frappe._dict]:
	"""
	The other Shipments of the Shipment's courier booking, booked or cancelled. Read with a lock, which reads
	what other cancels committed since this one started (ShipmentCourierLock made them wait for each other).
	"""
	return frappe.db.get_values(
		"Shipment",
		{"courier_booking": doc.courier_booking, "name": ["!=", doc.name]},
		["name", "docstatus", "shipment_id"],
		as_dict=True,
		order_by="name asc",
		for_update=True,
	)


def keep_courier(doc, booking: str, others: list[str]):
	"""Keep the courier for the other Shipments, and with it the Shipment's DHL24 shipment, saying so on it"""
	message = _(
		"DHL24 shipment {0} isn't deleted: courier booking {1} is kept for Shipments {2}, and DHL24 deletes no shipment a courier is booked for. It is deleted when the last of them is cancelled; until then, don't give its parcel to the courier."
	).format(doc.shipment_id, booking, ", ".join(others))
	doc.add_comment("Comment", message)
	frappe.msgprint(message, title=_("DHL24 Courier Kept"), indicator="orange")


def cancel_courier_booking(client, doc, cancelled: list) -> bool:
	"""
	Cancel the courier booked for the Shipment, the last of its Shipments, and say whether it is cancelled. When
	DHL24 keeps it, each of the `cancelled` Shipments whose DHL24 shipment waited for it is told.
	"""
	booking = doc.courier_booking
	failed = [result for result in client.cancel_courier_booking(booking.split(", ")) if not result.result]
	if not failed:
		return True

	reasons = ", ".join(result.error for result in failed if result.error) or _("no reason given")
	for shipment in cancelled:
		report_refused(
			shipment,
			_(
				"DHL24 kept courier booking {0}: {1}, when Shipment {2}, the last on it, was cancelled. DHL24 shipment {3} isn't deleted: cancel the courier in DHL24, then delete the shipment."
			).format(booking, reasons, doc.name, shipment.shipment_id),
		)
	return False


def delete_shipments(client, docs: list):
	"""Delete the DHL24 shipments of cancelled Shipments, reporting on each one DHL24 keeps"""
	results = client.delete_shipments([doc.shipment_id for doc in docs])
	by_id = {str(result.id): result for result in results if getattr(result, "id", None)}
	deleted = []
	for idx, doc in enumerate(docs):
		# By number, or in the order asked when DHL24 gives no numbers
		result = by_id.get(doc.shipment_id)
		if not by_id and len(results) == len(docs):
			result = results[idx]
		if result and result.result:
			deleted.append(doc.shipment_id)
			continue
		reason = (result.error if result else None) or _("no reason given")
		report_refused(doc, _("DHL24 kept shipment {0}: {1}").format(doc.shipment_id, reason))

	if deleted:
		frappe.msgprint(
			_("DHL24 shipment {0} is deleted.").format(", ".join(deleted)), indicator="green", alert=True
		)


def report_refused(doc, message: str, with_traceback: bool = False):
	"""
	What DHL24 refused to cancel, or couldn't be asked to: logged (with the traceback of the error being handled,
	for one no one expected), commented on the Shipment with its waybill, and shown
	"""
	log = frappe.log_error(
		title=f"DHL24 kept the waybill of cancelled Shipment {doc.name}",
		message=None if with_traceback else message,
		reference_doctype="Shipment",
		reference_name=doc.name,
	)
	doc.add_comment(
		"Comment",
		_("{0} Waybill: {1}. Error Log: {2}.").format(message, doc.shipment_id, log.name if log else "-"),
	)
	alert(message)


def report_offline(doc, cancelled: list, booking: str | None):
	"""
	The site doesn't call DHL24: the Shipment is cancelled here only, and it and the `cancelled` Shipments whose
	DHL24 shipments waited for it to cancel their courier say what DHL24 still has
	"""
	for shipment in cancelled:
		message = (
			_(
				"Shipment {0} was cancelled on a site that doesn't call DHL24 (integrations_live is off), so DHL24 wasn't told: shipment {1} and courier booking {2} are still in DHL24."
			).format(doc.name, shipment.shipment_id, booking)
			if booking
			else _(
				"Shipment {0} was cancelled on a site that doesn't call DHL24 (integrations_live is off), so DHL24 wasn't told: shipment {1} is still in DHL24."
			).format(doc.name, shipment.shipment_id)
		)
		shipment.add_comment("Comment", message)
		if shipment is doc:
			frappe.msgprint(message, title=_("DHL24"), indicator="orange")


def alert(message: str):
	frappe.msgprint(message, indicator="red", alert=True)


def report_returned_parcel(doc, method=None):
	"""
	Say on the Sales Orders of a DHL24 Shipment's Delivery Notes that its parcel came back, when tracking first
	turns it Returned: the goods are out of stock and the order delivered, and someone has to ship it again,
	refund the customer, or book the goods back. A Delivery Note made without a Sales Order is told instead.
	ERPNext Shipping writes the status with db_set, which runs on_change, after which the daily update stops
	tracking the Shipment.
	"""
	if doc.tracking_status != RETURNED or not get_dhl24_provider(doc.service_provider):
		return
	before = doc.get_doc_before_save()
	if not before or before.tracking_status == RETURNED:
		return

	delivery_notes = sorted({row.delivery_note for row in doc.shipment_delivery_note if row.delivery_note})
	if not delivery_notes:
		return

	sales_orders = get_sales_orders(delivery_notes)
	with_order = set().union(*sales_orders.values())
	without_order = [name for name in delivery_notes if name not in with_order]
	info = f" ({doc.tracking_status_info})" if doc.tracking_status_info else ""
	shipment = get_link_to_form("Shipment", doc.name)

	for sales_order in sorted(set(sales_orders)):
		notes = ", ".join(
			get_link_to_form("Delivery Note", name) for name in sorted(sales_orders[sales_order])
		)
		add_comment(
			"Sales Order",
			sales_order,
			_(
				"The DHL24 parcel of Shipment {0}, waybill {1}, came back to the sender{2}. Ship it again, refund the customer, or book the goods back into stock with a return of Delivery Note {3}."
			).format(shipment, doc.awb_number or doc.shipment_id, info, notes),
		)
	for delivery_note in without_order:
		add_comment(
			"Delivery Note",
			delivery_note,
			_(
				"The DHL24 parcel of Shipment {0}, waybill {1}, came back to the sender{2}. Ship it again, refund the customer, or book the goods back into stock with a return of this Delivery Note."
			).format(shipment, doc.awb_number or doc.shipment_id, info),
		)


def get_sales_orders(delivery_notes: list[str]) -> dict[str, set[str]]:
	"""The Sales Orders the Delivery Notes deliver, each with the ones of them that deliver it"""
	rows = frappe.get_all(
		"Delivery Note Item",
		filters={
			"parenttype": "Delivery Note",
			"parent": ["in", delivery_notes],
			"against_sales_order": ["is", "set"],
		},
		fields=["parent", "against_sales_order"],
		distinct=True,
	)
	sales_orders = {}
	for row in rows:
		sales_orders.setdefault(row.against_sales_order, set()).add(row.parent)
	return sales_orders


def add_comment(doctype: str, name: str, text: str):
	frappe.get_doc(
		{
			"doctype": "Comment",
			"comment_type": "Comment",
			"reference_doctype": doctype,
			"reference_name": name,
			"content": text,
		}
	).insert(ignore_permissions=True)
