"""Deterministic external service stream and read contracts."""

from pathlib import Path
import json
import sys
import threading
import unittest
from unittest.mock import Mock, patch

EXT = Path(__file__).resolve().parents[1]
for path in (EXT, EXT.parents[1] / "core"):
    if str(path) not in sys.path:
        sys.path.insert(0, str(path))

from openmate_core.backend import BackendError, CredentialsExpired, IdentityProof, SendRejected
from openmate_feishu.external.backend import ExternalBackend, _translate_write_error
from openmate_feishu.external.client import EVENT_OPEN, ExternalClientError
from openmate_feishu.external.normalize import normalize_message


class _Meta:
    def __init__(self):
        self.values = {}
        self.writes = []

    def meta_get(self, key):
        return self.values.get(key, "")

    def meta_set(self, key, value):
        self.values[key] = value
        self.writes.append(value)

    def get_chat(self, chat_id):
        return None

    def message(self, chat_id, message_id):
        return None

    def find_message(self, message_id):
        return None


def _frame(kind, seq, payload):
    return kind, str(seq), json.dumps(payload)


def _ready(seq=1, state="live", stream="stream-one", user="U1", tenant="T1", slot="primary"):
    return _frame("ready", seq, {"user_id": user, "tenant_id": tenant, "account_slot": slot,
                                 "upstream_state": state, "stream_id": stream})


def _message(seq, mid, kind="message.upserted", **extra):
    return _frame(kind, seq, {"chat_id": "G", "message_id": mid, "message": {
        "id": mid, "chat_id": "G", "position": seq, "type": "TEXT", "text": "！示例", **extra,
    }})


class ExternalStreamTest(unittest.TestCase):
    def setUp(self):
        self.now = 10.0
        self.store = _Meta()
        self.backend, self.client = self.make_backend()
        self.backend._remember_chat_meta("G", {"kind": "group", "topic_mode": False})

    def make_backend(self, *, url="http://127.0.0.1:9090", user="U1", tenant="T1", slot="primary"):
        backend = ExternalBackend({"hub_url": url, "hub_account": slot}, clock=lambda: self.now)
        backend.attach_store(self.store)
        client = Mock()
        proof = IdentityProof(user, tenant, slot, user, bootstrapped=True)
        backend._require_client = Mock(return_value=client)
        backend.verify_identity = Mock(return_value=proof)
        backend._ask_capabilities = Mock()  # (asked once as each stream starts: these count what comes after)
        backend._set_bound(proof)
        self.addCleanup(backend.close)
        return backend, client

    def listen(self, frames, *, backend=None, client=None, receive=None, link=None):
        backend = self.backend if backend is None else backend
        client = self.client if client is None else client
        stop = threading.Event()
        client.events.return_value = iter(frames)
        try:
            backend.listen_with_recall(receive or Mock(), link or Mock(), stop, Mock())
        finally:
            stop.set()

    def test_metadata_views_keep_or_replace_the_cache_without_an_extra_read(self):
        self.client.get_json.return_value = {"id": "G", "kind": "group", "topic_mode": False}
        meta = {"kind": "group", "topic_mode": False, "name": "group"}
        received = []
        self.listen([
            _ready(), _frame("conversation.updated", 2, {"chat_id": "G", "meta": meta}),
            _message(3, "first"),
            _frame("conversation.updated", 4, {"chat_id": "G", "meta": meta, "meta_changed": False}),
            _message(5, "second"),
            _frame("conversation.updated", 6, {"chat_id": "G", "meta": {**meta, "topic_mode": True},
                                                "meta_changed": True}),
            _message(7, "topic"),
        ], receive=lambda m: received.append(m.placement))
        self.assertEqual(received, ["chat", "chat", ""])
        self.client.get_json.assert_not_called()

        self.listen([_ready(7), _frame("conversation.updated", 8, {"chat_id": "G"}), _message(9, "after")])
        self.client.get_json.assert_called_once_with("/v1/conversations/G")

    def test_thread_changes_send_targets_and_unknown_roots_or_fall_back(self):
        scoped = self.backend.on_threads_changed = Mock()
        resync = self.backend.on_resync_required = Mock()
        payload = {"reason": "thread_cards", "threads": [
            {"root_id": "known", "chat_id": "G"}, {"root_id": "known"},
            {"root_id": "unknown"}, {"root_id": "unknown"},
        ]}
        self.listen([_ready(), _frame("conversation.updated", 2, payload),
                     _frame("conversation.updated", 3, {"reason": "thread_cards"})])
        scoped.assert_called_once_with([("G", "known")], ["unknown"])
        resync.assert_called_once_with("thread_cards")
        self.backend.on_threads_changed = None
        self.listen([_ready(3), _frame("conversation.updated", 4, payload)])
        self.assertEqual(resync.call_count, 2)

    def test_ready_while_reconnecting_reports_down_until_live_identity_is_checked(self):
        states = []
        def link(state, reason):
            states.append((state, reason, self.backend.verify_identity.call_count))

        self.listen([_ready(state="reconnecting"), _frame("upstream.state", 2, {"state": "live"})], link=link)
        self.assertEqual(states, [("down", "外部服务上游链路状态：reconnecting", 1), ("up", "", 2)])

    def test_cursor_holds_a_failed_frame_and_skips_it_after_three_attempts(self):
        calls = []
        resync = self.backend.on_resync_required = Mock()

        def receive(msg):
            calls.append((msg.id, self.backend._last_event_id))
            if msg.id == "bad":
                raise RuntimeError("storage failed")

        frames = [_ready(), _message(2, "bad"), _message(3, "good")]
        for _ in range(2):
            with self.assertRaises(RuntimeError):
                self.listen(frames, receive=receive)
            self.assertEqual(self.backend._last_event_id, "1")
        self.listen(frames, receive=receive)
        self.assertEqual(calls, [("bad", "1"), ("bad", "1"), ("bad", "1"), ("good", "2")])
        self.assertEqual(self.backend._last_event_id, "3")
        resync.assert_called_once_with("frame_failed")

    def test_cursor_expiry_replays_from_new_stream_and_deleted_read_failure_is_retried(self):
        self.listen([_ready(100)])
        self.backend._fetch_message_detail_status = Mock(side_effect=[("error", None), ("not_found", None)])
        resync = self.backend.on_resync_required = Mock()
        frames = [_ready("", stream="stream-two"), _frame("resync_required", 1, {"reason": "cursor_expired"}),
                  _frame("message.deleted", 2, {"chat_id": "G", "message_id": "gone"})]
        with self.assertRaises(BackendError):
            self.listen(frames)
        self.assertEqual(self.backend._last_event_id, "1")
        self.assertEqual(self.client.events.call_args.kwargs["last_event_id"], "100")
        self.assertEqual(self.client.events.call_args.kwargs["headers"], {"X-OpenMate-Event-Stream": "stream-one"})
        history = self.backend.on_history = Mock()
        self.listen([_ready(1, stream="stream-two"), frames[-1]])
        history.assert_called_once()
        self.assertEqual(history.call_args.args[0][0].security_state, "deleted")
        self.assertEqual(self.backend._last_event_id, "2")
        resync.assert_called_once_with("cursor_expired")

    def test_cursor_flushes_on_disconnect_and_close_and_respects_binding_scope(self):
        def frames():
            yield _ready()
            yield _message(2, "two")
            self.assertEqual(len(self.store.writes), 1)
            self.now += 2
            yield _message(3, "three")
            self.assertEqual(len(self.store.writes), 2)
            yield _message(4, "four")
            self.assertEqual(len(self.store.writes), 2)

        self.listen(frames())
        self.assertEqual(len(self.store.writes), 3)
        self.backend.close()
        for binding, last_id in (({}, "4"), ({"url": "http://127.0.0.1:9091"}, ""),
                                 ({"user": "U2"}, ""), ({"tenant": "T2"}, ""), ({"slot": "2"}, "")):
            with self.subTest(binding=binding):
                backend, client = self.make_backend(**binding)
                self.listen([], backend=backend, client=client)
                self.assertEqual(client.events.call_args.kwargs["last_event_id"], last_id)
        backend, client = self.make_backend()
        backend._remember_chat_meta("G", {"kind": "group", "topic_mode": False})

        def closing():
            yield _ready(4)
            yield _message(5, "last")
            yield _message(6, "latest")
            backend.close()

        self.listen(closing(), backend=backend, client=client)
        next_backend, next_client = self.make_backend()
        self.listen([], backend=next_backend, client=next_client)
        self.assertEqual(next_client.events.call_args.kwargs["last_event_id"], "6")
        next_backend.logout()
        new_backend, new_client = self.make_backend()
        self.listen([], backend=new_backend, client=new_client)
        self.assertEqual(new_client.events.call_args.kwargs["last_event_id"], "")

    def test_rebinding_clears_old_cursor_and_unverified_frames_cannot_advance(self):
        self.listen([_ready(20)])
        self.backend._set_bound(IdentityProof("U2", "T1", "primary", "U2", bootstrapped=True))
        other, client = self.make_backend()
        self.listen([], backend=other, client=client)
        self.assertEqual(client.events.call_args.kwargs["last_event_id"], "")
        with self.assertRaises(CredentialsExpired):
            self.listen([(EVENT_OPEN, "", ""), _message(30, "unverified"), _ready(user="U2")],
                        backend=other, client=client)
        self.assertEqual(other._last_event_id, "")

    def test_history_and_edits_stay_out_of_the_live_callback(self):
        live = Mock()
        history = self.backend.on_history_checked = Mock()
        self.listen([_ready(), _message(2, "history", "message.history"),
                     _frame("message.superseded", 3, {"chat_id": "G", "message_id": "edit"}),
                     _message(4, "edit", edited=True), _message(5, "live")], receive=live)
        self.assertEqual([call.args[0][0].id for call in history.call_args_list], ["history", "edit"])
        self.assertEqual([call.kwargs["origin"] for call in history.call_args_list], ["history_backfill", "edit_update"])
        self.assertTrue(all(call.kwargs["live"] is False for call in history.call_args_list))
        live.assert_called_once()
        self.assertEqual(live.call_args.args[0].id, "live")
        self.client.get_json.assert_not_called()

    def test_rich_parts_share_newlines_and_protect_quoted_code_and_titled_posts(self):
        base = {"id": "M", "chat_id": "G", "type": "POST", "text": "@Me！quotecode"}
        parts = [{"kind": "at", "text": "@Me", "ref_id": "U1"},
                 {"kind": "text", "text": "\n"},
                 {"kind": "quote", "text": "！quote"},
                 {"kind": "text", "text": "\n\n"},
                 {"kind": "code_block", "text": "code", "lang": "py"}]
        quote = normalize_message({**base, "parts": parts}, bound_user_id="U1")
        self.assertEqual(quote.text, base["text"], "as the service gave it: never put together anew")
        self.assertEqual(quote.text_after_mentions, "！quote\n\ncode")
        self.assertTrue(quote.starts_quoted)
        self.assertTrue(quote.has_code)
        code = normalize_message({**base, "parts": parts[-1:], "title": "Title"}, bound_user_id="U1")
        self.assertEqual(code.title, "Title")
        self.assertEqual(code.text, base["text"])
        titled = normalize_message({**base, "text": "", "title": "Title", "parts": [{"kind": "text", "text": "/stop"}]},
                                   bound_user_id="U1")
        self.assertEqual(titled.text, "Title\n/stop", "an article, not a command")
        self.assertEqual(normalize_message({**base, "text": "", "parts": parts}, bound_user_id="U1").text,
                         "@Me\n！quote\n\ncode")
        self.assertTrue(code.starts_code)
        self.assertIsNone(code.text_after_mentions)

    def test_thread_history_exposes_partial_sync_and_defaults_to_ready(self):
        self.client.get_json.side_effect = [{"items": [], "synced": False}, {"items": []}]
        self.assertEqual(self.backend.thread_history_page("G", "root")["sync_state"], "partial")
        self.assertEqual(self.backend.thread_history_page("G", "root")["sync_state"], "ready")

    def test_scoped_mention_history_discards_out_of_scope_hits_from_an_older_service(self):
        other = {"id": "wrong-chat", "chat_id": "O", "sender_id": "U2"}
        wrong_sender = {"id": "wrong-sender", "chat_id": "G", "sender_id": "U3"}
        match = {"id": "ok", "chat_id": "G", "sender_id": "U2"}
        self.client.post_json.return_value = {
            "items": [other, wrong_sender, match], "has_more": True, "next_cursor": "opaque",
        }
        result = self.backend.search_messages("", chat="G", sender="U2", at_user="U1")
        self.assertEqual([hit["id"] for hit in result["hits"]], ["ok"])
        self.assertTrue(result["more"])
        self.assertTrue(result["next"])

    def test_a_roster_that_changed_while_it_was_read_is_read_again_from_its_first_page(self):
        first = {"items": [{"id": "U1", "name": "一"}], "has_more": True, "next_cursor": "c1"}
        gone = ExternalClientError(409, "CURSOR_EXPIRED", "changed")
        self.client.get_json.side_effect = [first, gone, first, {"items": [{"id": "U2", "name": "二"}]}]
        self.assertEqual([m["id"] for m in self.backend.chat_members("G")], ["U1", "U2"])
        self.backend._members_cache.clear()
        self.client.get_json.side_effect = [first, gone, first, gone]
        with self.assertRaises(BackendError) as caught:
            self.backend.chat_members("G")
        self.assertEqual(caught.exception.kind, "unreachable")

    def test_what_kept_a_write_from_starting_says_whether_it_may_pass(self):
        for status, code, again in ((503, "UPSTREAM_ERROR", True), (403, "REJECTED", False), (404, "NOT_FOUND", False),
                                    (409, "IDENTITY_MISMATCH", False), (409, "CURSOR_EXPIRED", True)):
            with self.subTest(code=code):
                self.backend._members_cache.clear()
                self.client.get_json.side_effect = ExternalClientError(status, code, "")
                with self.assertRaises(SendRejected) as caught:
                    self.backend._members_for_mentions("G", "group")
                self.assertEqual((caught.exception.unsent, caught.exception.transient), (True, again))
                self.client.get_json.side_effect = ExternalClientError(status, code, "")
                if code != "NOT_FOUND":
                    with self.assertRaises(SendRejected) as caught:
                        self.backend._inspect_reply_target("G", "M")
                    self.assertEqual((caught.exception.unsent, caught.exception.transient), (True, again))
        refused = _translate_write_error(ExternalClientError(409, "TARGET_UNVERIFIED", ""))
        self.assertEqual((type(refused), refused.unsent, refused.transient), (SendRejected, True, True))
        other = _translate_write_error(ExternalClientError(409, "IDENTITY_MISMATCH", ""))
        self.assertEqual((type(other), other.unsent), (SendRejected, False))

    def test_metadata_roster_and_user_caches_share_a_capacity_limit(self):
        self.client.get_json.return_value = {"items": [{"id": "U1", "name": "User"}]}
        with patch("openmate_feishu.external.backend.CACHE_MAX", 2):
            for i in range(3):
                chat, user = "G%d" % i, "U%d" % i
                self.backend._remember_chat_meta(chat, {"kind": "group"})
                self.backend.chat_members(chat)
                self.backend._fetch_user(user, chat)
        self.assertEqual(list(self.backend._chat_meta), ["G1", "G2"])
        self.assertEqual(list(self.backend._members_cache), ["G1", "G2"])
        self.assertEqual(list(self.backend._user_cache), [("U1", "G1"), ("U2", "G2")])
