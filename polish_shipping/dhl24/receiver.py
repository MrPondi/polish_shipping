"""
Who a DHL24 shipment is addressed to: the name on its label, and the person, phone and email DHL24 is given.

An order shipped to someone other than its buyer, a gift say, has a recipient: woocommerce_conduit gives them a
Contact of their own, with their name and the shipping phone of the order (which may be empty), and links it to
that order's Sales Order, and so its Delivery Note, as `woocommerce_recipient_contact`. When the Shipment's Delivery
Notes name a recipient, the label names them, with their phone if DHL24 takes it, else the buyer's, and DHL24's
emails go to the buyer. A Shipment whose orders name none is addressed as before: to the Customer's name, with its
delivery Contact.
"""

import frappe
from erpnext_shipping.erpnext_shipping.utils import get_country_code, get_delivery_company_name
from frappe import _

from polish_shipping.utils.address import phone_digits

# woocommerce_conduit's Link to the recipient's Contact, on Sales Order and Delivery Note, which a site has only
# with that app. A Delivery Note made before it had the field is read through its Sales Orders.
RECIPIENT_FIELD = "woocommerce_recipient_contact"

CONTACT_FIELDS = ["name", "first_name", "last_name", "company_name", "email_id", "phone", "mobile_no"]


class RecipientConflictError(frappe.ValidationError):
	"""The Delivery Notes of a Shipment are for different people"""


def get_receiver_party(context) -> frappe._dict:
	"""
	Who the shipment of a ShipmentContext (or the like: doc, delivery_address, delivery_company_name,
	delivery_contact_name and delivery_contact) goes to:

	- `name`: the name on the label (None for the Address's title)
	- `contact`: as request.contact takes it (None for none)
	- `recipient`: the name of the recipient's Contact, if any
	- `phone_from`: "recipient" or "buyer", whose phone is sent for a recipient; `recipient_phone`: the recipient's
	  phone DHL24 wouldn't take, if that is why it is the buyer's

	Throws RecipientConflictError when the Delivery Notes name different recipients.
	"""
	doc = context.doc
	recipient = get_recipient(doc) if doc else None
	if not recipient:
		contact = context.delivery_contact if context.delivery_contact_name else None
		return frappe._dict(name=context.delivery_company_name, contact=contact, recipient=None)

	country_code = context.delivery_address.country_code if context.delivery_address else None
	buyer = get_contact(get_buyer_contact_name(doc, recipient.name)) or frappe._dict()
	recipient_phone = recipient.phone or recipient.mobile_no
	phone, phone_from, refused_phone = recipient_phone, "recipient", None
	if not is_valid_phone(recipient_phone, country_code):
		phone, phone_from = buyer.phone or buyer.mobile_no, "buyer"
		refused_phone = recipient_phone

	person = " ".join(name for name in (recipient.first_name, recipient.last_name) if name)
	contact = frappe._dict(
		first_name=recipient.first_name,
		last_name=recipient.last_name,
		phone=phone,
		# DHL24's notices of the parcel go to the buyer: WooCommerce has no email of the recipient
		email_id=buyer.email_id,
	)
	return frappe._dict(
		name=recipient.company_name or person or None,
		contact=contact,
		recipient=recipient.name,
		phone_from=phone_from,
		recipient_phone=refused_phone,
	)


def is_valid_phone(phone: str | None, country_code: str | None) -> bool:
	"""Whether DHL24 takes a phone number for an address of a country: a Polish one has 9 digits"""
	try:
		return bool(phone_digits(phone, country_code))
	except ValueError:
		return False


def get_recipient(doc) -> frappe._dict | None:
	"""The Contact of the parcel's recipient that the Shipment's orders name, if they name one"""
	recipients = get_order_recipients(doc)
	if not recipients:
		return None
	if len(recipients) > 1:
		names = [name or _("the buyer") for name in recipients]
		frappe.throw(
			_(
				"The Delivery Notes of Shipment {0} are for different people: {1}. Ship each person's in a Shipment of its own."
			).format(doc.name, ", ".join(names)),
			RecipientConflictError,
			title=_("DHL24"),
		)
	return get_contact(recipients[0])


def get_order_recipients(doc) -> list[str | None]:
	"""
	Whom the Shipment's Delivery Notes are for: an empty list when none names a recipient, else each one's
	recipient (None for the buyer), once each
	"""
	delivery_notes = sorted({row.delivery_note for row in doc.shipment_delivery_note if row.delivery_note})
	if not delivery_notes:
		return []

	on_delivery_notes = {}
	if has_recipient_field("Delivery Note"):
		on_delivery_notes = dict(
			frappe.get_all(
				"Delivery Note",
				filters={"name": ["in", delivery_notes]},
				fields=["name", RECIPIENT_FIELD],
				as_list=True,
			)
		)
	on_sales_orders = get_sales_order_recipients(delivery_notes)

	recipients = []
	for delivery_note in delivery_notes:
		names = {on_delivery_notes.get(delivery_note)} - {None, ""} or on_sales_orders.get(
			delivery_note, set()
		)
		recipients += sorted(names) or [None]
	recipients = list(dict.fromkeys(recipients))
	return [] if recipients == [None] else recipients


def get_sales_order_recipients(delivery_notes: list[str]) -> dict[str, set[str]]:
	"""The recipients of the Sales Orders of Delivery Notes, by Delivery Note"""
	if not has_recipient_field("Sales Order"):
		return {}
	rows = frappe.get_all(
		"Delivery Note Item",
		filters={"parent": ["in", delivery_notes], "against_sales_order": ["is", "set"]},
		fields=["parent", "against_sales_order"],
		distinct=True,
	)
	if not rows:
		return {}
	recipients = dict(
		frappe.get_all(
			"Sales Order",
			filters={"name": ["in", list({row.against_sales_order for row in rows})]},
			fields=["name", RECIPIENT_FIELD],
			as_list=True,
		)
	)
	by_delivery_note = {}
	for row in rows:
		if recipient := recipients.get(row.against_sales_order):
			by_delivery_note.setdefault(row.parent, set()).add(recipient)
	return by_delivery_note


def has_recipient_field(doctype: str) -> bool:
	return bool(frappe.get_meta(doctype).has_field(RECIPIENT_FIELD))


def get_buyer_contact_name(doc, recipient: str) -> str | None:
	"""The Contact of the buyer: the Shipment's delivery Contact, or the Customer's primary one when that is the recipient"""
	if doc.delivery_contact_name and doc.delivery_contact_name != recipient:
		return doc.delivery_contact_name
	if doc.delivery_customer:
		primary = frappe.db.get_value("Customer", doc.delivery_customer, "customer_primary_contact")
		if primary and primary != recipient:
			return primary
	return None


def get_contact(name: str | None) -> frappe._dict | None:
	if not name:
		return None
	return frappe.db.get_value("Contact", name, CONTACT_FIELDS, as_dict=True)


@frappe.whitelist(methods=["GET"])
def get_receiver_preview(shipment: str) -> dict | None:
	"""
	The name, person, phone and email a Shipment not yet booked would be sent to DHL24 with, for its form. None when
	it is booked, or DHL24 isn't enabled.
	"""
	frappe.has_permission("Shipment", "read", doc=shipment, throw=True)
	if not frappe.db.get_single_value("DHL24 Settings", "enabled"):
		return None
	doc = frappe.get_doc("Shipment", shipment)
	if doc.shipment_id or not doc.delivery_address_name:
		return None

	address = frappe.db.get_value(
		"Address", doc.delivery_address_name, ["address_title", "country"], as_dict=True
	)
	try:
		party = get_receiver_party(
			frappe._dict(
				doc=doc,
				delivery_address=frappe._dict(
					country_code=get_country_code(address.country) if address and address.country else None
				),
				delivery_company_name=get_delivery_company_name(doc.name),
				delivery_contact_name=doc.delivery_contact_name,
				delivery_contact=get_contact(doc.delivery_contact_name),
			)
		)
	except RecipientConflictError as e:
		frappe.clear_last_message()
		return {"error": str(e)}

	contact = party.contact or frappe._dict()
	return {
		"name": party.name or (address.address_title if address else None),
		"person": " ".join(name for name in (contact.first_name, contact.last_name) if name) or None,
		"phone": contact.phone or contact.mobile_no or None,
		"phone_from": party.phone_from,
		"recipient_phone": party.recipient_phone,
		"email": contact.email_id or None,
		"recipient": party.recipient,
	}
