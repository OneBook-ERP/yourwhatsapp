"""Old WhatsApp messages recovered from the phone, stored without side effects."""

import random
import time
from datetime import UTC, datetime
from zoneinfo import ZoneInfo

import frappe
import requests
from frappe import _
from frappe.utils import cint, get_datetime, get_system_timezone

from yourwhatsapp.yourwhatsapp.relay_client import relay_settings
from yourwhatsapp.yourwhatsapp.routing import normalize_number

REQUEST_TIMEOUT = 15
BATCH_SIZE = 50
MAX_ROUNDS = 20
# The phone answers asynchronously; wait this long for the oldest message to change.
ANSWER_WAIT_SECONDS = 60
POLL_SECONDS = 3
# Pause between rounds so a long walk never looks like a burst of requests.
ROUND_PAUSE_SECONDS = (5, 10)
# Scrolling must never hammer WhatsApp: one request per chat per cooldown, and a chat
# whose last request brought nothing older is left alone for a week.
CHAT_COOLDOWN_SECONDS = 30
EXHAUSTED_SECONDS = 7 * 24 * 3600
REQUEST_MEMORY_SECONDS = 3600
FETCH_METHOD = "yourwhatsapp.yourwhatsapp.history.fetch_older_messages"


def import_message(account: str, payload: dict):
	"""Store one recovered message with its original time. None if already stored.

	Inserted with db_insert so no document event fires: an old message must not
	notify agents, trigger order intake or auto-replies, or be sent again.
	"""
	is_outgoing = bool(cint(payload.get("from_me")))
	direction = "Outgoing" if is_outgoing else "Incoming"
	if frappe.db.exists("WhatsApp Message", {"message_id": payload["message_id"], "type": direction}):
		return None

	doc = frappe.get_doc(
		{
			"doctype": "WhatsApp Message",
			"type": direction,
			"status": "Sent" if is_outgoing else "Received",
			"whatsapp_account": account,
			"content_type": payload.get("content_type") or "text",
			"message": payload.get("message") or "",
			"message_id": payload["message_id"],
			"is_reply": cint(payload.get("is_reply")),
			"reply_to_message_id": payload.get("reply_to_message_id"),
			"is_lid_sender": 1 if cint(payload.get("from_lid")) else 0,
		}
	)
	number = normalize_number(payload["from_number"])
	if is_outgoing:
		doc.message_type = "Manual"
		doc.to = number
	else:
		doc.set("from", number)
	doc.link_crm_reference()

	sent_at = to_system_datetime(payload["timestamp"])
	doc.set_user_and_timestamp()
	doc.creation = doc.modified = sent_at
	doc.set_new_name()
	doc.db_insert()
	run_history_hooks(doc)
	return doc


def run_history_hooks(doc) -> None:
	"""Let other apps attach their own links to an imported message (hook `whatsapp_history_message`).

	A failing handler is logged and undone on its own; the message itself stays.
	"""
	for method in frappe.get_hooks("whatsapp_history_message"):
		frappe.db.savepoint("history_hook")
		try:
			frappe.get_attr(method)(doc)
		except Exception:
			frappe.db.rollback(save_point="history_hook")
			frappe.log_error(title=f"WhatsApp history hook {method} failed for {doc.name}")


def to_system_datetime(unix_seconds: int) -> datetime:
	moment = datetime.fromtimestamp(int(unix_seconds), tz=UTC)
	return moment.astimezone(ZoneInfo(get_system_timezone())).replace(tzinfo=None)


def get_edge_message(number: str, newest: bool = False) -> dict | None:
	"""The oldest (or newest) stored message of this customer's chat that WhatsApp can anchor on."""
	candidates = []
	for side in ({"type": "Incoming", "from": number}, {"type": "Outgoing", "to": number}):
		rows = frappe.get_all(
			"WhatsApp Message",
			filters={**side, "message_id": ["is", "set"]},
			fields=["message_id", "type", "creation", "whatsapp_account"],
			order_by="creation desc" if newest else "creation asc",
			limit=1,
		)
		candidates += rows
	pick = max if newest else min
	return pick(candidates, key=lambda row: row.creation, default=None)


def get_oldest_message(number: str) -> dict | None:
	return get_edge_message(number)


def get_newest_message(number: str) -> dict | None:
	return get_edge_message(number, newest=True)


def request_older_messages(account: str, number: str, count: int = BATCH_SIZE, anchor: dict | None = None) -> dict:
	"""Ask the phone, through the relay, for messages before `anchor` (default: the oldest stored one)."""
	number = normalize_number(number)
	session_id, status = frappe.db.get_value("WhatsApp Account", account, ["session_id", "status"])
	if status != "Active":
		frappe.throw(_("{0} must be connected to fetch messages.").format(account))
	anchor = anchor or get_oldest_message(number)
	if not anchor:
		frappe.throw(_("No stored message to start from in this chat yet."))

	base_url, api_key = relay_settings()
	timestamp = get_datetime(anchor.creation).replace(tzinfo=ZoneInfo(get_system_timezone())).timestamp()
	try:
		response = requests.post(
			f"{base_url}/session/{session_id}/history",
			headers={"x-api-key": api_key},
			json={
				"number": number,
				"message_id": anchor.message_id,
				"from_me": anchor.type == "Outgoing",
				"timestamp": int(timestamp),
				"count": min(cint(count) or BATCH_SIZE, BATCH_SIZE),
			},
			timeout=REQUEST_TIMEOUT,
		)
	except requests.exceptions.RequestException as exc:
		frappe.throw(_("Relay not reachable: {0}").format(exc))
	if response.status_code >= 400:
		frappe.throw(_("Relay error ({0}): {1}").format(response.status_code, response.text[:200]))
	return {"anchor": anchor.message_id}


def fetch_older_messages(
	account: str,
	number: str,
	from_date: str | None = None,
	rounds: int = 5,
	requested_from: str | None = None,
):
	"""Background job: request batches until the chat reaches `from_date`, stops
	growing, or `rounds` is used up.

	`requested_from` is the time of the anchor a caller already asked the phone about, so the first
	round only waits for the answer. Other apps hear how the walk ended through `whatsapp_history_walk`.
	"""
	number = normalize_number(number)
	limit = get_datetime(from_date) if from_date else None
	already_asked = get_datetime(requested_from) if requested_from else None
	outcome = "finished"
	try:
		for _round in range(min(cint(rounds) or 1, MAX_ROUNDS)):
			oldest = get_oldest_message(number)
			if not oldest:
				outcome = "nothing_older"
				break
			if limit and oldest.creation <= limit:
				break
			anchor_time = already_asked or oldest.creation
			if not already_asked:
				request_older_messages(account, number)
			already_asked = None
			if not wait_for_older_message(number, anchor_time):
				outcome = "nothing_older"
				break
			time.sleep(random.uniform(*ROUND_PAUSE_SECONDS))
	except Exception as exc:
		run_walk_hooks(number, "failed", str(exc))
		raise
	run_walk_hooks(number, outcome)


def run_walk_hooks(number: str, outcome: str, detail: str | None = None) -> None:
	"""Tell other apps how a walk ended (hook `whatsapp_history_walk`); a failing handler is only logged."""
	for method in frappe.get_hooks("whatsapp_history_walk"):
		try:
			frappe.get_attr(method)(number, outcome, detail)
		except Exception:
			frappe.log_error(title=f"WhatsApp history walk hook {method} failed for {number}")


def wait_for_older_message(number: str, than) -> bool:
	"""True once a message older than `than` has arrived; False if the phone sent none."""
	deadline = time.monotonic() + ANSWER_WAIT_SECONDS
	while time.monotonic() < deadline:
		time.sleep(POLL_SECONDS)
		frappe.db.rollback()  # end the read snapshot so new rows are visible
		oldest = get_oldest_message(number)
		if oldest and oldest.creation < than:
			return True
	return False


def request_earlier_for_chat(number: str) -> dict:
	"""One throttled request for older messages of a chat, for scroll-up in the portal.

	status: requested (answer will arrive), cooldown (one was just sent), exhausted
	(the phone holds nothing older), unavailable (no stored message or no active account).
	"""
	number = normalize_number(number)
	anchor = get_oldest_message(number)
	if not anchor:
		return {"status": "unavailable"}
	exhausted_key = f"yourwhatsapp:history:exhausted:{number}:{anchor.message_id}"
	request_key = f"yourwhatsapp:history:requested:{number}"
	if frappe.cache.get_value(exhausted_key):
		return {"status": "exhausted"}

	last = frappe.cache.get_value(request_key)
	if last:
		if time.time() - last["at"] < CHAT_COOLDOWN_SECONDS:
			return {"status": "cooldown"}
		if last["anchor"] == anchor.message_id:
			frappe.cache.set_value(exhausted_key, 1, expires_in_sec=EXHAUSTED_SECONDS)
			return {"status": "exhausted"}

	account = get_active_account(anchor.whatsapp_account)
	if not account:
		return {"status": "unavailable"}
	request_older_messages(account, number)
	frappe.cache.set_value(
		request_key,
		{"anchor": anchor.message_id, "at": time.time()},
		expires_in_sec=REQUEST_MEMORY_SECONDS,
	)
	return {"status": "requested"}


def get_active_account(preferred: str | None) -> str | None:
	"""The account that holds the chat if it is connected, else any connected one."""
	if preferred and frappe.db.get_value("WhatsApp Account", preferred, "status") == "Active":
		return preferred
	return frappe.db.get_value("WhatsApp Account", {"status": "Active"})
