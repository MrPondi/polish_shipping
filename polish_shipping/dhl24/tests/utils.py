"""What the DHL24 tests share: their settings, parties and Shipments, and a DHL24 that answers from memory"""

from contextlib import contextmanager
from io import BytesIO
from types import SimpleNamespace
from unittest.mock import MagicMock, patch

import frappe
from erpnext_shipping.erpnext_shipping import shipment_defaults
from frappe.tests import IntegrationTestCase
from frappe.utils import add_days, get_datetime, today
from pypdf import PdfWriter

from polish_shipping.dhl24 import client as dhl24_client
from polish_shipping.dhl24.client import LIVE_SWITCH, DHL24Client
from polish_shipping.dhl24.provider import ATTEMPT_FIELD, DHL24Provider, booking_reference
from polish_shipping.install import make_parcel_service

SETTINGS = {
	"enabled": 1,
	"username": "_Test DHL24",
	"account_number": "1234567",
	"product_ah": 1,
	"product_pr": 0,
	"product_09": 0,
	"product_12": 0,
	"product_dw": 0,
	"default_product": "AH",
	"label_type": "BLP",
	"payer_type": "Shipper",
	"costs_center": None,
	"comment_template": None,
}

PARCELS = [{"length": 30, "width": 20, "height": 10.5, "weight": 2, "count": 1}]


def set_settings(**values):
	"""Set DHL24 Settings without saving them, as a save asks DHL24 whether the username is right"""
	frappe.db.set_single_value("DHL24 Settings", {**SETTINGS, **values})


def live_switch(on: bool = True):
	"""The site's own config with integrations_live on or off, for a test: a patcher, which restores it"""
	return patch.object(dhl24_client, "get_own_site_config", return_value={LIVE_SWITCH: 1 if on else 0})


@contextmanager
def made_at(now: str):
	"""The clock at a moment, as the pickup date rule reads it: ERPNext Shipping's and the courier's"""
	from polish_shipping.dhl24 import courier

	moment = get_datetime(now)
	with (
		patch.object(shipment_defaults, "now_datetime", return_value=moment),
		patch.object(courier, "today", return_value=moment.date().isoformat()),
	):
		yield


def clear_settings_cache():
	frappe.clear_document_cache("DHL24 Settings", "DHL24 Settings")


def make_client(**results) -> MagicMock:
	"""A DHL24 client whose methods return `results`, and record how they were called"""
	client = MagicMock(spec=DHL24Client)
	client.get_price.return_value = (20.0, 10.0)
	client.create_shipments.return_value = ["90000000001"]
	client.get_labels.side_effect = lambda shipment_ids, label_type: {
		shipment_id: make_pdf() for shipment_id in shipment_ids
	}
	client.get_track_and_trace_info.return_value = SimpleNamespace(
		shipmentId="90000000001", receivedBy=None, events=None
	)
	client.delete_shipments.side_effect = lambda shipment_ids: [
		SimpleNamespace(id=shipment_id, result=True, error=None) for shipment_id in shipment_ids
	]
	client.book_courier.return_value = ["ORDER-1"]
	client.cancel_courier_booking.side_effect = lambda order_ids: [
		SimpleNamespace(id=order_id, result=True, error=None) for order_id in order_ids
	]
	client.get_pnp.return_value = make_pdf()
	# No shipment of earlier bookings at DHL24
	client.get_my_shipments.return_value = []
	client.get_labels_data.return_value = []
	for method, result in results.items():
		getattr(client, method).side_effect = None
		getattr(client, method).return_value = result
	return client


def make_pdf() -> bytes:
	"""A blank page, as Frappe checks a PDF that is saved"""
	writer = PdfWriter()
	writer.add_blank_page(width=100, height=100)
	pdf = BytesIO()
	writer.write(pdf)
	return pdf.getvalue()


def make_address(title: str, address_line1: str = "ul. Prosta 12/4", **values) -> str:
	# An Address is rendered by an Address Template on save, and a site the setup wizard never ran on
	# (CI's) has none: Frappe fills a blank one with its own default, and makes it the default
	if not frappe.db.exists("Address Template", "Poland") and not frappe.db.exists(
		"Address Template", {"is_default": 1}
	):
		frappe.get_doc({"doctype": "Address Template", "country": "Poland"}).insert()
	address = frappe.get_doc(
		{
			"doctype": "Address",
			"address_title": title,
			"address_type": "Shipping",
			"address_line1": address_line1,
			"city": "Warszawa",
			"pincode": "00-001",
			"country": "Poland",
			**values,
		}
	)
	return address.insert().name


def make_contact(first_name: str, phone: str = "+48 600 100 200") -> str:
	contact = frappe.get_doc(
		{
			"doctype": "Contact",
			"first_name": first_name,
			"last_name": "_Test Kowalska",
			"email_ids": [{"email_id": f"{first_name.lower()}@example.com", "is_primary": 1}],
			"phone_nos": [{"phone": phone, "is_primary_phone": 1}],
		}
	)
	return contact.insert().name


def shipment_values(**values) -> dict:
	"""What a Shipment holds for DHL24, sent from and to Customers in Warsaw"""
	return {
		"pickup_from_type": "Customer",
		"delivery_to_type": "Customer",
		"pickup_address_name": make_address("_Test DHL24 Pickup"),
		"delivery_address_name": make_address("_Test DHL24 Delivery", "Wąwozowa 2"),
		"pickup_contact_name": make_contact("Jan"),
		"delivery_contact_name": make_contact("Anna"),
		"description_of_content": "_Test robot",
		"pickup_date": add_days(today(), 1),
		"pickup_from": "09:00",
		"pickup_to": "17:00",
		"pickup_type": "Pickup",
		"value_of_goods": 1500,
		**values,
	}


def make_shipment(docstatus: int = 1, parcels: list[dict] | None = None, **values):
	"""
	A Shipment made without ERPNext's checks, which need a company and parties: only the fields DHL24 and
	erpnext_shipping read matter here. Its status is the one ERPNext gives it, unless `values` has another.
	"""
	shipment = frappe.get_doc(
		{
			"doctype": "Shipment",
			"shipment_parcel": parcels or PARCELS,
			"status": {0: "Draft", 1: "Submitted", 2: "Cancelled"}[docstatus],
			**shipment_values(**values),
		}
	)
	shipment.flags.ignore_validate = True
	shipment.flags.ignore_links = True
	shipment.flags.ignore_mandatory = True
	shipment.insert()
	if docstatus:
		shipment.db_set("docstatus", docstatus)
	return shipment


def listed(shipment_id: str, postcode: str | None, status: str = "Nowa") -> SimpleNamespace:
	"""A shipment of getMyShipments (ShipmentBasicData)"""
	return SimpleNamespace(
		shipmentId=shipment_id,
		created=today(),
		receiver=SimpleNamespace(postalCode=postcode),
		orderStatus=status,
	)


def labels_data(
	shipment_id: str,
	shipment: str,
	shipment_date: str,
	product: str = "AH",
	postcode: str = "00-001",
	weights: tuple = (2.0,),
	reference: str | None = None,
) -> SimpleNamespace:
	"""
	A shipment of getLabelsData (ItemToLabelDataResponse), made for a Shipment of this site, to make_shipment's
	address and parcel: a piece of 2 kg
	"""
	return SimpleNamespace(
		shipmentId=shipment_id,
		reference=reference or booking_reference(shipment),
		shipmentTime=SimpleNamespace(shipmentDate=shipment_date),
		service=SimpleNamespace(product=product),
		receiver=SimpleNamespace(postalCode=postcode),
		pieceList=SimpleNamespace(
			item=[SimpleNamespace(type="PACKAGE", weight=weight, quantity=1) for weight in weights]
		),
	)


def leave_attempt(shipment, day: str | None = None):
	"""What a booking that stopped before saving DHL24's answer leaves on the Shipment"""
	shipment.db_set(ATTEMPT_FIELD, f"{day or today()} 09:00:00 _earlier", update_modified=False)


class DHL24TestCase(IntegrationTestCase):
	"""Tests with DHL24 Settings set up and a DHL24 client that answers from memory, as `self.client`"""

	def setUp(self):
		super().setUp()
		self.addCleanup(clear_settings_cache)
		self.addCleanup(frappe.db.rollback)
		set_settings()
		make_parcel_service()
		# The site calls DHL24, which answers from memory: tests of a site that doesn't switch it off
		patcher = live_switch()
		patcher.start()
		self.addCleanup(patcher.stop)
		self.client = make_client()
		patcher = patch.object(DHL24Provider, "get_client", return_value=self.client)
		patcher.start()
		self.addCleanup(patcher.stop)
		# A booking commits that it started before asking DHL24 (provider.start_attempt), which would end the
		# test's transaction
		patcher = patch.object(frappe.local.db, "commit")
		self.commit = patcher.start()
		self.addCleanup(patcher.stop)
