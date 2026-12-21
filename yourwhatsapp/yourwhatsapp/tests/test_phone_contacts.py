from unittest.mock import MagicMock, patch

import frappe
import requests

from yourwhatsapp.yourwhatsapp import phone_contacts
from yourwhatsapp.yourwhatsapp.relay_client import RelayNotConfigured
from yourwhatsapp.yourwhatsapp.tests.utils import LiveSafeTestCase


def answer(status=200, contacts=None):
	response = MagicMock(status_code=status)
	response.json.return_value = {"contacts": contacts or []}
	response.raise_for_status.side_effect = None if status < 400 else requests.HTTPError(f"{status}")
	return response


class TestPhoneContacts(LiveSafeTestCase):
	def setUp(self):
		super().setUp()
		frappe.cache.delete_value(phone_contacts.CACHE_KEY)
		self.addCleanup(frappe.cache.delete_value, phone_contacts.CACHE_KEY)
		self.sessions = ["session-a"]
		for target, value in (
			("frappe.get_all", lambda *args, **kwargs: self.sessions),
			("yourwhatsapp.yourwhatsapp.phone_contacts.relay_settings", lambda: ("http://relay.invalid", "key")),
		):
			started = patch(target, side_effect=value)
			started.start()
			self.addCleanup(started.stop)

	def test_numbers_of_every_connected_account_are_listed_once_with_the_first_name_found(self):
		self.sessions = ["session-a", "session-b"]
		replies = [
			answer(contacts=[{"number": "4570000001", "name": "", "push_name": "Bo"}]),
			answer(contacts=[{"number": "4570000001", "name": "Bo Jensen"}, {"number": "4570000002", "name": "Kim"}]),
		]
		with patch("requests.get", side_effect=replies):
			result = phone_contacts.list_phone_contacts()
		self.assertEqual(
			result["contacts"],
			[{"number": "4570000001", "name": "Bo Jensen"}, {"number": "4570000002", "name": "Kim"}],
		)

	def test_a_relay_without_the_contacts_route_is_unavailable_and_says_why(self):
		with patch("requests.get", return_value=answer(404)):
			result = phone_contacts.list_phone_contacts()
		self.assertFalse(result["available"])
		self.assertIn("newer relay", result["reason"])

	def test_an_unreachable_relay_is_unavailable_not_an_error(self):
		with patch("requests.get", side_effect=requests.ConnectionError("down")):
			result = phone_contacts.list_phone_contacts()
		self.assertFalse(result["available"])

	def test_a_relay_that_is_not_set_up_is_unavailable_not_an_error(self):
		with patch("yourwhatsapp.yourwhatsapp.phone_contacts.relay_settings", side_effect=RelayNotConfigured("no relay")):
			result = phone_contacts.list_phone_contacts()
		self.assertFalse(result["available"])

	def test_without_a_connected_number_nothing_is_asked(self):
		self.sessions = []
		with patch("requests.get") as relay:
			result = phone_contacts.list_phone_contacts()
		relay.assert_not_called()
		self.assertFalse(result["available"])

	def test_the_answer_is_kept_for_a_while_so_the_relay_is_not_asked_again_and_again(self):
		with patch("requests.get", return_value=answer(contacts=[{"number": "4570000001", "name": "Bo"}])) as relay:
			phone_contacts.list_phone_contacts()
			phone_contacts.list_phone_contacts()
		self.assertEqual(relay.call_count, 1)
