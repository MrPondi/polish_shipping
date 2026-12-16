### Polish Shipping

Polish shipping providers for [ERPNext Shipping](https://github.com/frappe/erpnext-shipping). Shipments are booked with them and print their labels next to the providers of ERPNext Shipping.

Providers:

- **DHL24**, the WebAPI of DHL Parcel Poland, for parcels within Poland

The providers plug into the `shipping_providers` hook of ERPNext Shipping. Until that hook is in [frappe/erpnext-shipping](https://github.com/frappe/erpnext-shipping), it is in the fork at [MrPondi/erpnext-shipping](https://github.com/MrPondi/erpnext-shipping).

### Installation

You can install this app using the [bench](https://github.com/frappe/bench) CLI:

```bash
cd $PATH_TO_YOUR_BENCH
bench get-app erpnext --branch version-16
bench get-app https://github.com/MrPondi/erpnext-shipping --branch develop
bench get-app $URL_OF_THIS_REPO --branch version-16
bench install-app polish_shipping
```

Installing the app installs ERPNext Shipping with it.

### DHL24

#### Setup

1. Ask DHL for WebAPI access, through the contact form on [dhl24.com.pl](https://dhl24.com.pl/pl/pomoc-techniczna/bledy.html#contact) with the category "WebAPI - uzyskanie dostępu". DHL gives you a username (the WebAPI key) and a password, and your account has a SAP number, the customer number DHL bills.
2. Let the site call DHL24: `bench --site <site> set-config integrations_live 1`, in the site's own `site_config.json`. Without it the site calls no real service (see "A site that doesn't call DHL24" below).
3. Open **DHL24 Settings**, enter the username, password and SAP Number, and tick **Enabled**. Saving checks the username and password with DHL24. The app always books with DHL24's production: its sandbox is used only by the live tests (see Tests below), and no setting switches to it.
4. Pick the services Shipments can be booked with: Domestic (AH), Premium, Domestic 09 and 12, and Evening Delivery.

The other settings:

- **Default Service**: the service the Book dialog starts with.
- **Label Type**: BLP is the label as a PDF, LBLP the label on an A4 page, LP the waybill.
- **Payer** and **Cost Center** (MPK): who pays, and the cost center printed on the waybill.
- **Comment**: printed on the waybill, up to 100 characters. It is a Jinja template with `doc`, the Shipment, and `sales_orders`, the Sales Orders of its Delivery Notes. With WooCommerce orders synced to Sales Orders, for example: `Zam. nr {{ sales_orders|map(attribute="woocommerce_id")|join(", ") }}`.

Installing the app adds a Parcel Service named "DHL", whose URL Reference makes the tracking links of DHL24 Shipments. A Parcel Service of that name that the site has already stays as it is.

#### Booking in batches

Shipments are booked with DHL24 as an operator books them on the DHL24 site: all at once, from one list. The **DHL24 Shipment** list shows:

- **To Book**: every submitted Shipment that isn't booked yet;
- **Booked** and **Courier Booked**: the Shipments booked with DHL24 whose pickup date is today or later;
- **Booked** whatever its pickup date: a Shipment booked with DHL24 that has no courier yet, as when DHL24 refused one or its day passed without one, so that Book Courier can book it one. Not one whose parcels are taken to DHL (Pickup Type "Self delivery"), nor one delivered or returned.

The list has no records of its own: its rows are read from the Shipments each time it loads, and a row opens its Shipment. A submitted Shipment that isn't booked has **Book with DHL24**, which opens the list. DHL24 offers no rates in Fetch Shipping Rates.

Select rows, then use the Actions menu:

- **Book** books the selected Shipments that aren't booked yet, with one service, in the background. The pickup date picked becomes the date of the DHL24 shipments and of the Shipments. With **Book a Courier**, one courier per pickup address comes for the selected Shipments that have none, in the hours given, and its number is kept on them. A summary then says what was booked, what wasn't and why, and opens the labels and DHL24's protocol of the day. A courier DHL24 refuses is also said in a comment on each of its Shipments, which stay in the list for Book Courier.
  A Shipment is saved as booked as soon as DHL24 answers with its number, before its Delivery Notes are given the parcel service. When that fails, the Shipment stays booked: the summary says so, and so does a comment on the Shipment, which names the Error Log. When a booking stops before DHL24's answer is saved (the server restarted, or DHL24 didn't answer in time), DHL24 may have the shipment all the same. So a booking saves on the Shipment that it started before it asks DHL24, and each DHL24 shipment carries its Shipment's name and a mark of the site as its reference. The next Book of a Shipment whose booking started and didn't end looks for it at DHL24, once no other booking of it is running, and keeps it instead of booking a second one, and says so. It keeps it only when it goes to the Shipment's postcode with as many parcels of the same weight, and keeps none when DHL24 has more than one: the summary names them, to delete the ones not wanted in DHL24 before booking again. A Shipment kept this way keeps DHL24's day: when that isn't the day of the courier booked with it, no courier is booked for it, and the summary says so.
  Two users can't book a Shipment twice at once: the second booking waits for the first, then finds the Shipment booked.
  Bookings that stopped before the app saved that a booking started left no such mark. The patch `mark_unfinished_dhl24_bookings` gives one to every Shipment still To Book that was made in the 30 days before the migrate, so that its next Book looks for it at DHL24 first, by its name: the reference DHL24 shipments had then. The migrate doesn't call DHL24. Such a Shipment is booked from the DHL24 Shipment list only (ERPNext Shipping's own booking on the Shipment form refuses it, saying so), and DHL24 is asked of the shipments made since the day before the Shipment was.
- **Book Courier** books one courier for Shipments booked with DHL24 that are picked up from the same address.
- **Print Labels** opens the labels of the selected Shipments in one PDF.

The pickup date of Book and Book Courier follows ERPNext Shipping's rule for a new Shipment's: parcels are picked up today only on a workday before **Same-Day Pickup Until** of Shipping Settings, else from the next workday on, workdays as the Holiday List of the pickup Company says (Monday to Friday without one). The dialogs start with the first selected Shipment's pickup date, or that first day when it is later, and Book and Book Courier refuse today once it can't be, saying why. Parcels the shop takes to DHL itself (Pickup Type "Self delivery"), booked without a courier, wait for none: they can be booked for today whatever the time, and the Book dialog starts with today for them.

**Print PNP** opens DHL24's protocol of the shipments sent on a day (Potwierdzenie Nadania Przesyłek), which the courier signs. Labels and protocols are fetched from DHL24 each time, not stored.

What DHL24 needs of a Shipment:

- Prices are net, with DHL's fuel surcharge, and Shipments are insured for their Value of Goods.
- The street and house number of each Address are told apart from its first line, as in "ul. Prosta 12/4" or "Prosta 12 m. 4". The second line counts when it holds just numbers, such as the flat number.
- Each parcel needs its length, width, height and weight. Parcels are packages, or pallets when the Shipment's Pallets field says Yes.
- DHL24 takes at most 17 characters for a city. A longer one, such as "Grodzisk Mazowiecki", has to be shortened in the Address.

Who the label names: the Customer, Supplier or Company the Shipment goes to, with its delivery Contact's name, phone and email. An order shipped to someone other than its buyer, a gift say, goes to its recipient instead: woocommerce_conduit links the recipient's Contact to the order's Sales Order, and so its Delivery Note, as **Parcel Recipient** (`woocommerce_recipient_contact`; a Delivery Note without the field is read through its Sales Orders). When the Shipment's Delivery Notes name one, the label has the recipient's name (or company), and their phone when DHL24 takes it (9 digits for Poland), else the buyer's; DHL24's emails go to the buyer, the Shipment's delivery Contact. Delivery Notes for different people (two recipients, or a recipient and the buyer) aren't booked together. The form of a Shipment not yet booked says which name, phone and email DHL24 will get, and why the phone is the buyer's.

On a Shipment booked with DHL24, **Print Shipping Label** attaches its label, and **Update Tracking** fetches where the parcel is. ERPNext Shipping also updates tracking every day.

Cancelling a Shipment booked with DHL24 deletes its DHL24 shipment. A courier booking is for all the parcels of a day at an address, and DHL24 deletes a shipment only when no courier is booked for it. So while other booked Shipments still have the cancelled one's courier, the courier stays, and so does the cancelled Shipment's DHL24 shipment: a comment on it says so, and its parcel isn't to be given to the courier. Cancelling the last of them cancels the courier, then deletes its DHL24 shipment and those of the Shipments cancelled before it. What DHL24 refuses, a courier or a shipment (a parcel already on its way, say), is logged in the Error Log and commented with DHL24's answer and the waybill on every Shipment whose DHL24 shipment stays, so that it can be deleted in DHL24, and the Shipment is cancelled all the same. A cancel first locks the Shipments of its courier, so that two of them cancelled at once are cancelled one after the other, and the second knows it is the last.

Cancelling a Shipment that isn't booked, whose booking stopped before DHL24's answer was saved (DHL24 didn't answer in time, say), looks for the DHL24 shipment that booking may have left, as the next Book would, and deletes it: otherwise the Shipment's amendment, which has a reference of its own, would be booked as a second DHL24 shipment. Only a shipment that is surely the Shipment's is deleted: one made since the booking started that no Shipment of the site has, carrying the Shipment's reference (its name and the site's mark), to its postcode with its parcels. One that carries the reference and goes elsewhere or has other parcels, or carries the Shipment's name alone (a booking from before the reference had the site's mark), is named in a comment, to be checked and deleted in DHL24 by hand. When DHL24 can't say what it has, or keeps the shipment, the cancel goes on all the same: the Error Log and a comment name the reference, or the shipment, to delete in DHL24.

#### Tracking

The status of a Shipment comes from the code of DHL24's latest event (getTrackAndTraceInfo), as DHL lists them in "DHL24 WebAPI v2", WebAPI/WI-021/4 of 13.01.2021, pages 43-45 ([the PDF DHL published](https://narzedzia.dhl.pl/files/dhl24/APIv2_ENG.pdf), now only [in the Web Archive](http://web.archive.org/web/20240306213335/https://narzedzia.dhl.pl/files/dhl24/APIv2_ENG.pdf); the [ShipmentEvent](https://dhl24.com.pl/pl/webapi2/doc/info/shipmentEvent.html) page of the WebAPI documentation has no list):

| Status | DHL24 codes |
| --- | --- |
| Delivered | `DOR` delivered; `DOR_LOK` to the agreed address; `DOR_OTH` to another person; `DOR_OWL` collected at a DHL terminal; `DOR_POC` to a Postfiliale; `DOR_RDZ` to a family member; `DOR_SAS` to a neighbour; `PPDOR` collected at a DHL terminal; `SP_DOR` collected at a Parcelshop; any other `DOR_` code; or anyone DHL24 says received it |
| Returned | `ZWN`, `ZWR` returned to the sender; `ZWR_AN` wrongly addressed; `ZWR_OP` refused by the receiver; `ZWR_ZB`, `ZWR_ZT` after two attempts and the time to collect it; any other `ZWR_` code |
| Lost | none: DHL lists no code for a lost parcel. A lost or damaged parcel stays In Progress, with DHL24's words for the event in the tracking info. |
| In Progress | every other code, such as `SP_ZWR` and `REZ` (to be returned), `AWI` (not delivered yet), `LP`, `SORT` and `LK` |

When tracking first finds a Shipment Returned, a comment on each Sales Order of its Delivery Notes (on a Delivery Note made without one, on the Delivery Note) says that its parcel came back, with DHL24's words for it: the goods are out of stock and the order delivered, so someone has to ship it again, refund the customer, or book the goods back with a return of the Delivery Note.

The daily update stops asking DHL24 about a Shipment once it is Delivered or Returned (a Lost one can be found), and 30 days after its pickup date: then **DHL24 Tracking Stopped** shows the day on the Shipment. **Update Tracking** still asks DHL24.

#### A site that doesn't call DHL24

A site calls DHL24 only when its own `site_config.json` says `integrations_live` is on (1, true, "yes" or "on", in any case; anything else, or nothing, is off), the switch the custom apps of the bench check (not ERPNext Shipping's own providers, SendCloud and LetMeShip). `common_site_config.json` doesn't count, so that a site restored from a backup or copied doesn't book, cancel or track the shipments of the site it was copied from. Without it:

- **Book**, **Book Courier**, **Print Labels**, **Print PNP** and **Update Tracking** say that the site doesn't call DHL24, and do nothing.
- Cancelling a Shipment cancels it here only, and a comment on it, and on the Shipments cancelled before it whose shipments waited for its courier, names the shipment and courier left in DHL24. On a Shipment whose booking stopped before DHL24's answer was saved, the comment names the reference of the shipment DHL24 may have.
- Saving DHL24 Settings doesn't check the username and password, and says so.
- ERPNext Shipping's daily tracking update skips DHL24's Shipments, with one warning a run in the app's log (`logs/polish_shipping.log`), whatever level the site logs at.

#### What DHL24 doesn't do here yet

- Deliveries outside Poland, cash on delivery and delivery to DHL points
- Labels for Zebra printers, as ERPNext Shipping saves labels as PDF files

### Contributing

This app uses `pre-commit` for code formatting and linting. Please [install pre-commit](https://pre-commit.com/#installation) and enable it for this repository:

```bash
cd apps/polish_shipping
pre-commit install
```

Pre-commit is configured to use the following tools for checking and formatting your code:

- ruff
- eslint
- prettier
- pyupgrade

To add a provider, subclass `ShippingProvider` of ERPNext Shipping and register it under `shipping_providers` in `hooks.py`, as DHL24 is. `polish_shipping/utils/address.py` has helpers that Polish carriers share, for street and house numbers, phone numbers and postcodes.

### Tests

`bench --site <site> run-tests --app polish_shipping` runs the tests, which never reach DHL24: they answer for it from memory, and under a test the DHL24 client refuses any request that wasn't mocked. They switch `integrations_live` on for themselves, in memory, as do the live tests, so they run on a site whose config doesn't set it.

The **live tests** (`polish_shipping/tests/live/`) reach DHL24's sandbox for real: they check the account, ask a price, book shipments marked as tests, print their labels, track them, book a courier, and cancel it all, deleting the shipments in the sandbox. They are skipped unless `LIVE_TESTS=1` is set along with their secrets, the WebAPI username, password and SAP Number of a DHL24 sandbox account:

- `DHL_SANDBOX_USERNAME`
- `DHL_SANDBOX_PASSWORD`
- `DHL_SANDBOX_ACCOUNT`

They build DHL24 Settings from these in the test's transaction, which is rolled back, and they reach the sandbox only: the client refuses DHL24's production under any test. On the development bench, the secrets go in `development/live-tests.env`, and `development/CLAUDE.md` ("Live tests") says how to run them.

### CI

This app can use GitHub Actions for CI. The following workflows are configured:

- CI: Installs ERPNext, ERPNext Shipping and this app, and runs the tests on every push to the `version-16` branch and on pull requests. ERPNext Shipping comes from the repository and branch set at the top of `.github/workflows/ci.yml`.
- Live tests: `.github/workflows/live.yml`, a copy of CI that runs the tests with `LIVE_TESTS=1` and the secrets of the repository's GitHub Environment `live` (Settings, Environments), started by hand (Actions, Live tests, Run workflow), and monthly (rarely, as every DHL24 sandbox booking emails the account twice) when `version-16` has commits since the last run, never on a push or a pull request. A failure doesn't block merging: it says DHL24's sandbox changed, or the account no longer works.
- Linters: Runs [Frappe Semgrep Rules](https://github.com/frappe/semgrep-rules) and [pip-audit](https://pypi.org/project/pip-audit/) on every pull request.

### License

gpl-3.0
