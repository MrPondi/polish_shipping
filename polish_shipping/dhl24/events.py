import frappe
from frappe import _

from polish_shipping.dhl24.client import is_live
from polish_shipping.dhl24.provider import DHL24_ERRORS, get_dhl24_provider


def delete_cancelled_shipment(doc, method=None):
	"""
	Delete the DHL24 shipment of a cancelled Shipment. It never throws: a parcel on its way can't be deleted,
	and the Shipment is cancelled all the same.

	A courier is booked for all the parcels of a day at an address, and DHL24 deletes no shipment a courier is
	booked for. So while other booked Shipments keep the Shipment's courier, the courier and the DHL24 shipment
	stay; the cancel of the last of them cancels the courier, then deletes its shipment and those of the
	Shipments cancelled before it. What DHL24 keeps, or isn't asked to delete, is commented on the Shipment with
	its number, and what DHL24 refused is logged too, so that no waybill is forgotten in DHL24.
	"""
	if not doc.shipment_id or not (provider := get_dhl24_provider(doc.service_provider)):
		return

	if not is_live():
		report_offline(doc)
		return

	booking = doc.get("courier_booking")
	if booking and (others := get_others_on_courier(doc)):
		keep_courier(doc, booking, others)
		return

	cancelled = [doc]
	try:
		client = provider.get_client()
		if booking:
			if not cancel_courier_booking(client, doc):
				return
			cancelled += get_cancelled_on_courier(doc)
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


def get_others_on_courier(doc) -> list[str]:
	"""The other Shipments booked with DHL24 that the Shipment's courier still comes for"""
	return frappe.get_all(
		"Shipment",
		filters={
			"courier_booking": doc.courier_booking,
			"docstatus": 1,
			"shipment_id": ["is", "set"],
			"name": ["!=", doc.name],
		},
		pluck="name",
		order_by="name",
	)


def get_cancelled_on_courier(doc) -> list:
	"""
	The Shipments cancelled before this one whose DHL24 shipments stayed, as the courier was kept for others: their
	courier is the Shipment's, which isn't cancelled until the last of them is
	"""
	names = frappe.get_all(
		"Shipment",
		filters={
			"courier_booking": doc.courier_booking,
			"docstatus": 2,
			"shipment_id": ["is", "set"],
			"name": ["!=", doc.name],
		},
		pluck="name",
		order_by="name",
	)
	return [frappe.get_doc("Shipment", name) for name in names]


def keep_courier(doc, booking: str, others: list[str]):
	"""Keep the courier for the other Shipments, and with it the Shipment's DHL24 shipment, saying so on it"""
	message = _(
		"DHL24 shipment {0} isn't deleted: courier booking {1} is kept for Shipments {2}, and DHL24 deletes no shipment a courier is booked for. It is deleted when the last of them is cancelled; until then, don't give its parcel to the courier."
	).format(doc.shipment_id, booking, ", ".join(others))
	doc.add_comment("Comment", message)
	frappe.msgprint(message, title=_("DHL24 Courier Kept"), indicator="orange")


def cancel_courier_booking(client, doc) -> bool:
	"""Cancel the courier booked for the Shipment, the last of its Shipments, and say whether it is cancelled"""
	booking = doc.courier_booking
	failed = [result for result in client.cancel_courier_booking(booking.split(", ")) if not result.result]
	if failed:
		reasons = ", ".join(result.error for result in failed if result.error) or _("no reason given")
		report_refused(
			doc,
			_(
				"DHL24 kept courier booking {0}: {1}. DHL24 shipment {2} isn't deleted with it: cancel the courier in DHL24, then delete the shipment."
			).format(booking, reasons, doc.shipment_id),
		)
		return False
	return True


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


def report_offline(doc):
	"""The site doesn't call DHL24: the Shipment is cancelled, and says what DHL24 still has"""
	booking = doc.get("courier_booking")
	message = (
		_(
			"DHL24 wasn't told of the cancel, as this site doesn't call DHL24: shipment {0} and courier booking {1} are still in DHL24."
		).format(doc.shipment_id, booking)
		if booking
		else _(
			"DHL24 wasn't told of the cancel, as this site doesn't call DHL24: shipment {0} is still in DHL24."
		).format(doc.shipment_id)
	)
	doc.add_comment("Comment", message)
	frappe.msgprint(message, title=_("DHL24"), indicator="orange")


def alert(message: str):
	frappe.msgprint(message, indicator="red", alert=True)
