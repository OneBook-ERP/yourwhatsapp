"""Reports on stored WhatsApp messages that need a person to decide, and the re-sync of stored ones."""

import frappe
from frappe.utils import add_days, cint, get_datetime, now_datetime

from yourwhatsapp.yourwhatsapp import history
from yourwhatsapp.yourwhatsapp.routing import normalize_number

RESYNC_DAYS = 30
RESYNC_BATCH_SIZE = 200


@frappe.whitelist()
def find_wrong_direction_pairs() -> list[dict]:
	"""Incoming rows whose message id also exists as an Outgoing row.

	A message typed on the phone that was first stored as Incoming (WhatsApp reported it as not
	ours) gets an Outgoing twin when the phone's history is filled in. Names and ids only; nothing is
	changed or deleted.
	"""
	frappe.only_for("System Manager")
	return frappe.db.sql(
		"""
		select incoming.name as incoming, outgoing.name as outgoing, incoming.message_id as message_id
		from `tabWhatsApp Message` incoming
		join `tabWhatsApp Message` outgoing
			on outgoing.message_id = incoming.message_id and outgoing.type = 'Outgoing'
		where incoming.type = 'Incoming' and ifnull(incoming.message_id, '') != ''
		order by incoming.creation, incoming.name
		""",
		as_dict=True,
	)


def get_resync_candidates(days: int) -> tuple[list, int, int]:
	"""(rows, unfiled, newest) of the last `days` days, oldest first.

	Rows are the messages with no filing at all plus the newest message of each chat, the one that can
	leave a conversation behind. Messages CRM filed under a Lead, Deal or Contact are left as they are.
	"""
	rows = frappe.db.sql(
		"""
		select name, type, `from`, `to`, creation, ifnull(reference_doctype, '') as reference_doctype
		from `tabWhatsApp Message`
		where creation >= %(since)s and ifnull(reference_doctype, '') in ('', 'Conversation')
		order by creation, name
		""",
		{"since": add_days(now_datetime(), -cint(days))},
		as_dict=True,
	)
	newest = {}
	for row in rows:
		newest[normalize_number(row["from"] if row.type == "Incoming" else row.to)] = row.name
	chosen = [row for row in rows if not row.reference_doctype or row.name in newest.values()]
	unfiled = sum(1 for row in chosen if not row.reference_doctype)
	return chosen, unfiled, len(newest)


def get_cursor(row) -> tuple:
	return (row.creation, row.name)


def parse_cursor(text: str) -> tuple:
	creation, _separator, name = text.rpartition("|")
	return (get_datetime(creation), name)


@frappe.whitelist()
def resync_stored_messages(
	dry_run: bool = True, days: int = RESYNC_DAYS, batch_size: int = RESYNC_BATCH_SIZE, after: str | None = None
) -> dict:
	"""File stored messages under their portal conversation and bring the conversations up to date.

	Runs the same `whatsapp_history_message` hooks a recovered message goes through, so nothing is
	sent and no auto-reply or order intake fires. Dry run by default: it only counts. A real run takes
	`batch_size` candidates after the cursor `after`; call it again with the returned `next_after` until
	that is None. Safe to repeat.
	"""
	frappe.only_for("System Manager")
	rows, unfiled, chats = get_resync_candidates(days)
	pending = [row for row in rows if not after or get_cursor(row) > parse_cursor(after)]
	batch = pending[: max(cint(batch_size), 1)]
	result = {
		"dry_run": bool(cint(dry_run)),
		"days": cint(days),
		"candidates": len(rows),
		"unfiled": unfiled,
		"chats": chats,
		"processed": 0,
		"filed": 0,
		"next_after": None,
	}
	if result["dry_run"]:
		return result
	for row in batch:
		history.run_history_hooks(frappe.get_doc("WhatsApp Message", row.name))
		result["processed"] += 1
		result["filed"] += int(
			not row.reference_doctype
			and frappe.db.get_value("WhatsApp Message", row.name, "reference_doctype") == "Conversation"
		)
	if len(batch) < len(pending):
		result["next_after"] = f"{batch[-1].creation}|{batch[-1].name}"
	return result
