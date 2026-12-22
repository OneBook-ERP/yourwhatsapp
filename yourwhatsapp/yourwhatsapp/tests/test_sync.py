import time
from unittest.mock import MagicMock, patch

import frappe

from yourwhatsapp.yourwhatsapp import history, repair, sync
from yourwhatsapp.yourwhatsapp.tests.test_history import SENT_AT, HistoryTestCase

CUSTOMER = "15557654321"
OTHER = "15557650000"


class SyncTestCase(HistoryTestCase):
	def setUp(self):
		super().setUp()
		self.is_job_enqueued = self._start_patch(patch.object(sync, "is_job_enqueued", return_value=False))
		self.sleep = self._start_patch(patch.object(sync.time, "sleep"))
		self.walk_hooks = self._start_patch(patch.object(history, "run_walk_hooks"))
		self.addCleanup(frappe.cache.delete_keys, "yourwhatsapp:sync:")
		self.addCleanup(frappe.cache.delete_value, sync.CATCH_UP_KEY)
		frappe.cache.delete_keys("yourwhatsapp:sync:")
		frappe.cache.delete_value(sync.CATCH_UP_KEY)

	def _store(self, message_id, at, number=CUSTOMER, **overrides):
		return self._history(message_id=message_id, timestamp=at, from_number=number, **overrides)

	def _store_recent(self, message_id, number=CUSTOMER, days_ago=0, **overrides):
		return self._store(message_id, int(time.time()) - days_ago * 86400, number, **overrides)


class TestSyncRecentMessages(SyncTestCase):
	def setUp(self):
		super().setUp()
		self._store("OLDEST", SENT_AT)
		self._store("NEWEST", SENT_AT + 1000)
		self.request = self._start_patch(patch.object(history, "request_older_messages"))
		self.answers = []
		self._start_patch(patch.object(sync, "wait_for_new_messages", side_effect=self._answer))

	def _answer(self, number, known):
		"""The phone's reply to one request: the next prepared batch is stored, an empty list means silence."""
		batch = self.answers.pop(0) if self.answers else []
		for message_id, at in batch:
			self._store(message_id, at)
		return sync.get_new_messages(number, known)

	def _anchors(self):
		return [call.kwargs["anchor"].message_id for call in self.request.call_args_list]

	def test_it_asks_the_phone_from_the_newest_stored_message(self):
		sync.sync_recent_messages(self.account.name, CUSTOMER)
		self.assertEqual(self._anchors(), ["NEWEST"])

	def test_it_stores_the_gap_with_the_original_times_and_reports_synced(self):
		self.answers = [[("GAP2", SENT_AT + 900), ("GAP1", SENT_AT + 800)], []]
		stored = sync.sync_recent_messages(self.account.name, CUSTOMER)
		self.assertEqual(stored, 2)
		self.assertEqual(
			frappe.db.get_value("WhatsApp Message", {"message_id": "GAP1"}, "creation"),
			history.to_system_datetime(SENT_AT + 800),
		)
		self.walk_hooks.assert_called_once_with(CUSTOMER, "synced")

	def test_it_walks_back_from_the_oldest_new_message_of_each_round(self):
		self.answers = [[("GAP2", SENT_AT + 900), ("GAP1", SENT_AT + 800)], [("GAP0", SENT_AT + 700)], []]
		sync.sync_recent_messages(self.account.name, CUSTOMER)
		self.assertEqual(self._anchors(), ["NEWEST", "GAP1", "GAP0"])

	def test_it_stops_when_a_round_brings_nothing_new(self):
		sync.sync_recent_messages(self.account.name, CUSTOMER)
		self.request.assert_called_once()
		self.walk_hooks.assert_called_once_with(CUSTOMER, "up_to_date")

	def test_it_stops_after_the_maximum_number_of_rounds(self):
		self.answers = [[(f"GAP{n}", SENT_AT + 900 - n)] for n in range(sync.MAX_ROUNDS + 3)]
		sync.sync_recent_messages(self.account.name, CUSTOMER)
		self.assertEqual(self.request.call_count, sync.MAX_ROUNDS)

	def test_it_stops_once_the_walk_reaches_the_oldest_stored_message(self):
		self.answers = [[("GAP1", SENT_AT - 50)], [("TOOFAR", SENT_AT - 90)]]
		sync.sync_recent_messages(self.account.name, CUSTOMER)
		self.request.assert_called_once()

	def test_a_message_the_phone_repeats_is_not_stored_twice(self):
		self.answers = [[("NEWEST", SENT_AT + 1000), ("GAP1", SENT_AT + 800)], []]
		self.assertEqual(sync.sync_recent_messages(self.account.name, CUSTOMER), 1)
		self.assertEqual(frappe.db.count("WhatsApp Message", {"message_id": "NEWEST"}), 1)

	def test_a_phone_typed_message_is_stored_outgoing_without_side_effects(self):
		self._store("TYPED1", SENT_AT + 800, from_me=True)
		self.assertEqual(
			frappe.db.get_value("WhatsApp Message", {"message_id": "TYPED1"}, "type"), "Outgoing"
		)
		self.enqueue_mock.assert_not_called()

	def test_a_failing_request_is_reported_and_raised(self):
		self.request.side_effect = frappe.ValidationError("Relay not reachable")
		with self.assertRaises(frappe.ValidationError):
			sync.sync_recent_messages(self.account.name, CUSTOMER)
		self.walk_hooks.assert_called_once_with(CUSTOMER, "failed", "Relay not reachable")

	def test_a_chat_with_no_stored_message_asks_nothing(self):
		self.assertEqual(sync.sync_recent_messages(self.account.name, "15550009999"), 0)
		self.request.assert_not_called()

	def test_the_number_is_normalised(self):
		sync.sync_recent_messages(self.account.name, "+1 555 765 4321")
		self.assertEqual(self._anchors(), ["NEWEST"])


class TestRequestWithAnAnchor(SyncTestCase):
	def test_the_relay_is_asked_for_messages_before_the_given_anchor(self):
		self._store("OLDEST", SENT_AT)
		self._store("NEWEST", SENT_AT + 1000)
		with (
			patch.object(history, "relay_settings", return_value=("http://relay", "key")),
			patch("requests.post", return_value=MagicMock(status_code=202)) as post,
		):
			result = history.request_older_messages(
				self.account.name, CUSTOMER, anchor=history.get_newest_message(CUSTOMER)
			)
		self.assertEqual(result, {"anchor": "NEWEST"})
		body = post.call_args.kwargs["json"]
		self.assertEqual(
			(body["message_id"], body["timestamp"], body["from_me"]), ("NEWEST", SENT_AT + 1000, False)
		)

	def test_the_newest_and_oldest_anchors_come_from_either_direction(self):
		self._store("OLDEST", SENT_AT)
		self._store("TYPED", SENT_AT + 1000, from_me=True)
		self.assertEqual(history.get_oldest_message(CUSTOMER).message_id, "OLDEST")
		newest = history.get_newest_message(CUSTOMER)
		self.assertEqual((newest.message_id, newest.type), ("TYPED", "Outgoing"))


class TestWaitForNewMessages(SyncTestCase):
	def test_it_returns_as_soon_as_a_new_message_has_arrived(self):
		self._store("KNOWN", SENT_AT)
		known = sync.get_chat_keys(CUSTOMER)

		def phone_answers(*_args):
			self._store("FRESH", SENT_AT - 10)

		with patch.object(frappe.db, "rollback", side_effect=phone_answers):
			fresh = sync.wait_for_new_messages(CUSTOMER, known)
		self.assertEqual([row.message_id for row in fresh], ["FRESH"])

	def test_it_pauses_after_the_answer_so_requests_never_come_in_a_burst(self):
		self._store("KNOWN", SENT_AT)
		known = sync.get_chat_keys(CUSTOMER)
		calls = []

		def phone_answers():
			calls.append(1)
			if len(calls) == 1:
				self._store("FRESH1", SENT_AT - 10)
			if len(calls) == 2:
				self._store("FRESH2", SENT_AT - 20)

		with patch.object(frappe.db, "rollback", side_effect=phone_answers):
			fresh = sync.wait_for_new_messages(CUSTOMER, known)
		self.assertEqual([row.message_id for row in fresh], ["FRESH2", "FRESH1"])
		low, high = sync.ROUND_PAUSE_SECONDS
		self.assertTrue(low <= self.sleep.call_args.args[0] <= high)

	def test_it_gives_up_when_the_phone_stays_silent(self):
		self._store("KNOWN", SENT_AT)
		known = sync.get_chat_keys(CUSTOMER)
		with patch.object(history, "ANSWER_WAIT_SECONDS", 0.05), patch.object(frappe.db, "rollback"):
			self.assertEqual(sync.wait_for_new_messages(CUSTOMER, known), [])


class TestRequestSyncForChat(SyncTestCase):
	def setUp(self):
		super().setUp()
		self._store("NEWEST", SENT_AT)

	def test_the_first_ask_queues_a_background_job_for_the_chat(self):
		result = sync.request_sync_for_chat("+1 555 765 4321")
		self.assertEqual(result, {"status": "queued", "account": self.account.name})
		call = self.enqueue_mock.call_args
		self.assertEqual(call.args[0], sync.SYNC_METHOD)
		self.assertEqual(call.kwargs["number"], CUSTOMER)
		self.assertEqual(call.kwargs["account"], self.account.name)
		self.assertTrue(call.kwargs["deduplicate"])
		self.assertEqual(call.kwargs["job_id"], f"yourwhatsapp|sync|{CUSTOMER}")

	def test_a_second_ask_within_the_cooldown_queues_nothing(self):
		sync.request_sync_for_chat(CUSTOMER)
		self.assertEqual(sync.request_sync_for_chat(CUSTOMER)["status"], "cooldown")
		self.enqueue_mock.assert_called_once()

	def test_a_job_already_queued_is_not_queued_again(self):
		self.is_job_enqueued.return_value = True
		self.assertEqual(sync.request_sync_for_chat(CUSTOMER)["status"], "running")
		self.enqueue_mock.assert_not_called()

	def test_an_unknown_chat_is_unavailable(self):
		self.assertEqual(sync.request_sync_for_chat("15550009999"), {"status": "unavailable"})

	def test_no_connected_number_is_unavailable(self):
		frappe.db.set_value("WhatsApp Account", {"status": "Active"}, "status", "Disconnected")
		self.assertEqual(sync.request_sync_for_chat(CUSTOMER), {"status": "unavailable"})
		self.enqueue_mock.assert_not_called()


class TestCatchUpAllChats(SyncTestCase):
	def setUp(self):
		super().setUp()
		self._store_recent("R1")
		self._store_recent("R2", OTHER, days_ago=3)
		self._store_recent("OLD", "15557659999", days_ago=60)
		self._store_recent("LID", "99900011122233", from_lid=True)
		self.real_chats = sync.get_recent_chats
		self._start_patch(patch.object(sync, "get_recent_chats", return_value=[OTHER, CUSTOMER]))

	def _step_ids(self):
		return [call.kwargs["job_id"] for call in self.enqueue_mock.call_args_list]

	def test_the_recent_chats_are_those_with_a_message_in_the_last_days_leaving_out_lid_only_ones(self):
		chats = self.real_chats(14)
		self.assertIn(CUSTOMER, chats)
		self.assertIn(OTHER, chats)
		self.assertNotIn("15557659999", chats)
		self.assertNotIn("99900011122233", chats)
		self.assertIn("15557659999", self.real_chats(90))

	def test_it_queues_the_recent_chats_one_job_at_a_time(self):
		state = sync.queue_catch_up(days=14)
		self.assertEqual((state["status"], state["total"]), ("running", 2))
		self.assertEqual(sync.get_catch_up_state()["pending"], [OTHER, CUSTOMER])
		self.assertEqual(self.enqueue_mock.call_args.args[0], sync.CATCH_UP_METHOD)

	def test_asking_again_while_it_runs_queues_no_second_job(self):
		sync.queue_catch_up()
		self.enqueue_mock.reset_mock()
		self.assertEqual(sync.queue_catch_up()["status"], "running")
		self.enqueue_mock.assert_not_called()

	def test_a_stopped_run_resumes_with_the_chats_it_had_left(self):
		sync.queue_catch_up()
		state = sync.get_catch_up_state()
		state.update(pending=[CUSTOMER], processed=1)
		sync.save_catch_up_state(state)
		with patch.object(sync.time, "time", return_value=time.time() + sync.CATCH_UP_STALE_SECONDS + 5):
			self.assertEqual(sync.describe_catch_up(sync.get_catch_up_state())["status"], "stale")
			self.enqueue_mock.reset_mock()
			sync.queue_catch_up()
		self.assertEqual(sync.get_catch_up_state()["pending"], [CUSTOMER])
		self.assertEqual(self._step_ids(), ["yourwhatsapp|catchup|1"])

	def test_a_step_catches_up_one_chat_pauses_and_queues_the_next(self):
		sync.queue_catch_up()
		self.enqueue_mock.reset_mock()
		with patch.object(sync, "sync_recent_messages", return_value=3) as run:
			sync.run_catch_up_step()
		run.assert_called_once_with(self.account.name, OTHER)
		state = sync.get_catch_up_state()
		self.assertEqual((state["pending"], state["processed"], state["synced"]), ([CUSTOMER], 1, 1))
		low, high = sync.CHAT_PAUSE_SECONDS
		self.assertTrue(low <= self.sleep.call_args.args[0] <= high)
		self.assertEqual(self._step_ids(), ["yourwhatsapp|catchup|1"])

	def test_the_last_step_marks_the_run_done_and_queues_nothing(self):
		sync.queue_catch_up()
		with patch.object(sync, "sync_recent_messages", return_value=0):
			sync.run_catch_up_step()
			self.enqueue_mock.reset_mock()
			sync.run_catch_up_step()
		self.assertEqual(sync.describe_catch_up(sync.get_catch_up_state())["status"], "done")
		self.enqueue_mock.assert_not_called()

	def test_a_chat_synced_a_moment_ago_is_skipped(self):
		sync.queue_catch_up()
		sync.mark_synced(OTHER)
		with patch.object(sync, "sync_recent_messages") as run:
			sync.run_catch_up_step()
		run.assert_not_called()
		self.assertEqual(sync.get_catch_up_state()["pending"], [CUSTOMER])

	def test_one_failing_chat_does_not_stop_the_run(self):
		sync.queue_catch_up()
		with patch.object(sync, "sync_recent_messages", side_effect=frappe.ValidationError("relay down")):
			sync.run_catch_up_step()
		state = sync.get_catch_up_state()
		self.assertEqual((state["status"], state["failed"], state["pending"]), ("running", 1, [CUSTOMER]))

	def test_no_connected_number_stops_the_run_with_the_chats_kept(self):
		sync.queue_catch_up()
		frappe.db.set_value("WhatsApp Account", {"status": "Active"}, "status", "Disconnected")
		self.enqueue_mock.reset_mock()
		sync.run_catch_up_step()
		state = sync.get_catch_up_state()
		self.assertEqual((state["status"], state["pending"]), ("stopped", [OTHER, CUSTOMER]))
		self.enqueue_mock.assert_not_called()

	def test_a_finished_run_starts_afresh_next_time(self):
		sync.queue_catch_up()
		state = sync.get_catch_up_state()
		state.update(pending=[], status="done")
		sync.save_catch_up_state(state)
		self.assertEqual(sync.queue_catch_up()["total"], 2)


class TestWrongDirectionPairs(SyncTestCase):
	def test_an_incoming_row_with_an_outgoing_twin_is_listed_by_name(self):
		wrong = self._store("TWIN1", SENT_AT)["name"]
		twin = self._store("TWIN1", SENT_AT, from_me=True)["name"]
		self._store("FINE1", SENT_AT + 5)
		pairs = repair.find_wrong_direction_pairs()
		mine = [pair for pair in pairs if pair["message_id"] == "TWIN1"]
		self.assertEqual(mine, [{"incoming": wrong, "outgoing": twin, "message_id": "TWIN1"}])
		self.assertFalse([pair for pair in pairs if pair["message_id"] == "FINE1"])

	def test_the_report_changes_nothing(self):
		self._store("TWIN2", SENT_AT)
		self._store("TWIN2", SENT_AT, from_me=True)
		before = frappe.db.count("WhatsApp Message", {"message_id": "TWIN2"})
		repair.find_wrong_direction_pairs()
		self.assertEqual(frappe.db.count("WhatsApp Message", {"message_id": "TWIN2"}), before)


class TestResyncStoredMessages(SyncTestCase):
	def setUp(self):
		super().setUp()
		self.hooks = self._start_patch(patch.object(history, "run_history_hooks"))

	def _candidates(self):
		return {row.name for row in repair.get_resync_candidates(30)[0]}

	def _run(self, **values):
		self.hooks.reset_mock()
		result = repair.resync_stored_messages(dry_run=False, **values)
		return result, [call.args[0].name for call in self.hooks.call_args_list]

	def test_a_dry_run_counts_the_unfiled_messages_and_runs_nothing(self):
		first = self._store_recent("RS1")["name"]
		second = self._store_recent("RS2", from_me=True)["name"]
		self.hooks.reset_mock()
		result = repair.resync_stored_messages()
		self.assertTrue(result["dry_run"])
		self.assertEqual(result["processed"], 0)
		self.assertGreaterEqual(result["unfiled"], 2)
		self.assertLessEqual({first, second}, self._candidates())
		self.hooks.assert_not_called()

	def test_a_real_run_gives_every_candidate_to_the_history_hooks(self):
		first = self._store_recent("RS3")["name"]
		second = self._store_recent("RS4", from_me=True)["name"]
		result, handled = self._run(batch_size=10000)
		self.assertLessEqual({first, second}, set(handled))
		self.assertEqual(result["processed"], len(handled))
		self.assertIsNone(result["next_after"])

	def test_a_message_that_crm_filed_under_a_contact_is_left_alone(self):
		name = self._store_recent("RS5")["name"]
		frappe.db.set_value("WhatsApp Message", name, "reference_doctype", "Contact")
		self.assertNotIn(name, self._candidates())

	def test_a_message_older_than_the_window_is_left_alone(self):
		name = self._store_recent("RS6", days_ago=40)["name"]
		self.assertNotIn(name, self._candidates())

	def test_only_the_newest_message_of_a_filed_chat_is_taken_again(self):
		older = self._store_recent("RS7", number=OTHER, days_ago=2)["name"]
		newest = self._store_recent("RS8", number=OTHER, days_ago=1)["name"]
		for name in (older, newest):
			frappe.db.set_value("WhatsApp Message", name, {"reference_doctype": "Conversation", "reference_name": "x"})
		self.assertIn(newest, self._candidates())
		self.assertNotIn(older, self._candidates())

	def test_a_run_in_small_batches_walks_through_every_candidate_and_ends(self):
		names = {self._store_recent(f"RS9{i}", days_ago=0)["name"] for i in range(3)}
		seen, after = set(), None
		for _step in range(1000):
			result, handled = self._run(batch_size=2, after=after)
			seen.update(handled)
			after = result["next_after"]
			if not after:
				break
		self.assertIsNone(after)
		self.assertLessEqual(names, seen)

	def test_repeating_a_run_stores_nothing_and_sends_nothing(self):
		self._store_recent("RS10")
		before = frappe.db.count("WhatsApp Message")
		self._run(batch_size=10000)
		self._run(batch_size=10000)
		self.assertEqual(frappe.db.count("WhatsApp Message"), before)
		self.enqueue_mock.assert_not_called()
		self.sendmail_mock.assert_not_called()
