"""
Live tests: the tests that reach a real service (DHL24's sandbox), kept apart from the others, which never
leave the machine. Each is a LiveTestCase, in this folder, and is skipped unless the switch LIVE_TESTS=1 is
set and the environment variables of its secrets are there: the ordinary run, and CI's, skip them all. Run
them with the secrets of development/live-tests.env (development/CLAUDE.md, "Live tests"):

	docker exec --env-file development/live-tests.env -e LIVE_TESTS=1 ... bench run-tests --app polish_shipping

They work inside the test's transaction like the others, so nothing they make in Frappe is kept, and they
never reach a production service: the DHL24 client refuses production under a test. They switch the site's
`integrations_live` on for themselves, in memory, so they run on a throwaway site whose site config doesn't set it.
"""

import os
import unittest
from unittest.mock import patch

import frappe
from frappe.tests import IntegrationTestCase

from polish_shipping.dhl24 import client as dhl24_client
from polish_shipping.dhl24.client import LIVE_SWITCH

SWITCH = "LIVE_TESTS"


def live_tests_enabled() -> bool:
	return os.environ.get(SWITCH, "").strip().lower() in ("1", "true", "yes", "on")


class LiveTestCase(IntegrationTestCase):
	"""
	A test class that reaches a real service: skipped without the switch or one of its `secrets`
	"""

	# The environment variables the class needs; one missing skips it, saying which
	secrets: tuple[str, ...] = ()

	@classmethod
	def setUpClass(cls):
		if not live_tests_enabled():
			raise unittest.SkipTest(f"A live test: set {SWITCH}=1 to run it")
		missing = [name for name in cls.secrets if not os.environ.get(name)]
		if missing:
			raise unittest.SkipTest(f"A live test without its secrets: {', '.join(missing)}")
		super().setUpClass()
		# What lets the app's clients through their guard against tests reaching a service
		frappe.flags.live_test = True
		cls.addClassCleanup(setattr, frappe.flags, "live_test", False)
		# The site config's switch, without which no client calls a real service: on for the class, in memory,
		# as the client reads it from the site's own site_config.json
		switch = patch.object(
			dhl24_client,
			"get_own_site_config",
			return_value={**dhl24_client.get_own_site_config(), LIVE_SWITCH: 1},
		)
		switch.start()
		cls.addClassCleanup(switch.stop)

	@staticmethod
	def secret(name: str) -> str:
		return os.environ[name].strip()
