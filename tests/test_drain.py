"""drain (drain.py): what the hub hears when it asks whether the program may be stopped, what waits, what does not, and
that nothing said or asked meanwhile is lost or done twice: when the stop is called off (resume), when it comes, and
when the program is killed instead."""

try:  # first: every temporary directory of this run in one, removed at its end
    import _runtmp  # noqa: F401
except ImportError:  # (started by its path from elsewhere: its directory is not on the path)
    pass
import json
import os
import shutil
import signal
import socket
import sqlite3
import subprocess
import sys
import tempfile
import threading
import time
import unittest
from unittest.mock import patch

from harness import ROOT, TOKEN, FakeHubHTTP, Harness, HubSideError, StdioHub, fast, secret_json, wait_until
from openmate_core.backend import DocMention
from openmate_core.drain import FINISH, MUST, Gate
from openmate_core.fixture import FixtureBackend
from openmate_core.hub import NOT_CONNECTED, HubError
from openmate_core.wire import RPCError
from test_agent import agent, ask, replies, run_of, running, started
from test_agent_forward import dispatched, follow_up
from test_wechat_platform import TEAM, wechat

GROUP = "chat_example_team"
SAFE = {"drained": True, "safe_to_cutover": True, "committing": False}


def call(h, action, **kw):
    return h.hub.request("drain", dict({"action": action, "reason": "package_replace", "timeout_ms": 30000}, **kw))


def safe(answer) -> bool:
    """The hub's own rule (validPackageDrainReceipt)."""
    return answer.get("drained") is True and answer.get("safe_to_cutover") is True and not answer.get("committing")


def drained(h, timeout=5.0):
    """As drainPackageWriter asks: drain once, then status until the answer is safe. Every answer on the way."""
    seen = [call(h, "drain")]
    deadline = time.monotonic() + timeout
    while not safe(seen[-1]):
        if time.monotonic() > deadline:
            raise AssertionError("never safe: %r" % seen[-1])
        time.sleep(0.02)
        seen.append(call(h, "status"))
    return seen


def cut_copy(test, h) -> str:
    """The data directory as a program killed now leaves it (every write is one transaction)."""
    where = tempfile.mkdtemp(prefix="openmate-cut-")
    test.addCleanup(shutil.rmtree, where, True)
    src, dst = sqlite3.connect(os.path.join(h.data_dir, "openmate.db")), sqlite3.connect(os.path.join(where, "openmate.db"))
    try:
        src.backup(dst)
    finally:
        src.close()
        dst.close()
    return where


def in_thread(fn, *args, **kw):
    box = {}

    def run():
        try:
            box["result"] = fn(*args, **kw)
        except Exception as e:
            box["error"] = e

    th = threading.Thread(target=run, daemon=True)
    th.start()
    box["join"] = lambda: th.join(10)
    return box


class GateTest(unittest.TestCase):
    def test_new_work_waits_what_is_under_way_goes_on(self):
        g = Gate()
        with g.unit("a") as ok:
            self.assertTrue(ok)
            self.assertEqual(g.request({"action": "drain"}),
                             {"drained": False, "safe_to_cutover": False, "committing": True, "detail": "a=1"})
            with g.unit("b") as nested:  # part of what the thread does already
                self.assertTrue(nested)
            seen = []
            th = threading.Thread(target=lambda: seen.append(g._enter("c", 0, False)))
            th.start(), th.join()
            self.assertEqual(seen, [False])  # another thread's new work is not let in
            th = threading.Thread(target=lambda: seen.append(g._enter("c", FINISH, False)))
            th.start(), th.join()
            self.assertEqual(seen, [False, True])  # what ends work begun is
        self.assertEqual(g.request({"action": "status"})["detail"], "c=1")

    def test_once_said_only_what_must_not_be_lost_is_let_in(self):
        g = Gate()
        self.assertEqual(g.request({"action": "drain"}), SAFE)
        with g.unit("x", FINISH, wait=False) as ok:
            self.assertFalse(ok)
        with g.unit("sign-in", MUST) as ok:
            self.assertTrue(ok)
            self.assertFalse(safe(g.request({"action": "status"})))  # and the answer says so while it lasts
        self.assertEqual(g.request({"action": "status"}), SAFE)

    def test_a_thread_counts_from_before_it_runs(self):
        g, go = Gate(), threading.Event()
        with g.unit("first"):
            th = g.spawn(go.wait, (5,), kind="second")
        self.assertEqual(g.request({"action": "drain"})["detail"], "second=1")
        go.set(), th.join()
        self.assertEqual(g.request({"action": "status"}), SAFE)

    def test_a_parked_wait_is_not_counted_and_ends_after_the_drain(self):
        g, waited, over = Gate(), threading.Event(), threading.Event()

        def work():
            with g.park():
                waited.set()
            over.set()

        self.assertEqual(g.request({"action": "drain"}), SAFE)
        g.spawn(work)
        self.assertTrue(waited.wait(5))
        wait_until(lambda: safe(g.request({"action": "status"})), what="safe beside a parked wait")
        self.assertFalse(over.wait(0.1))
        g.request({"action": "resume"})
        self.assertTrue(over.wait(5))

    def test_what_is_only_in_memory_counts(self):
        g, left = Gate(), [2]
        g.watch("inbound", lambda: left[0])
        self.assertEqual(g.request({"action": "drain"})["detail"], "inbound=2")
        left[0] = 0
        self.assertEqual(g.request({"action": "status"}), SAFE)
        g.watch("broken", lambda: 1 // 0)  # not known is not safe
        with self.assertLogs("openmate.drain", "ERROR"):
            self.assertFalse(safe(g.request({"action": "status"})))

    def test_an_unknown_action_changes_nothing(self):
        g = Gate()
        for params in ({"action": "stop"}, {}, {"action": None}):
            with self.assertRaises(RPCError) as e:
                g.request(params)
            # not "unknown_method" or "unsupported": the hub would take the program for one without drain
            self.assertEqual(e.exception.code, "invalid_params")
        self.assertFalse(g.paused)

    def test_a_pause_nobody_ends_ends_itself(self):
        g, went = Gate(most=0.2), threading.Event()
        g.on_resume(went.set)
        with self.assertLogs("openmate.drain", "WARNING"):
            g.request({"action": "drain"})
            self.assertTrue(went.wait(5))
        self.assertFalse(g.paused)
        self.assertEqual(g.request({"action": "drain", "timeout_ms": 600000}), SAFE)  # asked for longer: held longer
        time.sleep(0.4)
        self.assertTrue(g.paused)
        g.close()

    def test_the_end_of_the_program_lets_everyone_go(self):
        g, seen = Gate(), []
        g.request({"action": "drain"})

        def work():
            with g.unit("x") as ok:
                seen.append(ok)

        th = threading.Thread(target=work)
        th.start()
        time.sleep(0.05)
        self.assertEqual(seen, [])
        g.close(), th.join(5)
        self.assertEqual(seen, [False])


class IdleTest(unittest.TestCase):
    def test_idle_before_during_after(self):
        for make in (agent, wechat):
            with self.subTest(make.__name__):
                h = make(self)
                wait_until(lambda: not call(h, "status")["committing"], what="idle")
                self.assertEqual(call(h, "status"), {"drained": False, "safe_to_cutover": False, "committing": False})
                drained(h)
                self.assertEqual(call(h, "drain"), SAFE)  # asked again: the same
                self.assertEqual(call(h, "drain", reason="manager_shutdown"), SAFE)
                self.assertEqual(h.status()["state"], "ok")  # reads go on, and the link stays up
                self.assertIn("示例", h.tool("chats"))
                h.c("inbox.collect", since="", rules="")
                self.assertTrue(safe(call(h, "status")))
                self.assertEqual(call(h, "resume")["resumed"], True)
                self.assertEqual(call(h, "resume")["resumed"], True)
                self.assertFalse(call(h, "status")["drained"])
                with self.assertRaises(HubSideError) as e:
                    call(h, "pause")
                self.assertEqual(e.exception.code, "invalid_params")

    def test_right_after_the_start(self):
        h = Harness(self, config={"agent": True}, initialize=False)
        hold = threading.Event()
        with patch.object(type(h.app), "_load_credentials", lambda app: hold.wait(5) and None):
            h.hub.request("initialize", {"protocol": 1, "hub": {"url": h.http.url, "token": TOKEN},
                                         "extension": {"id": h.ext, "data_dir": h.data_dir}, "config": h.config,
                                         "active": {"connectors": [h.cid]}})
            self.assertEqual(call(h, "drain")["detail"], "start=1")  # still reading the sign-in
            hold.set()
            wait_until(lambda: safe(call(h, "status")), what="started, and safe")

    def test_the_pool_busy_does_not_hold_the_answer(self):
        h = agent(self)
        hold = threading.Event()
        with patch.object(type(h.app), "m_archive_changes", lambda app, p: hold.wait(10) and {}):
            h.app._methods["archive.changes"] = h.app.m_archive_changes
            for _ in range(20):  # more than the pool's threads
                in_thread(h.c, "archive.changes")
            time.sleep(0.2)
            began = time.monotonic()
            call(h, "drain")
            self.assertLess(time.monotonic() - began, 1.0)
            hold.set()


class InboundTest(unittest.TestCase):
    def hold_first(self, h):
        """The first message taken from here on stays in the middle of being stored until the event is set."""
        go, there = threading.Event(), threading.Event()
        real = h.app.ingest

        def ingest(msgs, live, *a, **kw):
            if live and not there.is_set():
                there.set()
                go.wait(10)
            return real(msgs, live, *a, **kw)

        h.app.ingest = ingest
        self.addCleanup(go.set)
        return go, there

    def batch(self, h):
        """A message in the middle of being taken when the drain comes; two more, one a request, during it."""
        go, there = self.hold_first(h)
        first = in_thread(h.world.push, GROUP, "user_example_a", "第一条")
        self.assertTrue(there.wait(5))
        busy = call(h, "drain")
        self.assertFalse(busy["drained"] or busy["safe_to_cutover"])
        self.assertTrue(busy["committing"])
        self.assertIn("inbound=1", busy["detail"])
        h.world.push(GROUP, "user_example_b", "第二条")
        asked = ask(h, "/agent 第三条：帮我查一下")
        self.assertFalse(safe(call(h, "status")))  # never over the one under way
        go.set()
        first["join"]()
        wait_until(lambda: safe(call(h, "status")), what="safe once it is stored")
        texts = [m["text"] for m in h.app.store.inbox_rows(GROUP)]
        self.assertIn("第一条", texts)
        self.assertNotIn("第二条", texts)  # taken in its turn, later
        self.assertEqual(h.http.starts(), [])
        return asked

    def check_once(self, h, asked):
        started(h)
        running(h, asked)
        time.sleep(0.3)
        self.assertEqual(len(h.http.starts()), 1)
        rows = [m["text"] for m in sorted(h.app.store.inbox_rows(GROUP), key=lambda m: m["seq"])]
        self.assertEqual([t for t in rows if t[:1] == "第" or t[:1] == "/"], ["第一条", "第二条", "/agent 第三条：帮我查一下"])
        self.assertEqual(h.app.store.held(("message", "recalled", "doc")), [])

    def test_resume_goes_on_where_it_stopped(self):
        for make in (agent, wechat):
            with self.subTest(make.__name__):
                h = make(self)
                asked = self.batch(h)
                self.assertTrue(call(h, "resume")["resumed"])
                self.check_once(h, asked)
                ask(h, "随便说一句")  # and what comes now is taken at once again
                wait_until(lambda: any(m["text"] == "随便说一句" for m in h.app.store.inbox_rows(GROUP)), what="live again")

    def test_a_stop_leaves_it_to_the_next_program(self):
        for make in (agent, wechat):
            with self.subTest(make.__name__):
                h = make(self)
                asked = self.batch(h)
                h2 = h.restart(platform=h.platform)
                h2.wait_ok()
                self.check_once(h2, asked)

    def test_killed_after_the_answer(self):
        h = agent(self)
        asked = self.batch(h)
        h2 = h.restart(data_dir=cut_copy(self, h))
        h2.wait_ok()
        self.check_once(h2, asked)

    def test_order_with_what_comes_while_it_goes_on(self):
        h = agent(self)
        drained(h)
        for i in range(20):
            h.world.push(GROUP, "user_example_a", "第 %d 句" % i)
        stop = threading.Event()

        def more():
            n = 20
            while not stop.is_set() and n < 60:
                h.world.push(GROUP, "user_example_a", "第 %d 句" % n)
                n += 1

        th = in_thread(more)
        call(h, "resume")
        th["join"]()
        wait_until(lambda: not h.app._held, what="all of it handled")
        rows = sorted((m for m in h.app.store.messages_before(GROUP, None, 100) if m["text"].endswith("句")),
                      key=lambda m: m["seq"])
        self.assertEqual([m["text"] for m in rows], ["第 %d 句" % i for i in range(60)])

    def test_a_drain_in_the_middle_of_going_on(self):
        h = agent(self)
        drained(h)
        for i in range(30):
            h.world.push(GROUP, "user_example_a", "第 %d 句" % i)
        for _ in range(5):
            call(h, "resume")
            drained(h)
        self.assertTrue(safe(call(h, "status")))
        call(h, "resume")
        wait_until(lambda: not h.app._held, what="all of it handled")
        rows = [m for m in h.app.store.messages_before(GROUP, None, 100) if m["text"].endswith("句")]
        self.assertEqual(len(rows), 30)

    def test_a_stop_word_and_a_recall_keep_their_place(self):
        h = agent(self)
        asked = ask(h, "/agent 一件很长的事")
        running(h, asked)
        drained(h)
        h.app._on_live_recalled(h.app._gen, GROUP, asked.id, h.app.account_epoch())
        self.assertEqual(run_of(h, asked)["state"], "running")
        call(h, "resume")
        wait_until(lambda: run_of(h, asked)["state"] == "stopped", what="the recall taken")

    def test_a_document_mention_waits(self):
        h = agent(self, auto_reply_docs=True)
        drained(h)
        h.world.mention_in_doc(DocMention("n1", "https://example.feishu.cn/docx/ExampleDoc001", "示例文档", "c1",
                                          "user_example_a", "示例同事甲", "@示例用户 这段对吗？", at=time.time()))
        time.sleep(0.1)
        self.assertEqual(h.http.starts(), [])
        h2 = h.restart()
        h2.wait_ok()
        self.assertIn("这段对吗", started(h2)["body"]["prompt"])

    def test_another_account_never_gets_it(self):
        h = agent(self)
        h.app.store.held_put("message", {"id": "m", "chat_id": GROUP, "position": 99, "text": "/agent 别人的", "mine": True,
                                         "at": time.time()}, "user_example_other")
        h.app._held = True
        h.app._replay_soon()
        wait_until(lambda: not h.app._held, what="let go")
        self.assertIsNone(h.app.store.message(GROUP, "m"))
        h.app.store.held_put("message", {"id": "m2"}, "x")
        h.app.store.held_put("sent", {"text": "x"})
        h.app.store.wipe_account_data("next")
        self.assertEqual([r["kind"] for r in h.app.store.held(("message", "sent"))], ["sent"])

    def test_one_that_cannot_be_handled_never_holds_up_the_rest(self):
        h = agent(self)
        drained(h)
        bad = h.world.push(GROUP, "user_example_a", "坏的一条")
        h.world.push(GROUP, "user_example_a", "好的一条")
        real = h.app.ingest
        h.app.ingest = lambda msgs, live, *a, **kw: (_ for _ in ()).throw(sqlite3.OperationalError("disk I/O error")) \
            if live and msgs[0].id == bad.id else real(msgs, live, *a, **kw)
        with self.assertLogs("openmate", "ERROR"):
            call(h, "resume")
            wait_until(lambda: not h.app._held, timeout=10, what="gone on")
        self.assertTrue(any(m["text"] == "好的一条" for m in h.app.store.inbox_rows(GROUP)))
        self.assertIn(GROUP, h.app._owed)  # read again as history, as a live message not stored always is

    def test_what_the_adapter_has_and_the_core_has_not(self):
        left = [3]
        with patch.object(FixtureBackend, "undelivered", lambda b: left[0]):
            h = agent(self)
            self.assertIn("inbound=3", call(h, "drain")["detail"])
            left[0] = 0
            wait_until(lambda: safe(call(h, "status")), what="safe")

    def test_background_reads_write_nothing_once_it_is_said(self):
        h = agent(self)
        drained(h)
        m = h.world.make(GROUP, "user_example_a", "补读来的")
        got = in_thread(h.app.ingest, [m], live=False)
        time.sleep(0.2)
        self.assertNotIn("result", got)  # held at its first write
        self.assertIsNone(h.app.store.message(GROUP, m.id))
        self.assertTrue(safe(call(h, "status")))
        call(h, "resume")
        got["join"]()
        self.assertEqual(len(got["result"]), 1)


class SendTest(unittest.TestCase):
    def test_a_send_on_its_way_is_waited_for(self):
        h = agent(self)
        h.world.send_delay = 0.5
        going = in_thread(h.c, "inbox.reply", thread="chat_example_dm_a", text="在路上", client_id="c-1")
        wait_until(lambda: h.app._inflight, what="on its way")
        seen = drained(h)
        self.assertIn("send=1", seen[0]["detail"])
        self.assertEqual([s["text"] for s in h.sent()], ["在路上"])  # out, and its outcome known, before "safe"
        self.assertEqual([r["state"] for r in h.app.store._all("SELECT state FROM sends")], ["done"])
        going["join"]()
        self.assertNotIn("error", going)

    def test_its_answer_is_out_before_safe(self):
        """A send whose answer the hub never got reads as failed there, and is asked for again."""
        h = agent(self)
        go, write = threading.Event(), h.peer._write
        self.addCleanup(go.set)
        h.peer._write = lambda o: (go.wait(5) if o.get("result") == {} else None, write(o))
        going = in_thread(h.c, "inbox.reply", thread="chat_example_dm_a", text="在路上", client_id="c-1")
        wait_until(h.sent, what="sent")
        for action in ("drain", "status", "status"):
            time.sleep(0.05)
            self.assertIn("send=1", call(h, action)["detail"])
        go.set()
        wait_until(lambda: safe(call(h, "status")), what="safe")
        going["join"]()
        self.assertEqual(going["result"], {})

    def test_nothing_new_goes_out(self):
        h = agent(self)
        drained(h)
        calls = [("connector.inbox.reply", {"thread": "chat_example_dm_a", "text": "新的", "client_id": "c-2"}),
                 ("connector.actions.do", {"name": h.cid + "_send", "request_id": "r3",
                                           "args": {"chat": GROUP, "text": "新的"}}),
                 ("connector.actions.describe", {"name": h.cid + "_send", "args": {"chat": GROUP, "text": "新的"}}),
                 ("channel.send", {"ref": "x", "text": "新的", "kind": "push"}),
                 ("connector.logout", {}), ("connector.login.step", {"step": ""}),
                 ("ui.action", {"contribution": "chats", "action": "x"})]
        for method, params in calls:
            with self.subTest(method):
                with self.assertRaises(HubSideError) as e:
                    h.hub.request(method, dict({"contribution": h.cid}, **params))
                self.assertEqual(e.exception.code, "busy")  # (channel.send: the hub tries again by itself)
        self.assertEqual(h.c("outbound.send", channel="lark", request_key="k", text="新的", target=GROUP)["outcome"],
                         "unavailable")
        self.assertEqual(h.sent(), [])
        self.assertEqual(h.app.store._all("SELECT * FROM sends"), [])  # no key taken: the same request may come again
        call(h, "resume")
        h.hub.request(calls[0][0], dict({"contribution": h.cid}, **calls[0][1]))
        self.assertEqual([s["text"] for s in h.sent()], ["新的"])

    def test_the_ledger_row_not_written_yet_outlives_a_stop(self):
        h = agent(self, timing=fast(sent_retry=(30.0, 30.0)))

        def busy(params):
            raise HubSideError("rate_limited", "later", {"retry_after": 30})

        h.hub.sent_answer = busy
        h.app.record_sent(GROUP, "发过的一句", "msg_x", setting="agent")
        wait_until(lambda: h.app.store.held(("sent",)), what="waiting for another try")
        drained(h)  # does not wait those 30 s
        h2 = h.restart()
        wait_until(lambda: h2.hub.sent_records, what="told by the next program")
        self.assertEqual([r["message_ref"] for r in h2.hub.sent_records], ["msg_x"])
        self.assertEqual(h2.app.store.held(("sent",)), [])

    def test_the_ledger_row_goes_on_after_resume(self):
        h = agent(self, timing=fast(sent_retry=(0.3, 0.3)))
        first = [1]

        def busy(params):
            if first and first.pop():
                raise HubSideError("", "the ledger could not be written")

        h.hub.sent_answer = busy
        h.app.record_sent(GROUP, "发过的一句", "msg_y", setting="agent")
        wait_until(lambda: h.app.store.held(("sent",)), what="waiting for another try")
        drained(h)
        time.sleep(0.5)
        self.assertEqual(h.hub.sent_records, [])  # held past its wait
        call(h, "resume")
        wait_until(lambda: h.hub.sent_records, what="told")
        self.assertEqual(len(h.hub.sent_records), 1)

    def test_a_renewed_sign_in_is_never_left_behind(self):
        h = agent(self)
        drained(h)
        h.hub.secrets_delay = 0.3
        h.app._credentials_rotated({"fixture_token": "new", "user": "user_example_me"})
        self.assertEqual(call(h, "status")["detail"], "sign-in=1")  # safe no more until it is sealed
        wait_until(lambda: safe(call(h, "status")), what="sealed")
        self.assertEqual(secret_json(h.hub.secrets[h.cid])["fixture_token"], "new")


class AgentTest(unittest.TestCase):
    def test_a_request_under_way_is_no_reason_to_wait(self):
        """A conversation may run for hours in Persona: the next program reads on from where this one was."""
        h = agent(self)
        asked = ask(h, "/agent 查一下发布时间")
        run = running(h, asked)
        h.http.add(run["session_id"], "assistant", "text", "周四上午")
        wait_until(lambda: (run_of(h, asked).get("last_text") or {}).get("text"), what="its words read")
        began = time.monotonic()
        drained(h)
        self.assertLess(time.monotonic() - began, 1.0)
        seq = run_of(h, asked)["last_seq"]
        h.http.end_turn(run["session_id"])  # the turn ends while nobody polls
        time.sleep(0.3)
        self.assertEqual(replies(h), [])
        self.assertEqual(run_of(h, asked)["last_seq"], seq)
        h2 = h.restart(data_dir=cut_copy(self, h))
        h2.wait_ok()
        wait_until(lambda: replies(h2), what="the answer")
        time.sleep(0.3)
        self.assertEqual(len(replies(h2)), 1)
        self.assertIn("周四上午", replies(h2)[0]["text"])

    def test_resume_answers_once(self):
        h = agent(self)
        asked = ask(h, "/agent 查一下发布时间")
        run = running(h, asked)
        drained(h)
        h.http.add(run["session_id"], "assistant", "text", "周四上午")
        h.http.end_turn(run["session_id"])
        time.sleep(0.2)
        self.assertEqual(replies(h), [])
        call(h, "resume")
        wait_until(lambda: replies(h), what="the answer")
        time.sleep(0.3)
        self.assertEqual(len(replies(h)), 1)

    def test_an_answer_claimed_is_posted_first(self):
        """Between the claim of a turn's last words and their send a restart would lose them (_settle_claim)."""
        h = agent(self)
        asked = ask(h, "/agent 查一下发布时间")
        run = running(h, asked)
        h.world.send_delay = 0.6
        h.http.add(run["session_id"], "assistant", "text", "周四上午")
        h.http.end_turn(run["session_id"])
        wait_until(lambda: run_of(h, asked).get("fallback") == "claimed", what="claimed")
        self.assertFalse(safe(call(h, "drain")))
        wait_until(lambda: safe(call(h, "status")), what="safe")
        self.assertEqual(run_of(h, asked)["fallback"], "sent")
        self.assertEqual(len(replies(h)), 1)

    def test_a_reply_through_the_tool(self):
        h = agent(self)
        asked = ask(h, "/agent 查一下发布时间")
        run = running(h, asked)
        with h.app.gate.unit("else"):  # something else under way: "safe" was not said yet
            self.assertFalse(safe(call(h, "drain")))
            self.assertIn("已回复", h.tool("agent_reply", request=run["id"], text="周四上午"))
        drained(h)
        with self.assertRaises(HubSideError) as e:
            h.tool("agent_reply", request=run["id"], text="再补一句")
        self.assertEqual(e.exception.code, "busy")
        self.assertEqual(len(replies(h)), 1)
        self.assertEqual(run_of(h, asked)["reply_inflight"], 0)  # no place held for it
        call(h, "resume")
        self.assertIn("已回复", h.tool("agent_reply", request=run["id"], text="再补一句"))
        self.assertEqual(len(replies(h)), 2)

    def test_a_reply_on_its_way(self):
        h = agent(self)
        asked = ask(h, "/agent 查一下发布时间")
        run = running(h, asked)
        h.world.send_delay = 0.5
        going = in_thread(h.tool, "agent_reply", request=run["id"], text="周四上午")
        wait_until(lambda: run_of(h, asked)["reply_inflight"], what="its place held")
        drained(h)
        cur = run_of(h, asked)
        self.assertEqual((cur["replies"], cur["reply_inflight"]), (1, 0))
        going["join"]()
        self.assertIn("已回复", going["result"])

    def test_a_start_waiting_for_the_hub_goes_on_after_either(self):
        """The conversation's operation id is in the store: asked again under it, the hub never starts two."""
        for go in ("restart", "resume"):
            with self.subTest(go):
                h = agent(self, timing=fast(agent_hub_wait=60.0))
                h.http.start_script = [(503, {"error": "稍后再试", "code": "assistant_offline", "retryable": True,
                                              "delivered": "none"})] * 3
                with patch.object(type(h.app.hub), "health", side_effect=HubError(0, "连不上", NOT_CONNECTED)):
                    asked = ask(h, "/agent 查一下发布时间")
                    wait_until(lambda: run_of(h, asked).get("start_op"), what="its operation kept")
                    drained(h)
                    op = run_of(h, asked)["start_op"]
                time.sleep(0.2)
                self.assertEqual(h.http.starts(), [])  # nothing is asked while it drains
                h.http.start_script = []
                if go == "restart":
                    h = h.restart()
                    h.wait_ok()
                else:
                    call(h, "resume")
                run = running(h, asked)
                self.assertEqual([r["op"] for r in h.http.starts()], [op])
                self.assertEqual(len(h.http.sessions), 1)
                self.assertTrue(run["session_id"])

    def test_a_start_not_ready_yet_is_kept_and_asks_nothing(self):
        """Still gathering its context when the drain comes: waited for till its operation is kept, no longer."""
        for go in ("restart", "resume"):
            with self.subTest(go):
                h = agent(self)
                hold = threading.Event()
                self.addCleanup(hold.set)
                build = h.app.agent.build_prompt
                h.app.agent.build_prompt = lambda *a: hold.wait(10) and build(*a)
                asked = ask(h, "/agent 查一下发布时间")
                wait_until(lambda: run_of(h, asked)["id"] in h.app.agent._starting_now, what="starting")
                self.assertFalse(safe(call(h, "drain")))
                hold.set()
                wait_until(lambda: safe(call(h, "status")), what="safe")
                op = run_of(h, asked)["start_op"]
                time.sleep(0.1)
                self.assertEqual(h.http.starts(), [])
                if go == "restart":
                    h = h.restart()
                    h.wait_ok()
                else:
                    call(h, "resume")
                running(h, asked)
                self.assertEqual([r["op"] for r in h.http.starts()], [op])

    def test_a_follow_up_not_sent_yet_is_waited_for(self):
        """Nothing in the store says how a restart would go on with it: never "safe" over it."""
        h = agent(self, timing=fast(agent_hub_wait=60.0))
        first = ask(h, "/agent 查一下发布时间")
        run = running(h, first)
        h.http.end_turn(run["session_id"])
        wait_until(lambda: run_of(h, first)["state"] == "done", what="the first one over")
        with patch.object(type(h.app.hub), "health", side_effect=HubError(0, "连不上", NOT_CONNECTED)):
            second = ask(h, "/agent 那周五呢", root_id=first.id, thread_id=first.id)
            wait_until(lambda: run_of(h, second)["id"] in h.app.agent._starting_now, what="starting")
            time.sleep(0.2)
            call(h, "drain")
            for _ in range(10):
                self.assertFalse(safe(call(h, "status")))
                time.sleep(0.03)
        wait_until(lambda: safe(call(h, "status")), what="safe once it was sent")
        self.assertEqual(run_of(h, second)["state"], "running")
        self.assertEqual(len(h.http.messages_to("mac-example", run["session_id"])), 1)

    def test_a_follow_up_handed_on_and_not_confirmed_yet(self):
        """Whether the task's Agent got it is being looked for: the next program goes on looking, and the stop that
        comes meanwhile is no /stop (the conversation goes on)."""
        h, first, _, sid = dispatched(self)
        h.app.timing.agent_send_wait = 60.0
        h.http.send_outcomes = [(200, "unknown", "unknown", False)]
        second = follow_up(h, first, "/agent 顺便改一下 README")
        wait_until(lambda: run_of(h, second).get("forward_wait_until"), what="being looked for")
        drained(h)
        h.app._ui().close = lambda: time.sleep(0.3)  # (the program takes a moment to stop)
        h2 = h.restart()
        h2.wait_ok()
        time.sleep(0.3)
        self.assertEqual(h2.http.posts("/stop"), [])
        self.assertEqual(h2.http.posts("/interrupt"), [])
        wait_until(lambda: run_of(h2, second)["state"] == "forwarded", what="handed on")
        text = [i for i in h2.http.sessions["agent-1"]["items"] if "顺便改一下 README" in i.get("text", "")]
        self.assertEqual(len(text), 1)

    def test_a_request_during_the_drain_starts_once(self):
        h = agent(self)
        drained(h)
        asked = ask(h, "/agent 查一下发布时间")
        time.sleep(0.2)
        self.assertEqual(h.http.starts(), [])
        self.assertTrue(safe(call(h, "status")))
        h2 = h.restart()
        h2.wait_ok()
        running(h2, asked)
        h3 = h2.restart()
        h3.wait_ok()
        time.sleep(0.3)
        self.assertEqual(len(h3.http.starts()), 1)


class ProcessTest(unittest.TestCase):
    """The real program (main.run) over its stdin and stdout, asked as the hub asks, killed with SIGKILL."""

    def program(self, data_dir, http, secrets, ids=100):
        """(process, the hub's end of its pipes, the test's own line to its chat service)"""
        where = tempfile.mkdtemp(prefix="om-")
        self.addCleanup(shutil.rmtree, where, True)
        path = os.path.join(where, "s")
        p = subprocess.Popen([sys.executable, "-I", "-B", os.path.join(ROOT, "tests", "drain_program.py"), path, str(ids)],
                             stdin=subprocess.PIPE, stdout=subprocess.PIPE, stderr=subprocess.DEVNULL)
        hub = StdioHub(p.stdout, p.stdin)
        hub.secrets.update(secrets)
        control = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
        wait_until(lambda: control.connect_ex(path) == 0, what="its control socket")
        line = control.makefile("rw", encoding="utf-8")

        def world(**cmd):
            line.write(json.dumps(cmd, ensure_ascii=False) + "\n")
            line.flush()
            return json.loads(line.readline())

        def end():
            if p.poll() is None:
                p.kill()
            p.wait(10)
            for f in (line, control, p.stdin, p.stdout):
                try:
                    f.close()
                except OSError:
                    pass

        self.addCleanup(end)
        hub.request("initialize", {
            "protocol": 1, "hub": {"url": http.url, "token": TOKEN, "scopes": ["agents.control", "agents.read"]},
            "extension": {"id": "openmate-wechat", "data_dir": data_dir}, "config": {"agent": True},
            "active": {"connectors": ["matewechat"]}})
        return p, hub, world

    def test_drain_then_killed_or_stopped(self):
        for how in ("killed", "stopped"):
            with self.subTest(how):
                http = FakeHubHTTP()
                self.addCleanup(http.close)
                data = tempfile.mkdtemp(prefix="openmate-test-")
                self.addCleanup(shutil.rmtree, data, True)
                p, hub, world = self.program(data, http, {})
                c = lambda m, **kw: hub.request("connector." + m, dict(kw, contribution="matewechat"))  # noqa: E731
                step = c("login.step", step="", values={})
                while not step.get("done"):
                    step = c("login.step", step=step["step"])
                wait_until(lambda: c("status")["state"] == "ok", what="signed in")
                hub.request("ping", {})
                world(push=[TEAM, "me", "/agent 上线时间？"])
                wait_until(lambda: http.sessions, what="its conversation")
                sid = next(iter(http.sessions))
                # as drainPackageWriter does: drain, then status every 250 ms
                replies = [hub.request("drain", {"action": "drain", "reason": "package_replace", "timeout_ms": 30000})]
                while not safe(replies[-1]):
                    self.assertLess(len(replies), 40, replies)
                    time.sleep(0.25)
                    replies.append(hub.request("drain", {"action": "status", "reason": "package_replace",
                                                         "timeout_ms": 30000 - 250 * len(replies)}))
                world(push=[TEAM, "me", "/agent 第二件事"])  # after the answer, before the stop
                http.add(sid, "assistant", "text", "周四上午")
                http.end_turn(sid)
                if how == "killed":
                    p.send_signal(signal.SIGKILL)
                else:
                    p.stdin.close()  # as the hub stops a program
                self.assertEqual(p.wait(10), -signal.SIGKILL if how == "killed" else 0)
                self.assertEqual(len(http.starts()), 1)
                p2, hub2, world2 = self.program(data, http, hub.secrets, 200)
                wait_until(lambda: len(http.starts()) == 2, timeout=10, what="the second request started")
                wait_until(lambda: any("周四上午" in t for t in world2()), timeout=10, what="the first answered")
                time.sleep(0.5)
                self.assertEqual(sum("周四上午" in t for t in world2()), 1)
                self.assertEqual(len(http.starts()), 2)
                self.assertEqual(sum("第二件事" in r["body"]["prompt"] for r in http.starts()), 1)


if __name__ == "__main__":
    unittest.main()
