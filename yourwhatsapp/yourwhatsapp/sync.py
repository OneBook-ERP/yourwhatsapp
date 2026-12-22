"""Catch up a chat with the phone: fill the gap between the stored messages and now."""

import random
import time

import frappe
from frappe.utils import add_days, cint, now_datetime
from frappe.utils.background_jobs import is_job_enqueued

from yourwhatsapp.yourwhatsapp import history
from yourwhatsapp.yourwhatsapp.routing import normalize_number

MAX_ROUNDS = 4
ROUND_PAUSE_SECONDS = (8, 15)
CHAT_PAUSE_SECONDS = (10, 20)
CHAT_COOLDOWN_SECONDS = 600
JOB_TIMEOUT_SECONDS = 1500
CATCH_UP_DAYS = 14
CATCH_UP_STALE_SECONDS = 900
CATCH_UP_MEMORY_SECONDS = 24 * 3600
SYNC_METHOD = "yourwhatsapp.yourwhatsapp.sync.sync_recent_messages"
CATCH_UP_METHOD = "yourwhatsapp.yourwhatsapp.sync.run_catch_up_step"
COOLDOWN_KEY = "yourwhatsapp:sync:last:{}"
CATCH_UP_KEY = "yourwhatsapp:catchup:state"


def get_chat_keys(number: str) -> set[tuple[str, str]]:
	"""(message_id, type) of every stored message of the chat."""
	keys = set()
	for side in ({"type": "Incoming", "from": number}, {"type": "Outgoing", "to": number}):
		rows = frappe.get_all(
			"WhatsApp Message", filters={**side, "message_id": ["is", "set"]}, fields=["message_id", "type"]
		)
		keys.update((row.message_id, row.type) for row in rows)
	return keys


def get_new_messages(number: str, known: set) -> list:
	"""Stored messages of the chat that are not in `known`, oldest first."""
	rows = []
	for side in ({"type": "Incoming", "from": number}, {"type": "Outgoing", "to": number}):
		rows += frappe.get_all(
			"WhatsApp Message",
			filters={**side, "message_id": ["is", "set"]},
			fields=["message_id", "type", "creation", "whatsapp_account"],
			order_by="creation asc",
		)
	return sorted(
		(row for row in rows if (row.message_id, row.type) not in known), key=lambda row: row.creation
	)


def wait_for_new_messages(number: str, known: set) -> list:
	"""New stored messages once the phone has answered; empty if it sent none in time.

	After the first one arrives it waits a little, so the rest of the answer is stored and the
	next request never follows straight on.
	"""
	deadline = time.monotonic() + history.ANSWER_WAIT_SECONDS
	while time.monotonic() < deadline:
		time.sleep(history.POLL_SECONDS)
		frappe.db.rollback()  # end the read snapshot so new rows are visible
		if get_new_messages(number, known):
			time.sleep(random.uniform(*ROUND_PAUSE_SECONDS))
			frappe.db.rollback()
			return get_new_messages(number, known)
	return []


def sync_recent_messages(account: str, number: str) -> int:
	"""Background job: anchor on the newest stored message and walk back until a round brings nothing new.

	The phone only answers with messages before an anchor, so a gap behind the newest message is
	reached from the newest one. Other apps hear how it ended through `whatsapp_history_walk`
	(outcome synced, up_to_date or failed). Returns how many messages were stored.
	"""
	number = normalize_number(number)
	imported = 0
	try:
		anchor = history.get_newest_message(number)
		window_start = anchor and history.get_oldest_message(number).creation
		for _round in range(MAX_ROUNDS if anchor else 0):
			known = get_chat_keys(number)
			history.request_older_messages(account, number, anchor=anchor)
			fresh = wait_for_new_messages(number, known)
			if not fresh:
				break
			imported += len(fresh)
			anchor = fresh[0]
			if anchor.creation <= window_start:
				break
	except Exception as exc:
		history.run_walk_hooks(number, "failed", str(exc))
		raise
	history.run_walk_hooks(number, "synced" if imported else "up_to_date")
	return imported


def request_sync_for_chat(number: str) -> dict:
	"""Queue one throttled catch-up of a chat.

	status: queued, cooldown (one ran lately), running (one is queued or running) or
	unavailable (no stored message or no connected account).
	"""
	number = normalize_number(number)
	anchor = history.get_newest_message(number)
	account = history.get_active_account(anchor.whatsapp_account) if anchor else None
	if not account:
		return {"status": "unavailable"}
	if is_job_enqueued(get_sync_job_id(number)):
		return {"status": "running", "account": account}
	if frappe.cache.get_value(COOLDOWN_KEY.format(number)):
		return {"status": "cooldown", "account": account}
	mark_synced(number)
	frappe.enqueue(
		SYNC_METHOD,
		queue="long",
		timeout=JOB_TIMEOUT_SECONDS,
		enqueue_after_commit=True,
		job_id=get_sync_job_id(number),
		deduplicate=True,
		account=account,
		number=number,
	)
	return {"status": "queued", "account": account}


def get_sync_job_id(number: str) -> str:
	return f"yourwhatsapp|sync|{number}"


def mark_synced(number: str) -> None:
	frappe.cache.set_value(COOLDOWN_KEY.format(number), 1, expires_in_sec=CHAT_COOLDOWN_SECONDS)


def get_recent_chats(days: int) -> list[str]:
	"""Numbers of the chats with a message in the last `days` days, in a fixed order.

	A chat known only by a LID has no phone number to ask the phone about, so it is left out.
	"""
	since = add_days(now_datetime(), -cint(days))
	numbers = set()
	for field, direction, extra in (("from", "Incoming", {"is_lid_sender": 0}), ("to", "Outgoing", {})):
		filters = {"type": direction, "creation": [">=", since], "message_id": ["is", "set"], **extra}
		numbers.update(
			normalize_number(row)
			for row in frappe.get_all("WhatsApp Message", filters=filters, pluck=field)
			if row
		)
	numbers.discard("")
	return sorted(numbers)


def get_catch_up_state() -> dict | None:
	return frappe.cache.get_value(CATCH_UP_KEY)


def save_catch_up_state(state: dict) -> dict:
	state["updated_at"] = time.time()
	frappe.cache.set_value(CATCH_UP_KEY, state, expires_in_sec=CATCH_UP_MEMORY_SECONDS)
	return state


def is_catch_up_active(state: dict | None) -> bool:
	return bool(
		state and state["status"] == "running" and time.time() - state["updated_at"] < CATCH_UP_STALE_SECONDS
	)


def describe_catch_up(state: dict | None) -> dict:
	if not state:
		return {"status": "idle", "total": 0, "processed": 0, "synced": 0, "failed": 0}
	return {
		"status": "stale"
		if state["status"] == "running" and not is_catch_up_active(state)
		else state["status"],
		"total": state["total"],
		"processed": state["processed"],
		"synced": state["synced"],
		"failed": state["failed"],
	}


def queue_catch_up(days: int = CATCH_UP_DAYS) -> dict:
	"""Queue a catch-up of every chat active in the last `days` days, one chat at a time.

	A run that is still alive is left alone; one that stopped (worker restart, no connected
	number) resumes with the chats it had left.
	"""
	state = get_catch_up_state()
	if is_catch_up_active(state):
		return describe_catch_up(state)
	if not state or state["status"] == "done":
		chats = get_recent_chats(days)
		state = {"pending": chats, "total": len(chats), "processed": 0, "synced": 0, "failed": 0}
	state["status"] = "running"
	enqueue_catch_up_step(save_catch_up_state(state))
	return describe_catch_up(state)


def enqueue_catch_up_step(state: dict) -> None:
	if not state["pending"]:
		finish_catch_up(state, "done")
		return
	frappe.enqueue(
		CATCH_UP_METHOD,
		queue="long",
		timeout=JOB_TIMEOUT_SECONDS,
		enqueue_after_commit=True,
		job_id=f"yourwhatsapp|catchup|{state['processed']}",
		deduplicate=True,
	)


def finish_catch_up(state: dict, status: str) -> None:
	state["status"] = status
	save_catch_up_state(state)


def run_catch_up_step() -> None:
	"""Background job: catch up the next chat of the run, pause, then queue the one after it."""
	state = get_catch_up_state()
	if not state or state["status"] != "running" or not state["pending"]:
		return
	number = state["pending"][0]
	save_catch_up_state(state)
	try:
		outcome = catch_up_chat(number)
	except Exception:
		frappe.log_error(title=f"WhatsApp catch-up failed for a chat ending {number[-4:]}")
		outcome = "failed"
	state = get_catch_up_state() or state
	if outcome == "stopped":
		return finish_catch_up(state, "stopped")
	record_catch_up_outcome(state, number, outcome)
	time.sleep(random.uniform(*CHAT_PAUSE_SECONDS))
	enqueue_catch_up_step(state)


def record_catch_up_outcome(state: dict, number: str, outcome: str) -> None:
	state["pending"] = [chat for chat in state["pending"] if chat != number]
	state["processed"] += 1
	if outcome in ("synced", "failed"):
		state[outcome] += 1
	save_catch_up_state(state)


def catch_up_chat(number: str) -> str:
	"""synced, up_to_date, skipped (synced lately), stopped (no connected number) or failed."""
	anchor = history.get_newest_message(number)
	if not anchor:
		return "skipped"
	account = history.get_active_account(anchor.whatsapp_account)
	if not account:
		return "stopped"
	if frappe.cache.get_value(COOLDOWN_KEY.format(number)):
		return "skipped"
	mark_synced(number)
	return "synced" if sync_recent_messages(account, number) else "up_to_date"
