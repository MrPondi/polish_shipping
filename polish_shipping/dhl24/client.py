"""
The DHL24 WebAPI (https://dhl24.com.pl/pl/webapi2/doc.html), a SOAP service, through zeep. The requests are
built by `request.py`.

Frappe always calls DHL24's production, and nothing switches that: no setting, site config or flag. Its sandbox
is for live tests only (`polish_shipping/tests/live`, development/CLAUDE.md's "Live tests"): under a test the
client takes the sandbox's WSDL, and its transport refuses any request, unless a live test makes it, and then
to the sandbox only.

A site calls DHL24 at all only when its own site_config.json says `integrations_live` (1, true, yes or on), so
that a site restored or copied from another never books, deletes or tracks the other's shipments: a client can't
be made without it (is_live). common_site_config.json doesn't count: one setting there would switch on every site of
the bench, the copies among them.
"""

import base64
import json
from itertools import batched
from urllib.parse import urlparse

import frappe
from frappe import _
from frappe.utils import cint, flt
from lxml.etree import XMLSyntaxError
from requests.exceptions import RequestException
from zeep import Client, Settings
from zeep.exceptions import Fault, TransportError
from zeep.transports import Transport

PRODUCTION_WSDL = "https://dhl24.com.pl/webapi2"
# For live tests only, never for Frappe: see get_wsdl
SANDBOX_WSDL = "https://sandbox.dhl24.com.pl/webapi2"
SANDBOX_HOST = "sandbox.dhl24.com.pl"

# DHL24 takes at most 3 shipments, or labels, in one request
BATCH_SIZE = 3

# getMyShipments answers with at most 100 shipments, and takes an offset for the next ones
MY_SHIPMENTS_PAGE = 100

# The site config key, shared by the custom apps of this bench, without which a site calls no real service
LIVE_SWITCH = "integrations_live"
# The values that switch it on, as text and case aside; any other, or none, is off
LIVE_VALUES = ("1", "true", "yes", "on")

# What reaching DHL24 can fail with: no answer, an HTTP error, or an answer that isn't XML
UNREACHABLE = (RequestException, TransportError, XMLSyntaxError)

_soap_clients: dict[str, Client] = {}


class DHL24Error(Exception):
	"""What DHL24 answered instead of a result, such as that it doesn't deliver to a postcode"""

	def __init__(self, message: str):
		super().__init__(message)
		self.message = message


class DHL24UnreachableError(Exception):
	"""DHL24 didn't answer, or not with SOAP"""

	def __init__(self, error: Exception):
		self.message = _("DHL24 couldn't be reached: {0}").format(error)
		super().__init__(self.message)


class DHL24OfflineError(Exception):
	"""The site doesn't call DHL24, as its site config doesn't say `integrations_live`"""

	def __init__(self):
		self.message = _(
			"This site doesn't call DHL24, as {0} isn't set in its site config: a copy of a site mustn't book, cancel or track the shipments of the site it was copied from. Set it with: bench --site {1} set-config {0} 1"
		).format(LIVE_SWITCH, frappe.local.site)
		super().__init__(self.message)


class DHL24TestRequestError(RuntimeError):
	"""A test that would have reached DHL24 without mocking it, or a live test that would have reached production"""


class AuthData(dict):
	"""
	The authData of a request, which leaves its password out of what is printed of it. Frappe logs a traceback
	with the variables of each frame on a developer site, and only hides a dict's own keys.
	"""

	def __repr__(self):
		return repr({**self, "password": "********"})

	__str__ = __repr__


def is_live() -> bool:
	"""Whether the site calls DHL24 (and the other real services): only when its own site config says so"""
	value = get_own_site_config().get(LIVE_SWITCH)
	return value is not None and str(value).strip().lower() in LIVE_VALUES


def get_own_site_config() -> dict:
	"""
	The site's own site_config.json, without common_site_config.json, which frappe.conf merges in. A file that
	can't be read is no config, so the switch is off.
	"""
	try:
		with open(frappe.get_site_path("site_config.json")) as f:
			config = json.load(f)
	except (OSError, ValueError):
		return {}
	return config if isinstance(config, dict) else {}


def require_live():
	"""Raise DHL24OfflineError unless the site calls DHL24"""
	if not is_live():
		raise DHL24OfflineError()


def get_wsdl() -> str:
	"""
	DHL24's production, always. A test gets the sandbox's, which only a live test reaches (GuardedTransport), so
	no test ever reaches production.
	"""
	return SANDBOX_WSDL if frappe.in_test else PRODUCTION_WSDL


class GuardedTransport(Transport):
	"""
	zeep's transport, which keeps tests off DHL24: a test mocks DHL24 (with a transport of its own), and only a
	live test reaches it, and its sandbox only. Outside tests it is zeep's transport, unchanged.
	"""

	def load(self, url):
		check_test_request(url)
		return super().load(url)

	def post_xml(self, address, envelope, headers):
		check_test_request(address)
		return super().post_xml(address, envelope, headers)


def check_test_request(url: str):
	"""Refuse a request under a test, unless a live test makes it to the sandbox"""
	if not frappe.in_test:
		return
	if not frappe.flags.live_test:
		raise DHL24TestRequestError(f"Tests must not call DHL24, mock it: {url}")
	if urlparse(url).hostname != SANDBOX_HOST:
		raise DHL24TestRequestError(f"Live tests must not call DHL24's production: {url}")


def get_soap_client(wsdl: str) -> Client:
	"""
	The zeep client of a WSDL. It is kept for the life of the process, as zeep reads the WSDL with a request
	of its own, and erpnext_shipping makes a provider for every call.
	"""
	if wsdl not in _soap_clients:
		try:
			_soap_clients[wsdl] = Client(
				wsdl,
				settings=Settings(strict=False, xml_huge_tree=True),
				transport=GuardedTransport(timeout=30, operation_timeout=60),
			)
		except UNREACHABLE as e:
			raise DHL24UnreachableError(e) from None
	return _soap_clients[wsdl]


class DHL24Client:
	"""The DHL24 WebAPI, with the account of DHL24 Settings"""

	def __init__(self, settings):
		# Before the WSDL is read, which is a request to DHL24 too
		require_live()
		self.soap = get_soap_client(get_wsdl())
		self.auth = AuthData(username=settings.username, password=settings.get_password("password"))

	def call(self, operation: str, **kwargs):
		return self.send(operation, authData=self.auth, **kwargs)

	def send(self, operation: str, **kwargs):
		"""An operation of DHL24, whose request has the authData where the operation wants it"""
		require_live()
		# Raised anew without the frames of zeep and requests, whose variables hold the request, password and all
		try:
			return getattr(self.soap.service, operation)(**kwargs)
		except Fault as e:
			raise DHL24Error(e.message) from None
		except UNREACHABLE as e:
			raise DHL24UnreachableError(e) from None

	def get_price(self, shipment: dict) -> tuple[float, float]:
		"""The net price of a GetPriceRequest, and the fuel surcharge on it in percent"""
		result = self.call("getPrice", shipment=shipment)
		return flt(result.price), flt(result.fuelSurcharge)

	def create_shipments(self, shipments: list[dict]) -> list[str]:
		"""Create up to 3 shipments (ShipmentFullData), returning their numbers"""
		result = self.call("createShipments", shipments={"item": shipments})
		return [str(item.shipmentId) for item in get_items(result) if item.shipmentId]

	def get_labels(self, shipment_ids: list[str], label_type: str) -> dict[str, bytes]:
		"""The labels of shipments by number, which DHL24 gives 3 at a time"""
		labels = {}
		for batch in batched(shipment_ids, BATCH_SIZE, strict=False):
			items = [{"labelType": label_type, "shipmentId": shipment_id} for shipment_id in batch]
			for label in get_items(self.call("getLabels", itemsToPrint={"item": items})):
				labels[str(label.shipmentId)] = base64.b64decode(label.labelData)
		return labels

	def get_track_and_trace_info(self, shipment_id: str):
		"""Where a shipment has been: its events, and who received it once delivered"""
		return self.call("getTrackAndTraceInfo", shipmentId=shipment_id)

	def delete_shipments(self, shipment_ids: list[str]) -> list:
		"""
		Delete shipments that no courier is booked for, returning whether each was (id, result, error), 3 at a
		time like the shipments DHL24 creates
		"""
		results = []
		for batch in batched(shipment_ids, BATCH_SIZE, strict=False):
			results += get_items(self.call("deleteShipments", shipments={"item": list(batch)}))
		return results

	def book_courier(
		self,
		pickup_date: str,
		time_from: str,
		time_to: str,
		shipment_ids: list[str],
		additional_info: str | None = None,
	) -> list[str]:
		"""Book a courier for shipments that are sent from one address, returning the booking's numbers"""
		result = self.call(
			"bookCourier",
			pickupDate=pickup_date,
			pickupTimeFrom=time_from,
			pickupTimeTo=time_to,
			additionalInfo=additional_info,
			shipmentIdList={"item": shipment_ids},
		)
		return [str(order_id) for order_id in get_items(result)]

	def cancel_courier_booking(self, order_ids: list[str]) -> list:
		"""Cancel courier bookings, returning whether each was (id, result, error)"""
		return get_items(self.call("cancelCourierBooking", orders={"item": order_ids}))

	def get_my_shipments_count(self, created_from: str, created_to: str) -> int:
		"""How many shipments the account created in the days given"""
		return cint(self.call("getMyShipmentsCount", createdFrom=created_from, createdTo=created_to))

	def get_my_shipments(self, created_from: str, created_to: str) -> list:
		"""
		The shipments the account created in the days given, at most 90 (ShipmentBasicData: shipmentId, created,
		shipper, receiver, orderStatus). DHL24 gives them MY_SHIPMENTS_PAGE at a time, from the `offset`-th: an
		offset counts shipments, not pages, as its sandbox answers. They aren't in the order created, so one
		created as they are fetched may come twice, which is kept once.
		"""
		shipments, offset, seen = [], 0, set()
		while True:
			page = get_items(
				self.call("getMyShipments", createdFrom=created_from, createdTo=created_to, offset=offset)
			)
			offset += len(page)
			new = [item for item in page if str(item.shipmentId) not in seen]
			seen.update(str(item.shipmentId) for item in new)
			shipments += new
			if len(page) < MY_SHIPMENTS_PAGE or not new:
				return shipments

	def get_labels_data(self, shipment_ids: list[str]) -> list:
		"""
		What DHL24 keeps of shipments (ItemToLabelDataResponse), their reference among it, 3 at a time like
		their labels
		"""
		data = []
		for batch in batched(shipment_ids, BATCH_SIZE, strict=False):
			items = [{"shipmentId": shipment_id} for shipment_id in batch]
			data += get_items(self.call("getLabelsData", itemsToLabelData={"item": items}))
		return data

	def get_pnp(self, date: str, shipment_type: str = "ALL") -> bytes:
		"""
		The PNP (Potwierdzenie Nadania Przesyłek) of a day: the PDF that lists the shipments sent on it, which
		the courier signs. `shipment_type` is ALL, EX (domestic parcels), DR (domestic freight), PR or 2EUROPE.
		"""
		# getPnp is the one operation that takes the authData inside its request
		result = self.send("getPnp", pnpRequest={"authData": self.auth, "date": date, "type": shipment_type})
		return base64.b64decode(result.fileData)


def get_items(result) -> list:
	"""The items of an ArrayOf… result, which zeep gives as a list, or as an object that holds it"""
	if result is None:
		return []
	if isinstance(result, list):
		return result
	return list(getattr(result, "item", None) or [])
