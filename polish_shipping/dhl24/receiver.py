"""
Who a DHL24 shipment is addressed to: the name on its label, and the person, phone and email DHL24 is given.

An order shipped to someone other than its buyer, a gift say, has a recipient: woocommerce_conduit gives them a
Contact of their own, flagged `woocommerce_recipient`, at the order's shipping Address (Contact.address), with their
name and the shipping phone of the order, which may be empty. When the Shipment's delivery Address has one, the
label names the recipient, with the recipient's phone, else the buyer's, and DHL24's emails go to the buyer. A
Shipment whose Address has none is addressed as before: to the Customer's name, with its delivery Contact.
"""

import frappe
from erpnext_shipping.erpnext_shipping.utils import get_delivery_company_name

# woocommerce_conduit's Check on Contact, which the site has only with that app
RECIPIENT_FIELD = "woocommerce_recipient"

CONTACT_FIELDS = ["name", "first_name", "last_name", "company_name", "email_id", "phone", "mobile_no"]


def get_receiver_party(context) -> frappe._dict:
	"""
	Who the shipment of a ShipmentContext (or the like: doc, delivery_company_name, delivery_contact_name and
	delivery_contact) goes to: `name`, the name on the label (None for the Address's title), `contact`, as
	request.contact takes it (None for none), and `recipient`, the name of the recipient's Contact if any
	"""
	doc = context.doc
	recipient = get_recipient(doc) if doc else None
	if not recipient:
		contact = context.delivery_contact if context.delivery_contact_name else None
		return frappe._dict(name=context.delivery_company_name, contact=contact, recipient=None)

	buyer = get_contact(get_buyer_contact_name(doc, recipient.name)) or frappe._dict()
	person = " ".join(name for name in (recipient.first_name, recipient.last_name) if name)
	contact = frappe._dict(
		first_name=recipient.first_name,
		last_name=recipient.last_name,
		phone=recipient.phone or recipient.mobile_no or buyer.phone or buyer.mobile_no,
		# DHL24's notices of the parcel go to the buyer: WooCommerce has no email of the recipient
		email_id=buyer.email_id,
	)
	return frappe._dict(
		name=recipient.company_name or person or None, contact=contact, recipient=recipient.name
	)


def get_recipient(doc) -> frappe._dict | None:
	"""
	The Contact of a parcel's recipient at the Shipment's delivery Address: its delivery Contact when it is one,
	else the Customer's latest one there
	"""
	if not doc.delivery_address_name:
		return None
	names = find_recipients(doc.delivery_address_name, doc.delivery_customer)
	if not names:
		return None
	name = doc.delivery_contact_name if doc.delivery_contact_name in names else names[0]
	return get_contact(name)


def find_recipients(address: str, customer: str | None) -> list[str]:
	"""The recipients' Contacts at an Address, of the Customer if any, the latest first"""
	if not frappe.get_meta("Contact").has_field(RECIPIENT_FIELD):
		return []
	filters = [["Contact", RECIPIENT_FIELD, "=", 1], ["Contact", "address", "=", address]]
	if customer:
		filters += [
			["Dynamic Link", "link_doctype", "=", "Customer"],
			["Dynamic Link", "link_name", "=", customer],
		]
	return frappe.get_all("Contact", filters=filters, pluck="name", order_by="creation desc")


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

	party = get_receiver_party(
		frappe._dict(
			doc=doc,
			delivery_company_name=get_delivery_company_name(doc.name),
			delivery_contact_name=doc.delivery_contact_name,
			delivery_contact=get_contact(doc.delivery_contact_name),
		)
	)
	contact = party.contact or frappe._dict()
	return {
		"name": party.name or frappe.db.get_value("Address", doc.delivery_address_name, "address_title"),
		"person": " ".join(name for name in (contact.first_name, contact.last_name) if name) or None,
		"phone": contact.phone or contact.mobile_no or None,
		"email": contact.email_id or None,
		"recipient": party.recipient,
	}
