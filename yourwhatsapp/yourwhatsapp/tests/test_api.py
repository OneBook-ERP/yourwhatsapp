from datetime import timedelta
from unittest.mock import MagicMock, patch

import frappe
from frappe.utils import add_to_date, now_datetime

from yourwhatsapp.yourwhatsapp import api
from yourwhatsapp.yourwhatsapp.doctype.whatsapp_settings.whatsapp_settings import write_password
from yourwhatsapp.yourwhatsapp.tests.utils import LiveSafeTestCase

RELAY_KEY = "test-relay-key"
FAILOVER_TARGET = "yourwhatsapp.yourwhatsapp.relay_client.handle_async_failure"


class TestRelayCallbacks(LiveSafeTestCase):
	def setUp(self):
		super().setUp()
		write_password("relay_api_key", RELAY_KEY)

		key_patch = patch("frappe.get_request_header", return_value=RELAY_KEY)
		key_patch.start()
		self.addCleanup(key_patch.stop)
		# Outgoing messages enqueue a send on insert; keep that, and the
		# failover dispatch, out of the real queue.
		self.enqueue = patch("frappe.enqueue")
		self.enqueue_mock = self.enqueue.start()
		self.addCleanup(self.enqueue.stop)

		self.account = self._make_account("Relay Test A")

	def _make_account(self, name, **fields):
		return frappe.get_doc(
			{"doctype": "WhatsApp Account", "account_name": name, "phone_number": "15550001111", **fields}
		).insert(ignore_permissions=True)

	def _make_outgoing(self, status="Queued", message_id=None):
		doc = frappe.get_doc(
			{
				"doctype": "WhatsApp Message",
				"type": "Outgoing",
				"whatsapp_account": self.account.name,
				"to": "15551234567",
				"content_type": "text",
				"message": "hi",
			}
		).insert(ignore_permissions=True)
		doc.db_set({"status": status, "message_id": message_id})
		return doc

	def _status(self, name):
		return frappe.db.get_value(
			"WhatsApp Message", name, ["status", "message_id", "error_reason"], as_dict=True
		)

	def _failover_calls(self):
		return [c for c in self.enqueue_mock.call_args_list if c.args and c.args[0] == FAILOVER_TARGET]

	def _inbound(self, **kwargs):
		return api.inbound_message(
			session_id=self.account.session_id, from_number="15557654321", message="hello", **kwargs
		)

	def test_message_status_by_local_id_sets_message_id(self):
		msg = self._make_outgoing()
		api.message_status(status="Sent", message_id="WAID1", local_message_id=msg.name)
		row = self._status(msg.name)
		self.assertEqual((row.status, row.message_id), ("Sent", "WAID1"))

	def test_message_status_monotonic(self):
		msg = self._make_outgoing(status="Sent", message_id="WAID2")
		api.message_status(status="Read", message_id="WAID2")
		api.message_status(status="Delivered", message_id="WAID2")
		self.assertEqual(self._status(msg.name).status, "Read")

	def test_failed_ignored_after_sent(self):
		msg = self._make_outgoing(status="Sent", message_id="WAID3")
		api.message_status(status="Failed", message_id="WAID3", error_code="send_failed")
		self.assertEqual(self._status(msg.name).status, "Sent")
		self.assertEqual(self._failover_calls(), [])

	def test_failed_enqueues_failover(self):
		msg = self._make_outgoing()
		api.message_status(
			status="Failed",
			local_message_id=msg.name,
			error_code="send_failed",
			error_reason="boom",
		)
		row = self._status(msg.name)
		self.assertEqual((row.status, row.error_reason), ("Failed", "boom"))
		calls = self._failover_calls()
		self.assertEqual(len(calls), 1)
		self.assertEqual(calls[0].kwargs["message_name"], msg.name)
		self.assertEqual(calls[0].kwargs["error_code"], "send_failed")

	def test_temp_banned_failure_rate_limits_account(self):
		msg = self._make_outgoing()
		api.message_status(status="Failed", local_message_id=msg.name, error_code="temp_banned")
		self.assertEqual(frappe.db.get_value("WhatsApp Account", self.account.name, "status"), "RateLimited")
		self.assertEqual(len(self._failover_calls()), 1)

	def test_invalid_number_failed_no_failover(self):
		msg = self._make_outgoing()
		api.message_status(status="Failed", local_message_id=msg.name, error_code="invalid_number")
		self.assertEqual(self._status(msg.name).status, "Failed")
		self.assertEqual(self._failover_calls(), [])

	def test_unknown_id_noop(self):
		result = api.message_status(status="Delivered", message_id="NOPE")
		self.assertFalse(result["ok"])
		result = api.message_status(
			status="Failed", local_message_id="does-not-exist", error_code="send_failed"
		)
		self.assertFalse(result["ok"])
		self.assertEqual(self._failover_calls(), [])

	def test_receipt_ignores_incoming_with_same_message_id(self):
		incoming = self._inbound(message_id="SHARED1")["name"]
		result = api.message_status(status="Read", message_id="SHARED1")
		self.assertFalse(result["ok"])
		self.assertEqual(frappe.db.get_value("WhatsApp Message", incoming, "status"), "Received")

	def test_message_id_is_indexed(self):
		self.assertTrue(frappe.get_meta("WhatsApp Message").get_field("message_id").search_index)
		self.assertTrue(frappe.db.get_column_index("tabWhatsApp Message", "message_id"))

	def test_send_unconfirmed_keeps_message_id_without_failover(self):
		msg = self._make_outgoing()
		api.message_status(
			status="Failed",
			local_message_id=msg.name,
			message_id="WAID-UNC",
			error_code="send_unconfirmed",
			error_reason="send not confirmed by WhatsApp; may have been delivered",
		)
		row = self._status(msg.name)
		self.assertEqual((row.status, row.message_id), ("Failed", "WAID-UNC"))
		self.assertEqual(self._failover_calls(), [])

		# A later receipt proves delivery and lifts the status.
		api.message_status(status="Delivered", message_id="WAID-UNC")
		self.assertEqual(self._status(msg.name).status, "Delivered")

	def test_inbound_media_save_failure_keeps_message(self):
		from frappe.core.doctype.file.exceptions import MaxFileSizeReachedError
		from frappe.core.doctype.file.file import File

		def partial_write_then_fail(file_doc, **kwargs):
			# Anything written before the error must be rolled back.
			frappe.db.set_value(
				"WhatsApp Message", file_doc.attached_to_name, "attach", "/private/files/partial"
			)
			raise MaxFileSizeReachedError

		with patch.object(File, "save", autospec=True, side_effect=partial_write_then_fail):
			name = self._inbound(
				message_id="IN-BIG",
				content_type="image",
				media_base64="aGVsbG8=",
				media_mimetype="image/jpeg",
			)["name"]
		row = frappe.db.get_value("WhatsApp Message", name, ["message", "attach"], as_dict=True)
		self.assertEqual(row.message, "hello\n[attachment could not be saved]")
		self.assertFalse(row.attach)
		self.assertFalse(frappe.db.exists("File", {"attached_to_name": name}))

	def _inbound_sticker(self, **kwargs):
		return api.inbound_message(
			session_id=self.account.session_id,
			from_number="15557654321",
			content_type="image",
			message="",
			**kwargs,
		)

	def test_inbound_sticker_is_stored_privately_as_a_webp_image(self):
		import base64

		webp = b"RIFF\x1a\x00\x00\x00WEBPVP8L\x0d\x00\x00\x00/\x00\x00\x00\x10\x07\x10\x11\x11\x88\x88\xfe\x07\x00"
		name = self._inbound_sticker(
			message_id="IN-STK",
			media_base64=base64.b64encode(webp).decode(),
			media_mimetype="image/webp",
			media_filename="sticker.webp",
		)["name"]
		row = frappe.db.get_value("WhatsApp Message", name, ["content_type", "attach"], as_dict=True)
		self.assertEqual(row.content_type, "image")
		self.assertTrue(row.attach.endswith(".webp"))
		file_row = frappe.db.get_value(
			"File",
			{"attached_to_doctype": "WhatsApp Message", "attached_to_name": name},
			["file_name", "is_private", "file_url"],
			as_dict=True,
		)
		self.assertEqual(file_row.file_name, "sticker.webp")
		self.assertEqual(file_row.is_private, 1)
		self.assertTrue(file_row.file_url.startswith("/private/files/"))

	def _save_sticker_under_extension_list(self, extensions):
		import base64

		frappe.db.set_single_value("System Settings", "allowed_file_extensions", extensions)
		self.addCleanup(frappe.clear_cache)
		message = frappe.get_doc(
			{
				"doctype": "WhatsApp Message",
				"type": "Incoming",
				"whatsapp_account": self.account.name,
				"from": "15557654321",
				"content_type": "image",
				"message_id": "IN-STK-EXT",
			}
		).insert(ignore_permissions=True)
		request = MagicMock(host="ssie.localhost")
		with patch.object(frappe.local, "request", request, create=True):
			api._save_inbound_media(
				message.name, base64.b64encode(b"RIFFxxxxWEBP").decode(), "image/webp", "sticker.webp"
			)
		return frappe.db.get_value("WhatsApp Message", message.name, "attach")

	def test_a_site_extension_list_without_webp_rejects_the_sticker_file(self):
		from frappe.core.doctype.file.exceptions import FileTypeNotAllowed

		with self.assertRaises(FileTypeNotAllowed):
			self._save_sticker_under_extension_list("JPG\nPNG")

	def test_a_site_extension_list_with_webp_stores_the_sticker(self):
		self.assertTrue(self._save_sticker_under_extension_list("JPG\nWEBP"))

	def test_inbound_sticker_without_media_keeps_the_placeholder_text(self):
		name = api.inbound_message(
			session_id=self.account.session_id,
			from_number="15557654321",
			message_id="IN-STK3",
			content_type="text",
			message="[sticker]",
		)["name"]
		row = frappe.db.get_value("WhatsApp Message", name, ["content_type", "message", "attach"], as_dict=True)
		self.assertEqual((row.content_type, row.message, row.attach), ("text", "[sticker]", None))

	def test_inbound_dedupe(self):
		first = self._inbound(message_id="IN1")
		second = self._inbound(message_id="IN1")
		self.assertEqual(first["name"], second["name"])
		self.assertEqual(frappe.db.count("WhatsApp Message", {"message_id": "IN1", "type": "Incoming"}), 1)

	def test_inbound_from_lid_sets_flag(self):
		name = self._inbound(message_id="IN2", from_lid=True)["name"]
		self.assertEqual(frappe.db.get_value("WhatsApp Message", name, "is_lid_sender"), 1)
		plain = self._inbound(message_id="IN3")["name"]
		self.assertEqual(frappe.db.get_value("WhatsApp Message", plain, "is_lid_sender"), 0)

	def test_inbound_as_guest_from_known_lead(self):
		"""The relay calls as Guest; CRM's hooks must still link and notify the Lead."""
		if not frappe.db.exists("DocType", "CRM Lead"):
			self.skipTest("CRM is not installed")
		lead = frappe.get_doc(
			{"doctype": "CRM Lead", "first_name": "Guest Test", "mobile_no": "+919999900001"}
		).insert(ignore_permissions=True)
		self.addCleanup(frappe.set_user, "Administrator")
		frappe.set_user("Guest")

		name = api.inbound_message(
			session_id=self.account.session_id,
			from_number="919999900001",
			message="hello",
			message_id="IN-LEAD",
		)["name"]

		row = frappe.db.get_value(
			"WhatsApp Message", name, ["reference_doctype", "reference_name"], as_dict=True
		)
		self.assertEqual((row.reference_doctype, row.reference_name), ("CRM Lead", lead.name))

	def test_account_event_temp_banned(self):
		api.account_event(self.account.session_id, "temp_banned", until="2026-10-31T12:00:00Z")
		row = frappe.db.get_value(
			"WhatsApp Account", self.account.name, ["status", "rate_limited_until"], as_dict=True
		)
		self.assertEqual(row.status, "RateLimited")
		self.assertIsNotNone(row.rate_limited_until)

	def test_account_event_client_outdated(self):
		with patch("frappe.log_error") as log_error:
			result = api.account_event(self.account.session_id, "client_outdated")
		self.assertEqual(result, {"ok": True})
		self.assertEqual(frappe.db.get_value("WhatsApp Account", self.account.name, "status"), "Disconnected")
		log_error.assert_called_once()
		self.assertEqual(log_error.call_args.kwargs["title"], "WhatsApp client outdated")

	def test_client_outdated_does_not_override_paused(self):
		frappe.db.set_value("WhatsApp Account", self.account.name, "status", "Paused")
		with patch("frappe.log_error"):
			api.account_event(self.account.session_id, "client_outdated")
		self.assertEqual(frappe.db.get_value("WhatsApp Account", self.account.name, "status"), "Paused")

	def test_temp_banned_does_not_override_paused(self):
		frappe.db.set_value("WhatsApp Account", self.account.name, "status", "Paused")
		api.account_event(self.account.session_id, "temp_banned", until="2026-10-31T12:00:00Z")
		msg = self._make_outgoing()
		api.message_status(status="Failed", local_message_id=msg.name, error_code="temp_banned")
		row = frappe.db.get_value(
			"WhatsApp Account", self.account.name, ["status", "rate_limited_until"], as_dict=True
		)
		self.assertEqual(row.status, "Paused")
		self.assertIsNone(row.rate_limited_until)

	def test_update_qr_active_ignored_when_paused(self):
		frappe.db.set_value("WhatsApp Account", self.account.name, "status", "Paused")
		api.update_qr(self.account.session_id, status="Active")
		api.update_qr(self.account.session_id, status="Disconnected")
		self.assertEqual(frappe.db.get_value("WhatsApp Account", self.account.name, "status"), "Paused")

	def test_update_qr_active_ignored_while_banned(self):
		future = add_to_date(now_datetime(), hours=1)
		frappe.db.set_value(
			"WhatsApp Account",
			self.account.name,
			{"status": "RateLimited", "rate_limited_until": future},
		)
		api.update_qr(self.account.session_id, status="Active")
		self.assertEqual(frappe.db.get_value("WhatsApp Account", self.account.name, "status"), "RateLimited")

		# Manual RateLimited (no expiry) is also sticky.
		frappe.db.set_value("WhatsApp Account", self.account.name, "rate_limited_until", None)
		api.update_qr(self.account.session_id, status="Active")
		self.assertEqual(frappe.db.get_value("WhatsApp Account", self.account.name, "status"), "RateLimited")

	def test_update_qr_active_clears_expired_ban(self):
		past = now_datetime() - timedelta(hours=1)
		frappe.db.set_value(
			"WhatsApp Account",
			self.account.name,
			{"status": "RateLimited", "rate_limited_until": past},
		)
		api.update_qr(self.account.session_id, status="Active")
		row = frappe.db.get_value(
			"WhatsApp Account", self.account.name, ["status", "rate_limited_until"], as_dict=True
		)
		self.assertEqual(row.status, "Active")
		self.assertIsNone(row.rate_limited_until)

	def test_bad_key_rejected(self):
		with patch("frappe.get_request_header", return_value="wrong"):
			with self.assertRaises(frappe.PermissionError):
				api.message_status(status="Sent", message_id="X")
			with self.assertRaises(frappe.PermissionError):
				api.account_event(self.account.session_id, "temp_banned")

	def test_ping_verifies_relay_key(self):
		self.assertEqual(api.ping(), {"ok": True})
		with patch("frappe.get_request_header", return_value="wrong"):
			with self.assertRaises(frappe.PermissionError):
				api.ping()
