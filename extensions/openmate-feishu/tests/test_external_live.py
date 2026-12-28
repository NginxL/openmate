"""The external backend on live traffic: where an /agent reply goes (a direct chat, a group's main stream, a thread,
a topic group), the marks on the user's own request, and a message a history read stored before its push came.

Everything goes to a fake protocol v1 server on 127.0.0.1; no service and no account is involved."""

from __future__ import annotations

import json
import os
import sys
import threading
import time
import unittest
from unittest import mock
import urllib.parse

HERE = os.path.dirname(os.path.abspath(__file__))
if HERE not in sys.path:
    sys.path.insert(0, HERE)

import test_external_phase_2d as fixture  # noqa: E402 (sets sys.path; a module, so its tests are not run twice)

from openmate_core import agent as agentmod  # noqa: E402
from openmate_core import tools as toolmod  # noqa: E402
from openmate_core import write_gate  # noqa: E402
from openmate_core.backend import BackendError, Chat, Message, SendRejected  # noqa: E402
from openmate_core.wire import RPCError  # noqa: E402
from openmate_feishu.external import backend as external  # noqa: E402
from openmate_feishu.external import write_guard  # noqa: E402


def _until(check, timeout=5.0):
    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        if check():
            return True
        time.sleep(0.01)
    return bool(check())


class _Base(unittest.TestCase):
    """The Phase 2D fixture (server, backend, app), with a server that also takes reactions."""

    _make_backend_and_app = fixture.ExternalPhase2DTest._make_backend_and_app
    tearDown = fixture.ExternalPhase2DTest.tearDown

    def setUp(self):
        fixture.ExternalPhase2DTest.setUp(self)
        srv, self.react_status, self.react_delay, self.hide_readback = self.srv, 200, 0.0, False
        test, base = self, srv._httpd.RequestHandlerClass

        class Handler(base):
            def _reaction(self, active):
                url = urllib.parse.urlsplit(self.path)
                parts = [urllib.parse.unquote(p) for p in url.path.split("/")]  # ["", v1, messages, id, reactions, key]
                if len(parts) < 5 or parts[2] != "messages" or parts[4] != "reactions":
                    return False
                if not self._auth(write=True):
                    return True
                n = int(self.headers.get("Content-Length") or "0")
                body = json.loads((self.rfile.read(n) if n else b"{}") or b"{}")
                key = body.get("key") if active else parts[5]
                time.sleep(test.react_delay)
                with srv.lock:
                    srv.write_requests.append({"method": "POST" if active else "DELETE", "path": url.path, "key": key})
                    if test.react_status == 200:
                        kept = [r for r in srv.reactions.get(parts[3], []) if r["key"] != key]
                        srv.reactions[parts[3]] = kept + ([{"key": key, "count": 1, "mine": True}] if active else [])
                if test.react_status != 200:
                    self._send_json(test.react_status, {"error": {"code": "UPSTREAM_ERROR", "message": "no"}})
                else:
                    self._send_json(200, {"added": active})
                return True

            def do_POST(self):
                if not self._reaction(True):
                    base.do_POST(self)

            def do_DELETE(self):
                if not self._reaction(False):
                    self._send_json(404, {"error": {"code": "NOT_FOUND", "message": self.path}})

            def do_GET(self):
                parts = self.path.split("?")[0].split("/")
                if len(parts) == 5 and parts[4] == "reactions":
                    with srv.lock:
                        items = [] if test.hide_readback else list(srv.reactions.get(parts[3], []))
                    return self._send_json(200, {"items": items})
                base.do_GET(self)

        srv._httpd.RequestHandlerClass = Handler
        srv.conversations = {
            "DM": {"id": "DM", "kind": "dm", "name": "Bob", "peer_id": "U200", "topic_mode": False},
            "G": {"id": "G", "kind": "group", "name": "Team", "topic_mode": False, "member_count": 3},
            "T": {"id": "T", "kind": "group", "name": "Topics", "topic_mode": True, "member_count": 3},
        }
        self.b, self.app = self._make_backend_and_app(write_mode="controlled_auto")
        for c in srv.conversations.values():
            self.app.store.upsert_chat(Chat(id=c["id"], kind=c["kind"], name=c["name"], topic=c["topic_mode"],
                                            members=c.get("member_count", 0), peer_id=c.get("peer_id", "")))

    def remote(self, mid, chat, *, mine=True, text="！你好", **kw):
        """A message as the service has it, known to the server."""
        d = {"id": mid, "chat_id": chat, "sender_id": "U100" if mine else "U200", "position": 5, "type": "TEXT",
             "text": text, "at": self.now - 5, "edited": False, "root_id": "", "thread_id": "", "parent_id": "",
             "thread_position": None, "placement": "", **kw}
        self.srv.messages[mid] = d
        return d

    def live(self, d):
        """The same message heard over the event stream, as the core is handed it."""
        got = []
        stop, up = threading.Event(), threading.Event()
        t = threading.Thread(target=self.b.listen_with_recall, daemon=True, args=(
            got.append, lambda s, why="": up.set() if s == "up" else None, stop, lambda c, m: None))
        t.start()
        self.assertTrue(up.wait(5.0))
        self.srv.sse_queue.put(("message.upserted", {"chat_id": d["chat_id"], "message_id": d["id"], "message": d}))
        self.assertTrue(_until(lambda: got))
        stop.set()
        self.srv.sse_queue.put(None)
        t.join(5.0)
        return got[0]

    def run_for(self, d, **kw):
        """The run /agent makes of a live request."""
        msg = self.live(d)
        (row,) = self.app.store.add_messages([msg], from_history=False, strict_origin=True, account_id="U100")
        run = self.app.agent._new_run(row, "你好", time.time())
        run.update({"placement": row.get("placement") or ""}, **kw)
        self.app.store.run_put(run)
        return run

    def replies(self):
        return [r for r in self.srv.write_requests if r["path"].endswith(("/replies", "/messages"))]

    def marks(self):
        return [(r["method"], r["key"]) for r in self.srv.write_requests if "/reactions" in r["path"]]


class WhereAReplyGoes(_Base):
    def say(self, run, key="k"):
        agent = self.app.agent
        self.srv.write_requests.clear()
        res = agent._post_once(run, "agent:%s:%s" % (run["id"], key), "收到", **agent._where(run))
        self.assertTrue(res)
        (r,) = self.replies()
        return r["path"], r["body"].get("reply_mode")

    def test_a_direct_chat_request_is_answered_by_a_plain_quote(self):
        run = self.run_for(self.remote("DM_REQ", "DM"))
        self.assertEqual(self.app.agent._where(run), {"reply_to": "DM_REQ", "root": "", "to_chat": False})
        self.assertEqual(self.say(run), ("/v1/messages/DM_REQ/replies", "direct"))

    def test_a_direct_chat_request_quoting_another_message_too(self):
        self.remote("DM_OLD", "DM", mine=False, text="几点？")
        d = self.remote("DM_REQ", "DM", parent_id="DM_OLD", placement="chat")
        for in_thread in (False, True):
            self.app.agent.in_thread = in_thread
            with self.subTest(in_thread=in_thread):
                run = self.run_for(dict(d, id="DM_REQ%d" % in_thread))
                self.srv.messages[run["request_id"]] = dict(d, id=run["request_id"])
                self.assertEqual(run["placement"], "")
                self.assertEqual(self.say(run)[1], "direct")

    def test_a_request_inside_a_direct_chats_topic_goes_back_there(self):
        self.remote("DM_ROOT", "DM", thread_id="DM_ROOT", thread_position=0, thread_message_type="root")
        run = self.run_for(self.remote("DM_SUB", "DM", root_id="DM_ROOT", thread_id="DM_ROOT", thread_position=2,
                                       thread_message_type="reply", position=0))
        self.assertEqual(self.app.agent._where(run)["root"], "DM_ROOT")
        self.assertEqual(self.say(run), ("/v1/messages/DM_SUB/replies", "thread"))

    def test_a_groups_main_stream_request(self):
        run = self.run_for(self.remote("G_REQ", "G"))
        self.assertEqual(run["placement"], "chat")
        self.app.agent.in_thread = True  # agent_reply_in_thread: a thread opened on the request
        self.assertEqual(self.say(run, "a"), ("/v1/messages/G_REQ/replies", "thread"))
        self.app.agent.in_thread = False  # quoted in the main stream
        self.assertEqual(self.say(run, "b"), ("/v1/messages/G_REQ/replies", "direct"))

    def test_a_request_in_a_groups_thread(self):
        self.remote("G_ROOT", "G", text="起个头")
        for placement in ("thread", "thread_chat"):  # …also when the request was shown in the main stream too
            with self.subTest(placement=placement):
                run = self.run_for(self.remote("G_SUB_" + placement, "G", root_id="G_ROOT", thread_id="G_ROOT",
                                               thread_position=3, position=0, placement=placement))
                self.assertEqual(run["placement"], placement)
                self.assertEqual(self.app.agent._where(run)["to_chat"], False)
                self.assertEqual(self.say(run), ("/v1/messages/G_SUB_%s/replies" % placement, "thread"))

    def test_a_thread_whose_first_message_is_gone(self):
        run = self.run_for(self.remote("G_SUB", "G", root_id="G_GONE", thread_id="G_GONE", thread_position=3, position=0,
                                       placement="thread"))
        self.assertEqual(self.say(run, "missing"), ("/v1/messages/G_SUB/replies", "thread"))
        self.remote("G_GONE", "G", recalled=True)
        self.assertEqual(self.say(run, "recalled"), ("/v1/messages/G_SUB/replies", "thread"))
        self.app.store.add_messages([Message(id="ELSEWHERE", chat_id="DM", position=1, text="x", at=self.now)],
                                    from_history=True)
        self.srv.write_requests.clear()
        with self.assertRaises(SendRejected) as ctx:  # a root known to be another chat's is no thread of this one
            self.b.send("G", "收到", reply_to="G_SUB", root="ELSEWHERE")
        self.assertEqual((ctx.exception.code, self.replies()), ("REPLY_TARGET_WRONG_CHAT", []))

    def test_a_thread_named_but_not_proved_is_refused(self):
        # in a thread, not said which: the message alone is sent, so it would go into its own thread, not the named one
        self.remote("LOOSE", "G", thread_id="A", thread_position=2, position=0, placement="thread")
        self.srv.write_requests.clear()
        with self.assertRaises(SendRejected) as ctx:
            self.b.send("G", "收到", reply_to="LOOSE", root="B")
        self.assertEqual((ctx.exception.code, self.replies()), ("REPLY_TARGET_NOT_FOUND", []))
        self.remote("B", "G")  # the named one is there, and still not the one it is in
        with self.assertRaises(SendRejected) as ctx:
            self.b.send("G", "收到", reply_to="LOOSE", root="B")
        self.assertEqual((ctx.exception.code, self.replies()), ("THREAD_ROOT_MISMATCH", []))

    def test_a_group_that_turned_topics_on_or_off(self):
        self.srv.conversations["T"]["topic_mode"] = False  # the store still has it as a topic group
        self.assertEqual(self.live(self.remote("T1", "T")).placement, "chat")
        self.srv.conversations["G"]["topic_mode"] = True
        self.b._chat_meta.clear()
        self.assertEqual(self.live(self.remote("G1", "G", mine=False, text="/agent 看下")).placement, "")

    def test_the_word_about_a_stop_goes_back_into_the_thread(self):
        row = {"id": "STOP", "chat_id": "G", "root_id": "ROOT", "placement": "thread_chat"}
        self.assertEqual(self.app.agent._where_asked(row), {"reply_to": "STOP", "root": "ROOT", "to_chat": False})
        self.assertEqual(self.app.agent._where_asked(dict(row, chat_id="DM", root_id="", placement="")),
                         {"reply_to": "STOP", "root": "", "to_chat": False})

    def test_a_thread_a_confirmed_send_names_is_kept_to(self):
        self.app.platform.inbox_topics = True
        self.remote("DM_PLAIN", "DM")
        self.assertTrue(toolmod._into_thread(self.app, {"chat": "DM:DM_PLAIN"}))
        self.assertFalse(toolmod._into_thread(self.app, {"chat": "DM", "reply_to": "DM_PLAIN"}))
        with self.assertRaises(RPCError):
            toolmod.describe(self.app, {"name": "matefeishu_send", "args": {"chat": "DM:DM_PLAIN", "text": "好"}})
        self.app.backend = type("Legacy", (), {})()
        self.assertFalse(toolmod._into_thread(self.app, {"chat": "DM:DM_PLAIN"}))

    def test_an_inbox_reply_to_a_topic_is_kept_to_it(self):
        self.app.platform.inbox_topics = True
        self.remote("DM_PLAIN", "DM", mine=False)
        self.app.store.add_messages([Message(id="DM_PLAIN", chat_id="DM", position=5, text="在吗", sender_id="U200",
                                             at=self.now)], from_history=True)
        self.srv.write_requests.clear()
        with self.assertRaises(RPCError):
            self.app.m_inbox_reply({"thread": "DM:DM_PLAIN", "last": "DM_PLAIN", "text": "收到", "request_id": "r1"})
        self.assertEqual(self.replies(), [])
        self.app.m_inbox_reply({"thread": "DM", "last": "DM_PLAIN", "text": "收到", "request_id": "r2"})
        self.assertEqual(len(self.replies()), 1)

    def test_an_answer_the_user_gave_while_it_was_checked_is_the_last_word(self):
        agent = self.app.agent
        self.app.store.autoreply_set("G", True)
        run = self.run_for(self.remote("ASK", "G", mine=False, text="@Alice 几点？"), kind="auto", state="running")
        self.srv.write_requests.clear()

        def answered(*a):
            self.app.store.run_put(dict(self.app.store.run_get(run["id"]), state="stopped"))
        with mock.patch.object(agent, "_check_final_request", side_effect=answered), self.assertRaises(RPCError):
            agent._send(run, "agent:%s:1" % run["id"], "三点", final=True, model=True, **agent._where(run))
        self.assertEqual(self.replies(), [])

    def test_an_answer_the_user_gave_while_the_service_was_asked_is_the_last_word(self):
        agent = self.app.agent
        self.app.store.autoreply_set("G", True)
        for step in ("chat_info", "_inspect_reply_target"):
            run = self.run_for(self.remote("ASK_" + step, "G", mine=False, text="@Alice 几点？"), kind="auto",
                               state="running")
            self.srv.write_requests.clear()
            asked = getattr(self.b, step)

            def answered(*a, _asked=asked, _run=run, **kw):
                self.app.store.run_put(dict(self.app.store.run_get(_run["id"]), state="stopped"))
                return _asked(*a, **kw)
            with self.subTest(step=step), mock.patch.object(agent, "_check_final_request"), \
                    mock.patch.object(self.b, step, side_effect=answered), self.assertRaises(RPCError):
                agent._send(run, "agent:%s:1" % run["id"], "三点", final=True, model=True, **agent._where(run))
            self.assertEqual(self.replies(), [])
            state = self.app.store.write_journal_get("agent:%s:1" % run["id"], 0)["state"]
            self.assertEqual(state, "failed_definite")

    def test_an_answer_whose_at_is_refused_goes_without_it(self):
        agent, ask = self.app.agent, self.remote("ASK", "G", mine=False, text="@Alice 几点开会？")
        self.app.store.autoreply_set("G", True)
        run = self.run_for(ask, kind="auto", asker_id="U200", asker_at="Bob", guest=False, state="running")
        me, asker = ("claude-opus-5-5", ""), ("U200", "Bob")
        sent = []
        with mock.patch.object(self.b, "send", side_effect=lambda c, t, *a, **kw: sent.append((t, kw.get("mentions")))
                               or "ok%d" % len(sent)) as send, \
                mock.patch.object(agent, "_check_final_request"):
            for i, code in enumerate(("", "MENTION_MEMBERS_PARTIAL")):
                if code:
                    send.side_effect = [SendRejected("名单不全", status=409, code=code), "later"]
                res = agent._deliver_reply(run, "agent:%s:%d" % (run["id"], i), "", "三点", me, asker, None, "")
            self.assertIn("没有 @ 提问人", res)
            self.assertIn("@Bob", sent[0][0])
            self.assertTrue(sent[0][1])
            self.assertNotIn("@Bob", send.call_args.args[1])
            self.assertNotIn("mentions", send.call_args.kwargs)
            send.side_effect = [SendRejected("撤回了", status=409, code="REPLY_TARGET_RECALLED")]
            with self.assertRaises(RPCError):
                agent._deliver_reply(run, "agent:%s:9" % run["id"], "", "三点", me, asker, None, "")
            refused = SendRejected("名单不全", status=409, code="MENTION_MEMBERS_PARTIAL")

            def answered_meanwhile(*a, **kw):
                self.app.store.run_put(dict(self.app.store.run_get(run["id"]), state="stopped"))
                raise refused
            for i, (change, effect) in enumerate((({"asker_kind": "bot"}, [refused, "never"]), ({}, answered_meanwhile))):
                send.reset_mock()
                send.side_effect = effect
                with self.subTest(i=i), self.assertRaises(RPCError):  # a bot reads only its @; the user's own is the last word
                    agent._deliver_reply(dict(run, **change), "agent:%s:x%d" % (run["id"], i), "", "三点", me, asker,
                                         None, "")
                self.assertEqual(send.call_count, 1)

    def test_a_topic_group_request(self):
        for in_thread in (False, True):
            self.app.agent.in_thread = in_thread
            with self.subTest(in_thread=in_thread):
                mid = "T_REQ%d" % in_thread
                run = self.run_for(self.remote(mid, "T", thread_id=mid, thread_position=0, thread_message_type="root"))
                self.assertEqual(run["placement"], "")
                self.assertEqual(self.say(run), ("/v1/messages/%s/replies" % mid, "thread"))

    def test_a_kind_not_known_yet_is_asked_for(self):
        self.srv.conversations["NEW"] = {"id": "NEW", "kind": "dm", "name": "Eve", "peer_id": "U300"}
        msg = self.live(self.remote("NEW1", "NEW", parent_id="X", placement="chat"))
        self.assertEqual(msg.placement, "")

    def test_a_backend_that_can_keeps_to_chat(self):
        where = {"reply_to": "a", "root": "b", "to_chat": True}
        self.assertFalse(self.app.agent._placed(where)["to_chat"])
        self.app.backend = type("B", (), {"thread_to_chat": True})()
        self.assertTrue(self.app.agent._placed(where)["to_chat"])


class WhereByRule(unittest.TestCase):
    def test_a_known_direct_chat_never_opens_a_thread(self):
        for placement in ("", "chat", "thread", "thread_chat"):
            for in_thread in (False, True):
                self.assertEqual(
                    agentmod._where("R", "", placement, "R", in_thread=in_thread, quoted="Q", dm=True),
                    {"reply_to": "R", "root": "", "to_chat": False})
        self.assertEqual(agentmod._where("R", "ROOT", "", "R", dm=True)["root"], "ROOT")

    def test_other_chats_as_before(self):
        self.assertEqual(agentmod._where("R", "", "", "R")["root"], "R")
        self.assertEqual(agentmod._where("R", "", "chat", "R", in_thread=True)["root"], "R")
        self.assertEqual(agentmod._where("R", "", "chat", "R")["root"], "")

    def guard(self, kind, target=None, root_msg=None, **kw):
        op, out = write_guard.validate_send_request(
            chat_id="C", text="hi", expected_sender_id="U100", chat_kind=kind,
            target_msg=dict({"id": "M", "chat_id": "C", "root_id": "", "thread_id": ""}, **(target or {})),
            root_msg=root_msg, **kw)
        return op, out["reply_mode"], out["root_id"]

    def test_the_guard_in_a_direct_chat(self):
        self.assertEqual(self.guard("dm", reply_to="M"), ("send_reply", "direct", ""))
        self.assertEqual(self.guard("dm", reply_to="M", root="M"), ("send_reply", "direct", ""))
        self.assertEqual(self.guard("dm", root="M"), ("send_reply", "direct", ""))
        real_root = {"thread_id": "M", "thread_position": 0}
        self.assertEqual(self.guard("dm", target=real_root, reply_to="M", root="M"), ("send_thread_reply", "thread", "M"))
        for kw in ({"reply_to": "M", "in_thread": True}, {"reply_to": "M", "root": "M", "in_thread": True},
                   {"reply_to": "M", "root": "OTHER", "root_msg": {"id": "OTHER", "chat_id": "C"}}):
            with self.subTest(kw=kw), self.assertRaises(SendRejected) as ctx:
                self.guard("dm", **kw)
            self.assertEqual(ctx.exception.code, "DM_NO_THREAD_ROOT")

    def test_the_guard_in_a_group(self):
        self.assertEqual(self.guard("group", reply_to="M")[1], "direct")
        self.assertEqual(self.guard("group", reply_to="M", root="M")[1], "thread")
        self.assertEqual(self.guard("group", reply_to="M", topic_mode=True)[1], "thread")
        self.assertEqual(self.guard("group", target={"root_id": "ROOT", "thread_position": 2}, reply_to="M")[1], "thread")


class MarksOnARequest(_Base):
    def test_taken_then_done_or_failed(self):
        for outcome, key in (("done", "DONE"), ("failed", "CrossMark"), ("stopped", "")):
            with self.subTest(outcome=outcome):
                self.srv.write_requests.clear()
                run = self.run_for(self.remote("REQ_" + outcome, "DM"))
                self.app.agent._ack_request(run, self.app.account_epoch())
                self.app.agent._end_reaction(run["id"], outcome)  # at once: the marks still go in order
                want = [("POST", "THINKING"), ("DELETE", "THINKING")] + ([("POST", key)] if key else [])
                self.assertTrue(_until(lambda: self.marks() == want), self.marks())
                left = [r["key"] for r in self.srv.reactions["REQ_" + outcome]]
                self.assertEqual(left, [key] if key else [])

    def auto_run(self, mid="ASKED", chat="G"):
        """The run 自动代答 makes of somebody else's @ of the user."""
        return self.run_for(self.remote(mid, chat, mine=False, text="@Alice 看下"), kind="auto", asker_id="U200")

    def test_an_automatic_answer_marks_the_question_where_it_may_answer(self):
        self.app.store.autoreply_set("G", True)
        for outcome, key in (("done", "DONE"), ("failed", "CrossMark"), ("stopped", "")):
            with self.subTest(outcome=outcome):
                self.srv.write_requests.clear()
                run = self.auto_run("ASKED_" + outcome)
                self.app.agent._ack_request(run, self.app.account_epoch())
                self.app.agent._end_reaction(run["id"], outcome)
                want = [("POST", "THINKING"), ("DELETE", "THINKING")] + ([("POST", key)] if key else [])
                self.assertTrue(_until(lambda: not self.app.agent._marks))
                self.assertEqual(self.marks(), want)
                self.assertEqual([r["key"] for r in self.srv.reactions["ASKED_" + outcome]], [key] if key else [])

    def test_an_automatic_answer_never_sent_leaves_no_done_mark(self):
        self.app.store.autoreply_set("G", True)
        agent = self.app.agent
        # its last words ("a draft waits for you") are never posted; a reply with no id may not have gone out
        for replies, ids, want in ((0, [], []), (1, [], []), (1, ["REPLY"], ["DONE"])):
            with self.subTest(replies=replies, ids=ids):
                self.srv.write_requests.clear()
                run = self.auto_run("ENDED_%d_%d" % (replies, len(ids)))
                run.update(state="running", replies=replies, reply_ids=ids, last_text={"text": "已起草，等你确认"})
                self.app.store.run_put(run)
                agent._ack_request(run, self.app.account_epoch())
                self.assertTrue(_until(lambda: not agent._marks))
                agent._turn_ended(run["id"])
                self.assertTrue(_until(lambda: not agent._marks))
                ended = self.app.store.run_get(run["id"])
                self.assertEqual(ended["state"], "done")
                self.assertEqual(agent._ended_as(ended), "done" if want else "stopped")  # after a restart too
                self.assertEqual([r["key"] for r in self.srv.reactions[run["request_id"]]], want)
                self.assertEqual(self.replies(), [])

    def test_an_automatic_answers_mark_comes_off_a_group_switched_off_meanwhile(self):
        self.app.store.autoreply_set("G", True)
        run = self.auto_run()
        agent = self.app.agent
        agent._ack_request(run, self.app.account_epoch())
        self.assertTrue(_until(lambda: (self.app.store.run_get(run["id"]) or {}).get("acked")))
        self.app.store.autoreply_set("G", False)
        agent._end_reaction(run["id"], "done")
        self.assertTrue(_until(lambda: not agent._marks))
        self.assertEqual(self.marks(), [("POST", "THINKING"), ("DELETE", "THINKING")])
        self.assertEqual(self.srv.reactions["ASKED"], [])

    def test_an_automatic_answer_marks_nothing_where_it_may_not_answer(self):
        self.app.store.autoreply_set("T", True)  # another group's switch says nothing about this one
        run = self.auto_run()
        agent = self.app.agent
        agent._ack_request(run, self.app.account_epoch())
        self.assertTrue(_until(lambda: not agent._marks))
        self.assertEqual(self.marks(), [])
        self.app.store.autoreply_set("G", True)
        self.assertTrue(agent._may_mark(run, "react"))
        # a document's, a trusted sender's, one it may only draft for
        for other in (dict(run, kind="doc"), dict(run, kind=""), dict(run, draft_only=True)):
            self.assertFalse(agent._may_mark(other, "react"))
        self.assertTrue(agent._may_mark(dict(run, draft_only=True), "unreact"))
        for op in ("edit", "recall", "send_text", "mark_read"):
            self.assertFalse(write_gate.allows_request_reaction(self.app, op, own_request=False, auto_chat="G"))
        self.app._switching = True
        self.assertFalse(agent._may_mark(run, "react"))
        self.assertFalse(agent._may_mark(run, "unreact"))
        self.app._switching = False
        for mode in ("confirm_only", "read_only"):
            self.app.backend.config["hub_write_mode"] = mode
            for op in ("react", "unreact"):
                self.assertFalse(agent._may_mark(run, op))

    def test_only_on_what_the_account_itself_wrote(self):
        theirs = self.run_for(self.remote("THEIRS", "G", mine=False, text="@Alice 看下"))
        own = self.run_for(self.remote("OWN", "G"))
        agent = self.app.agent
        self.assertTrue(agent._may_mark(own, "react"))
        self.assertTrue(agent._may_mark(own, "unreact"))
        for run in (theirs, dict(own, kind="doc"), dict(own, asker_id="U200"), dict(own, request_id="NOT_STORED")):
            for op in ("react", "unreact"):
                self.assertFalse(agent._may_mark(run, op))
        self.assertFalse(agent._may_mark(dict(own, kind="auto"), "react"))  # 自动代答 is not on for this group
        for run in (theirs, dict(own, kind="auto")):
            agent._ack_request(run, self.app.account_epoch())
        self.assertTrue(_until(lambda: not agent._marks))
        self.assertEqual(self.marks(), [])

    def test_nothing_else_implicit_is_let_through(self):
        for op in ("edit", "recall", "send_text", "mark_read"):
            self.assertFalse(write_gate.allows_request_reaction(self.app, op, own_request=True))
        for op in ("react", "edit", "recall"):
            self.assertFalse(write_gate.allows_implicit_agent_write(self.app, op))
        self.assertFalse(self.app.agent._can_edit())
        self.assertFalse(write_gate.allows_request_reaction(self.app, "react", own_request=False))
        self.app._switching = True
        self.assertFalse(write_gate.allows_request_reaction(self.app, "react", own_request=True))
        self.app._switching = False
        for mode in ("confirm_only", "read_only"):
            self.app.backend.config["hub_write_mode"] = mode
            self.assertFalse(write_gate.allows_request_reaction(self.app, "react", own_request=True))

    def test_a_slow_or_failing_mark_holds_nothing_up(self):
        run = self.run_for(self.remote("REQ", "DM"))
        self.react_delay, self.react_status = 1.0, 500
        agent = self.app.agent
        t0 = time.monotonic()
        agent._ack_request(run, self.app.account_epoch())
        agent._post_once(run, "agent:%s:1" % run["id"], "收到", **agent._where(run))
        agent._end_reaction(run["id"], "done")
        self.assertLess(time.monotonic() - t0, 0.9)
        self.assertEqual(len(self.replies()), 1)
        self.assertTrue(_until(lambda: not agent._marks))

    def test_a_request_stopped_or_over_before_its_mark(self):
        agent, epoch = self.app.agent, self.app.account_epoch()
        run = self.run_for(self.remote("STOPPED", "DM"))
        self.app.store.run_put(dict(run, state="stopped"))
        agent._end_reaction(run["id"], "stopped")  # nothing to swap yet
        agent._ack_request(run, epoch)
        self.assertTrue(_until(lambda: not agent._marks))
        self.assertEqual(self.marks(), [])
        run = self.run_for(self.remote("OVER", "DM"))
        self.app.store.run_put(dict(run, state="done", replies=1))
        agent._ack_request(run, epoch)
        self.assertTrue(_until(lambda: not agent._marks))
        self.assertEqual([r["key"] for r in self.srv.reactions["OVER"]], ["DONE"])

    def test_a_mark_left_by_a_restart_is_swapped_at_the_next_start(self):
        agent = self.app.agent
        for mid, change in (("LEFT", {}), ("OLD", {"created": time.time() - 7200}), ("SWAPPED", {"ack_end": "done"}),
                            ("WAITS", {"awaiting": True}), ("HANDED", {"state": "forwarded", "noted": True})):
            run = self.run_for(self.remote(mid, "DM"), **{k: v for k, v in change.items() if k == "created"})
            self.srv.reactions[mid] = [{"key": "THINKING", "count": 1, "mine": True}]
            self.app.store.run_put(dict(dict(run, state="done", replies=1, acked="THINKING"), **change))
        agent._marks_left()
        self.assertTrue(_until(lambda: not agent._marks))
        self.assertEqual({m: [r["key"] for r in v] for m, v in self.srv.reactions.items()},
                         {"LEFT": ["DONE"], "OLD": ["THINKING"], "SWAPPED": ["THINKING"], "WAITS": ["THINKING"],
                          "HANDED": ["DONE"]})

    def test_no_thread_for_the_marks_is_no_reason_not_to_answer(self):
        run = self.run_for(self.remote("REQ", "DM"))
        with mock.patch.object(agentmod.threading.Thread, "start", side_effect=RuntimeError("can't start new thread")):
            self.app.agent._ack_request(run, self.app.account_epoch())
        self.assertEqual((self.app.agent._marks, self.marks()), ({}, []))

    def test_nothing_is_marked_for_an_account_signed_out_meanwhile(self):
        run = self.run_for(self.remote("REQ", "DM"))
        inspect = self.b._inspect_reply_target

        def leaves(*a, **kw):
            out = inspect(*a, **kw)
            self.b.logout()
            return out
        with mock.patch.object(self.b, "_inspect_reply_target", side_effect=leaves):
            self.app.agent._ack_request(run, self.app.account_epoch())
            self.assertTrue(_until(lambda: not self.app.agent._marks))
        self.assertEqual(self.marks(), [])

    def test_a_request_whose_last_words_are_being_sent_ends_by_that(self):
        agent, epoch = self.app.agent, self.app.account_epoch()
        run = self.run_for(self.remote("REQ", "DM"))
        self.app.store.run_put(dict(run, state="done", replies=0, fallback="claimed"))
        agent._ack_request(run, epoch)
        self.assertTrue(_until(lambda: not agent._marks))
        self.assertEqual(self.marks(), [("POST", "THINKING")])
        self.app.store.run_put(dict(self.app.store.run_get(run["id"]), fallback="sent"))
        agent._end_reaction(run["id"], "done")
        self.assertTrue(_until(lambda: not agent._marks))
        self.assertEqual([r["key"] for r in self.srv.reactions["REQ"]], ["DONE"])

    def test_a_subscription_begun_before_a_sign_out_signs_nobody_in(self):
        verify = self.b.verify_identity

        def leaves(*a, **kw):
            proof = verify(*a, **kw)
            self.b.logout()
            return proof
        with mock.patch.object(self.b, "verify_identity", side_effect=leaves):
            self.b.listen_with_recall(lambda m: None, lambda s, why="": None, threading.Event(), lambda c, m: None)
        self.assertEqual(self.b._bound_ids()[0], "")
        self.b._sign_in, stop = 0, threading.Event()  # nobody signed out: the account there is bound, as before
        up = threading.Event()
        t = threading.Thread(target=self.b.listen_with_recall, daemon=True, args=(
            lambda m: None, lambda s, why="": up.set(), stop, lambda c, m: None))
        t.start()
        self.assertTrue(up.wait(5.0))
        self.assertEqual(self.b._bound_ids()[0], "U100")
        stop.set()
        self.srv.sse_queue.put(None)
        t.join(5.0)

    def test_a_mark_refused_for_sure_is_not_swapped(self):
        run = self.run_for(self.remote("REQ", "DM"))
        self.react_status = 403
        self.app.agent._ack_request(run, self.app.account_epoch())
        self.app.agent._end_reaction(run["id"], "done")
        self.assertTrue(_until(lambda: not self.app.agent._marks))
        self.assertEqual(self.marks(), [("POST", "THINKING")])

    def test_a_mark_that_may_be_there_is_still_swapped(self):
        run = self.run_for(self.remote("REQ", "DM"))
        self.hide_readback = True  # put, but not seen when read back: its outcome is unknown
        self.app.agent._ack_request(run, self.app.account_epoch())
        self.assertTrue(_until(lambda: (self.app.store.run_get(run["id"]) or {}).get("acked")))
        self.hide_readback = False
        self.app.agent._end_reaction(run["id"], "done")
        self.assertTrue(_until(lambda: ("POST", "DONE") in self.marks()))
        self.assertEqual([r["key"] for r in self.srv.reactions["REQ"]], ["DONE"])


class HistoryBeforeThePush(_Base):
    def setUp(self):
        super().setUp()
        self.taken = []
        self.app.agent.on_message = lambda row, epoch=None: self.taken.append(row["id"])

    def msg(self, mid="M1", age=5.0, **kw):
        kw = dict({"mine": True, "sender_id": "U100", "text": "！你好"}, **kw)
        return Message(id=mid, chat_id="G", position=7, at=time.time() - age, **kw)

    def both(self, m, live=None):
        self.app.ingest([m], live=False, origin="history_backfill")
        self.assertEqual(self.taken, [])
        return self.app.ingest([live or m], live=True)

    def origin(self, mid="M1"):
        return self.app.store.message_origin_get("U100", "G", mid)["first_origin"]

    def test_a_message_just_sent_is_taken_once(self):
        (row,) = self.both(self.msg())
        self.assertEqual((self.taken, self.origin(), row["first_origin"]), (["M1"], "live_new", "live_new"))
        self.assertFalse(self.app.store.message("G", "M1")["from_history"])
        self.assertEqual(self.app.ingest([self.msg()], live=True), [])
        self.assertEqual(self.app.ingest([self.msg()], live=False), [])
        self.assertEqual(self.taken, ["M1"])

    def test_an_old_one_stays_history(self):
        self.assertEqual(self.both(self.msg(age=601)), [])
        self.assertEqual((self.taken, self.origin()), ([], "history_backfill"))
        self.assertTrue(self.app.store.message("G", "M1")["from_history"])

    def test_an_edit_or_a_recalled_message_is_never_taken(self):
        self.assertEqual(self.both(self.msg(), live=self.msg(edited=True)), [])
        self.app.ingest([self.msg("M2")], live=False)
        self.app.store.mark_tombstone("U100", "G", "M2", state="recalled", reason="live")
        self.assertEqual(self.app.ingest([self.msg("M2")], live=True), [])
        self.assertEqual(self.taken, [])

    def test_what_was_edited_before_it_was_read_is_never_taken(self):
        edited = self.msg(text="取消了", edited=True)
        self.assertEqual(self.both(edited, live=self.msg(text="！查发票")), [])  # the push of what it said first
        self.assertEqual(self.taken, [])
        self.assertEqual(self.app.store.message("G", "M1")["text"], "取消了")
        self.app.ingest([self.msg("M2", text="！查发票")], live=False)  # …or read before the edit was heard of
        self.app.ingest([self.msg("M2", text="取消了", edited=True)], live=False, origin="edit_update")
        self.assertEqual(self.app.ingest([self.msg("M2", text="！查发票")], live=True), [])
        self.assertEqual((self.taken, self.app.store.message("G", "M2")["text"]), ([], "取消了"))
        self.app.ingest([self.msg("M3", text="取消了", edited=True)], live=False)  # …by a page read that names no origin
        self.assertEqual(self.app.ingest([self.msg("M3", text="！查发票")], live=True), [])
        self.app.ingest([self.msg("M5", text="！查发票")], live=False)  # …or found changed by the audit, not said how
        self.app.ingest([self.msg("M5", text="取消了")], live=False, origin="edit_update")
        self.assertEqual(self.app.ingest([self.msg("M5", text="！查发票")], live=True), [])
        self.app.store.write_journal_claim(  # …or one the user wrote on the message page
            "ui:4", 0, account_id="U100", tenant_id="T1", backend_id="external", backend_gen=1,
            op_kind="send_text", source="messaging_ui", chat_id="G", client_id="cid-4")
        self.app.store.write_journal_finish("ui:4", 0, "confirmed", result_message_id="M4")
        self.app.ingest([self.msg("M4", text="取消了", edited=True)], live=False, origin="history_backfill")
        self.assertEqual(self.app.ingest([self.msg("M4", text="！查发票")], live=True), [])
        self.assertEqual((self.taken, self.app.store.message("G", "M4")["text"]), ([], "取消了"))

    def test_a_send_of_unknown_outcome_is_known_for_one_however_late(self):
        store = self.app.store
        store.write_journal_claim("t:1", 0, account_id="U100", tenant_id="T1", backend_id="external", backend_gen=1,
                                  op_kind="send_text", source="tool", chat_id="G", client_id="cid-1")
        store.write_journal_finish("t:1", 0, "uncertain", error_code="TIMEOUT", result={"body": "！你好"})
        store._tx(lambda db: db.execute("UPDATE write_journal SET created_at = ?, updated_at = ?",
                                        (time.time() - 301, time.time() - 300)))
        self.assertEqual(self.both(self.msg(age=300)), [])
        self.assertEqual((self.taken, self.origin()), ([], "unconfirmed"))
        self.both(self.msg("M2", age=5))  # the same words of the user's own, minutes later, are a request
        self.assertEqual(self.taken, ["M2"])

    def test_a_copy_in_the_main_stream_is_never_taken(self):
        self.app.ingest([self.msg(same_as="ORIGINAL")], live=False)
        self.assertEqual(self.app.ingest([self.msg()], live=True), [])
        self.assertEqual((self.taken, self.origin()), ([], "sync_copy"))

    def test_a_request_written_on_the_message_page_is_taken_once(self):
        store = self.app.store
        store.write_journal_claim("ui:1", 0, account_id="U100", tenant_id="T1", backend_id="external", backend_gen=1,
                                  op_kind="send_text", source="messaging_ui", chat_id="G", client_id="cid-1")
        store.write_journal_finish("ui:1", 0, "confirmed", result_message_id="M1")
        (row,) = self.both(self.msg())
        self.assertEqual((self.taken, row["first_origin"]), (["M1"], "messaging_manual"))
        self.assertEqual(self.app.ingest([self.msg()], live=True), [])

    def test_an_echo_of_a_send_is_never_taken(self):
        self.app.store.write_journal_claim(
            "agent:r:1", 0, account_id="U100", tenant_id="T1", backend_id="external", backend_gen=1,
            op_kind="send_text", source="agent", chat_id="G", client_id="cid-1")
        self.app.store.write_journal_finish("agent:r:1", 0, "confirmed", result_message_id="M1")
        self.assertEqual(self.both(self.msg()), [])
        self.assertEqual((self.taken, self.origin()), ([], "agent_echo"))


class ContextBesideThreads(_Base):
    """A thread's replies are kept with positions below zero. They stand for nothing in the main stream a request's
    context is read from."""

    def setUp(self):
        super().setUp()
        store = self.app.store
        self.main = [Message(id="G%d" % p, chat_id="G", position=p, sender_id="U200", text="第 %d 条" % p,
                             at=self.now - 9000 + p) for p in range(1, 61)]
        store.add_messages(self.main[50:], from_history=True)  # 51..60 are here, 1..50 only at the service
        store.add_messages([Message(id="R%d" % i, chat_id="G", position=-3 - i, root_id="G60", thread_id="G60",
                                    sender_id="U200", text="话题回复 %d" % i, at=self.now - 60 + i) for i in range(45)],
                           from_history=True)
        self.asked = []
        self.app.caught_up = lambda: True

        def history_page(chat, *, before_position=None, around_position=None, tail=False, limit=100):
            if chat != "G":
                return {"items": [], "has_older": False}
            self.asked.append(before_position)
            self.assertTrue(before_position is None or before_position > 0, before_position)  # nothing else is taken
            rows = [m for m in self.main if before_position is None or m.position < before_position]
            return {"items": rows[-limit:], "has_older": len(rows) > limit,
                    "next_older_cursor": str(rows[-limit].position) if len(rows) > limit else ""}
        self.b.history_page = history_page

    def positions(self, rows):
        return [r["position"] for r in rows]

    def test_a_requests_context_is_the_main_streams_last_forty(self):
        run = self.run_for(self.remote("REQ", "G", position=61))
        row = self.app.store.message("G", "REQ")
        prompt = self.app.agent.build_prompt(run, row, None)
        self.assertEqual(self.asked, [51])
        for p in (60, 51, 50, 22):
            self.assertIn("第 %d 条" % p, prompt)
        self.assertNotIn("话题回复", prompt)

    def test_right_after_a_reconnect_the_newest_page_is_read_first(self):
        self.app.store.add_messages(self.main[:45], from_history=True)  # forty and more are here, the last few are not
        self.app.store._tx(lambda db: db.execute("DELETE FROM messages WHERE chat_id = 'G' AND position BETWEEN 56 AND 60"))
        self.app.caught_up = lambda: False
        run = self.run_for(self.remote("REQ", "G", position=61))
        prompt = self.app.agent.build_prompt(run, self.app.store.message("G", "REQ"), None)
        for p in (60, 58, 56, 55):
            self.assertIn("第 %d 条" % p, prompt)

    def test_a_small_groups_context_keeps_the_replies_too(self):
        del self.main[:45]  # the service has 46..60 in all: with room left, the replies are still shown
        run = self.run_for(self.remote("REQ", "G", position=61))
        prompt = self.app.agent.build_prompt(run, self.app.store.message("G", "REQ"), None)
        self.assertEqual(len(self.asked), 1)
        self.assertIn("第 46 条", prompt)
        self.assertIn("话题回复", prompt)
        self.assertIn("（话题 G60 里的回复）", prompt, "…each said to be one")

    def test_a_chat_kept_from_its_first_message_is_not_read_again(self):
        self.app.store.add_messages(self.main[:12], from_history=True)
        self.app.store._tx(lambda db: db.execute("DELETE FROM messages WHERE chat_id = 'G' AND position > 12"))
        run = self.run_for(self.remote("REQ", "G", position=13))
        prompt = self.app.agent.build_prompt(run, self.app.store.message("G", "REQ"), None)
        self.assertEqual(self.asked, [])
        self.assertIn("第 1 条", prompt)


class HistoryWindows(_Base):
    """A page of the service is a window of positions; what was removed leaves it short, or empty."""

    def setUp(self):
        super().setUp()
        self.asked = []

        def page(chat, *, before_position=None, around_position=None, tail=False, limit=100):
            self.asked.append(before_position)
            end = 100 if before_position is None else before_position - 1
            start = max(1, end - limit + 1)
            rows = [Message(id="G%d" % p, chat_id="G", position=p, sender_id="U200", text="x", at=self.now - 200 + p)
                    for p in range(start, end + 1) if p < 11 or p > 98]
            return {"items": rows, "sync_state": "ready", "has_older": start > 1,
                    "next_older_cursor": str(start) if start > 1 else ""}
        self.b.history_page = page

    def test_empty_windows_are_passed_over(self):
        self.assertEqual([m.position for m in self.b.history("G", None, 30)], [99, 100])
        self.assertEqual(self.asked, [None])
        self.assertEqual([m.position for m in self.b.history("G", 71, 30)], list(range(1, 11)))
        self.assertEqual(self.asked, [None, 71, 41])

    def test_too_many_of_them_is_not_the_start(self):
        with mock.patch.object(external, "HISTORY_WINDOWS", 1), self.assertRaises(BackendError):
            self.b.history("G", 71, 30)

    def test_the_chats_start_is_nothing(self):
        self.assertEqual(self.b.history("G", 1, 30), [])
        self.assertEqual(self.asked, [1])


if __name__ == "__main__":
    unittest.main()
