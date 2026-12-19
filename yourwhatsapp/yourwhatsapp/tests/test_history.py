from unittest.mock import MagicMock, patch

import frappe

from yourwhatsapp.yourwhatsapp import api, history
from yourwhatsapp.yourwhatsapp.doctype.whatsapp_settings.whatsapp_settings import write_password
from yourwhatsapp.yourwhatsapp.tests.utils import LiveSafeTestCase

RELAY_KEY = "test-relay-key"
SENT_AT = 1760000000


class HistoryTestCase(LiveSafeTestCase):
	def setUp(self):
		super().setUp()
		write_password("relay_api_key", RELAY_KEY)
		key_patch = patch("frappe.get_request_header", return_value=RELAY_KEY)
		key_patch.start()
		self.addCleanup(key_patch.stop)
		self.enqueue_mock = self._start_patch(patch("frappe.enqueue"))
		self.account = frappe.get_doc(
			{"doctype": "WhatsApp Account", "account_name": "History Test", "phone_number": "15550002222"}
		).insert(ignore_permissions=True)
		frappe.db.set_value("WhatsApp Account", self.account.name, "status", "Active")

	def _history(self, **overrides):
		payload = {
			"session_id": self.account.session_id,
			"from_number": "15557654321",
			"timestamp": SENT_AT,
			"message_id": "OLD1",
			"message": "hello",
		}
		return api.history_message(**{**payload, **overrides})


class TestHistory(HistoryTestCase):
	def test_incoming_keeps_original_time_and_content(self):
		name = self._history()["name"]
		row = frappe.db.get_value(
			"WhatsApp Message", name, ["type", "status", "from", "message", "creation"], as_dict=True
		)
		self.assertEqual(
			(row.type, row.status, row["from"], row.message), ("Incoming", "Received", "15557654321", "hello")
		)
		self.assertEqual(row.creation, history.to_system_datetime(SENT_AT))

	def test_outgoing_is_stored_sent_and_never_resent(self):
		name = self._history(from_me=True, message_id="OLD2")["name"]
		row = frappe.db.get_value("WhatsApp Message", name, ["type", "status", "to"], as_dict=True)
		self.assertEqual((row.type, row.status, row.to), ("Outgoing", "Sent", "15557654321"))
		self.enqueue_mock.assert_not_called()

	def test_no_document_event_fires(self):
		"""An old order message must not reach order intake, CRM alerts or auto-replies."""
		self.publish_realtime_mock.reset_mock()
		self._history(message="#order 10 bags", message_id="OLD3")
		self.enqueue_mock.assert_not_called()
		self.publish_realtime_mock.assert_not_called()

	def test_repeat_delivery_is_ignored(self):
		self._history(message_id="OLD4")
		self.assertIsNone(self._history(message_id="OLD4")["name"])
		self.assertEqual(frappe.db.count("WhatsApp Message", {"message_id": "OLD4"}), 1)

	def test_wrong_key_is_refused(self):
		with patch("frappe.get_request_header", return_value="wrong"):
			with self.assertRaises(frappe.PermissionError):
				self._history()

	def _store_incoming(self, message_id, at=SENT_AT):
		return self._history(message_id=message_id, timestamp=at)["name"]

	def test_request_uses_the_oldest_stored_message_as_anchor(self):
		self._store_incoming("NEWER", SENT_AT + 500)
		self._store_incoming("OLDEST", SENT_AT)
		response = MagicMock(status_code=202)
		with (
			patch.object(history, "relay_settings", return_value=("http://relay", "key")),
			patch("requests.post", return_value=response) as post,
		):
			result = history.request_older_messages(self.account.name, "+1 555 765 4321", count=500)

		self.assertEqual(result, {"anchor": "OLDEST"})
		url = post.call_args.args[0]
		body = post.call_args.kwargs["json"]
		self.assertEqual(url, f"http://relay/session/{self.account.session_id}/history")
		self.assertEqual(body["number"], "15557654321")
		self.assertEqual(body["message_id"], "OLDEST")
		self.assertFalse(body["from_me"])
		self.assertEqual(body["timestamp"], SENT_AT)
		self.assertEqual(body["count"], history.BATCH_SIZE)

	def test_request_needs_a_stored_message(self):
		with self.assertRaises(frappe.ValidationError):
			history.request_older_messages(self.account.name, "15550009999")

	def test_request_needs_an_active_account(self):
		self._store_incoming("OLD5")
		frappe.db.set_value("WhatsApp Account", self.account.name, "status", "Disconnected")
		with self.assertRaises(frappe.ValidationError):
			history.request_older_messages(self.account.name, "15557654321")

	def test_walk_stops_at_the_requested_date(self):
		self._store_incoming("OLD6", SENT_AT)
		limit = history.to_system_datetime(SENT_AT + 1).isoformat()
		with patch.object(history, "request_older_messages") as request:
			history.fetch_older_messages(self.account.name, "15557654321", from_date=limit, rounds=5)
		request.assert_not_called()

	def test_walk_stops_when_the_phone_sends_nothing(self):
		self._store_incoming("OLD7", SENT_AT)
		with (
			patch.object(history, "request_older_messages") as request,
			patch.object(history, "wait_for_older_message", return_value=False),
		):
			history.fetch_older_messages(self.account.name, "15557654321", rounds=5)
		request.assert_called_once()


class TestRequestEarlierForChat(HistoryTestCase):
	def setUp(self):
		super().setUp()
		self._history(message_id="CHAT1", timestamp=SENT_AT)
		self.request = self._start_patch(patch.object(history, "request_older_messages"))
		self.clock = self._start_patch(patch.object(history.time, "time", return_value=1000.0))
		self.addCleanup(frappe.cache.delete_keys, "yourwhatsapp:history:")

	def _ask(self, now):
		self.clock.return_value = now
		return history.request_earlier_for_chat("+1 555 765 4321")["status"]

	def test_first_ask_requests_then_cools_down(self):
		self.assertEqual(self._ask(1000.0), "requested")
		self.assertEqual(self._ask(1010.0), "cooldown")
		self.request.assert_called_once()

	def test_nothing_new_after_cooldown_marks_the_chat_exhausted(self):
		self._ask(1000.0)
		self.assertEqual(self._ask(1100.0), "exhausted")
		self.assertEqual(self._ask(1200.0), "exhausted")
		self.request.assert_called_once()

	def test_new_older_message_allows_another_request(self):
		self._ask(1000.0)
		self._history(message_id="CHAT0", timestamp=SENT_AT - 600)
		self.assertEqual(self._ask(1100.0), "requested")
		self.assertEqual(self.request.call_count, 2)

	def test_unknown_chat_is_unavailable(self):
		self.clock.return_value = 1000.0
		self.assertEqual(history.request_earlier_for_chat("15550009999")["status"], "unavailable")

	def test_no_active_account_is_unavailable(self):
		frappe.db.set_value("WhatsApp Account", {"status": "Active"}, "status", "Disconnected")
		self.assertEqual(self._ask(1000.0), "unavailable")
		self.request.assert_not_called()
