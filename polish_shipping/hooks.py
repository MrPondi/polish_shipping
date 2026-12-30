app_name = "polish_shipping"
app_title = "Polish Shipping"
app_publisher = "Karol Parzonka"
app_description = "Polish shipping providers for ERPNext Shipping"
app_email = "me@pondi.dev"
app_license = "gpl-3.0"

required_apps = ["erpnext", "erpnext_shipping"]

after_install = "polish_shipping.install.after_install"
after_migrate = "polish_shipping.install.after_migrate"

doctype_js = {"Shipment": "public/js/shipment.js"}

# A Shipment's cancel locks the Shipments of its courier booking first, so that the last of them to be cancelled
# is decided under the lock (dhl24/events.py)
extend_doctype_class = {
	"Shipment": "polish_shipping.dhl24.events.ShipmentCourierLock",
}

doc_events = {
	"Shipment": {
		"on_cancel": "polish_shipping.dhl24.events.delete_cancelled_shipment",
		# A parcel tracking first finds Returned is said on its Sales Orders
		"on_change": "polish_shipping.dhl24.events.report_returned_parcel",
	},
}

# Registered with erpnext_shipping, whose Shipments get rates from and are booked with them. The name is what
# Shipment.service_provider stores, so it stays once Shipments are booked.
shipping_providers = {
	"DHL24": "polish_shipping.dhl24.provider.DHL24Provider",
}
