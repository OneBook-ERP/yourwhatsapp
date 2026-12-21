"""The names a linked phone keeps for its contacts, read from the relay's local store."""

import frappe
import requests

from yourwhatsapp.yourwhatsapp.relay_client import RelayNotConfigured, relay_settings

REQUEST_TIMEOUT = 15
CACHE_KEY = "yourwhatsapp:phone_contacts"
CACHE_SECONDS = 600
RELAY_WITHOUT_CONTACTS = (404, 405)


def unavailable(reason: str) -> dict:
	return {"available": False, "reason": reason, "contacts": []}


def list_phone_contacts() -> dict:
	"""{available, reason, contacts: [{number, name}]} over every connected number.

	Nothing is requested from WhatsApp: the relay answers from the names its device store already holds.
	A relay without the contacts route, or one that cannot be reached, gives available False and the reason.
	"""
	cached = frappe.cache.get_value(CACHE_KEY)
	if cached:
		return cached
	sessions = frappe.get_all("WhatsApp Account", filters={"status": "Active"}, pluck="session_id")
	if not sessions:
		return unavailable("No WhatsApp number is connected.")
	try:
		base_url, api_key = relay_settings()
		contacts = merge_contacts([fetch_contacts(base_url, api_key, session) for session in sessions])
	except (requests.exceptions.RequestException, RelayNotConfigured, OSError) as error:
		return unavailable(f"The phone contacts could not be read: {error}")
	except RelayWithoutContacts:
		return unavailable("The relay does not list contacts yet: it needs the newer relay build.")
	result = {"available": True, "reason": None, "contacts": contacts}
	frappe.cache.set_value(CACHE_KEY, result, expires_in_sec=CACHE_SECONDS)
	return result


class RelayWithoutContacts(Exception):
	pass


def fetch_contacts(base_url: str, api_key: str, session_id: str) -> list[dict]:
	response = requests.get(
		f"{base_url}/session/{session_id}/contacts", headers={"x-api-key": api_key}, timeout=REQUEST_TIMEOUT
	)
	if response.status_code in RELAY_WITHOUT_CONTACTS:
		raise RelayWithoutContacts
	response.raise_for_status()
	return response.json().get("contacts") or []


def merge_contacts(lists: list[list[dict]]) -> list[dict]:
	"""One entry per number; a name from the phone's address book beats a push name, the first found wins."""
	merged = {}
	for contacts in lists:
		for row in contacts:
			number = row.get("number")
			name = row.get("name") or row.get("push_name") or row.get("business_name") or ""
			rank = 2 if row.get("name") else int(bool(name))
			if number and (number not in merged or rank > merged[number][0]):
				merged[number] = (rank, {"number": number, "name": name})
	return sorted((entry for _rank, entry in merged.values()), key=lambda entry: entry["number"])
