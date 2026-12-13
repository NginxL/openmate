"""A reply the extension stopped in the middle of (a crash, a restart) at each point of its way: after its place was
held, after it went out, and before its bookkeeping. The next start settles the place it held by the send journal:
surely not sent, the place is free again; gone, it is recorded; may have gone, it keeps the one reply taken. Nothing
goes out twice, asked again with the same words or reworded, and the turn's end posts no second answer either.

Each cut is the store as it was at that point (an SQLite backup taken there), and the next run of the program starts
on it with the same world: what a process killed there leaves behind."""

try:  # first: every temporary directory of this run in one, removed at its end
    import _runtmp  # noqa: F401
except ImportError:  # (started by its path from elsewhere: its directory is not on the path)
    pass
import os
import shutil
import sqlite3
import tempfile
import time
import unittest
from unittest.mock import patch

from harness import HubSideError, wait_until
from test_agent import agent, ask, replies, running
from test_docreply import doc_run, make as doc_make, mention
from test_wechat_platform import wechat


class Cut(Exception):
    """The extension stops here: what its store holds now is all the next start finds."""


def _snapshot(h, test) -> str:
    where = tempfile.mkdtemp(prefix="openmate-cut-")
    test.addCleanup(shutil.rmtree, where, True)
    path = os.path.join(where, "openmate.db")
    src, dst = sqlite3.connect(os.path.join(h.data_dir, "openmate.db")), sqlite3.connect(path)
    try:
        src.backup(dst)  # what is committed now: every write is one transaction
    finally:
        src.close()
        dst.close()
    return path


def cut_and_restart(test, h, arm, request: str, text: str):
    """agent_reply(request, text) with the extension stopped at the point arm(h, stop) marks (stop() there takes the
    store as it is and ends the call, the first time only), then the next run of the program on that store."""
    taken = []

    def stop():
        if not taken:
            taken.append(_snapshot(h, test))
            raise Cut()

    arm(h, stop)
    with test.assertRaises(HubSideError):
        h.tool("agent_reply", request=request, text=text)
    test.assertEqual(len(taken), 1, "stopped at its point")
    h.close()
    for ext in ("", "-wal", "-shm"):
        try:
            os.remove(os.path.join(h.data_dir, "openmate.db" + ext))
        except FileNotFoundError:
            pass
    shutil.copyfile(taken[0], os.path.join(h.data_dir, "openmate.db"))
    h2 = h.restart(platform=h.platform)
    h2.wait_ok()
    return h2


def after_the_hold(h, stop):
    """Right after the reply's place is held (written with the run), before anything is sent."""
    put = h.app.store.run_put

    def run_put(run, now=None):
        ok = put(run, now)
        if int(run.get("reply_inflight") or 0) > 0:
            stop()
        return ok

    h.app.store.run_put = run_put


def after_the_send(h, stop):
    """Right after the message went out, before the send journal was told (it stays "sending")."""
    backend = h.app.backend
    for name in ("send", "reply_doc_comment"):
        def went(*a, _real=getattr(backend, name), **kw):
            ref = _real(*a, **kw)
            stop()
            return ref

        setattr(backend, name, went)


def before_the_bookkeeping(h, stop):
    """Right after the send journal recorded it done, before the run was told."""
    finish = h.app.store.send_finish

    def send_finish(key, state, result, now=None):
        finish(key, state, result, now)
        if state == "done":
            stop()

    h.app.store.send_finish = send_finish


def end_turn(h, run, words="一切正常，没有告警。"):
    h.http.add(run["session_id"], "assistant", "text", words)
    h.http.end_turn(run["session_id"])
    wait_until(lambda: h.app.store.run_get(run["id"])["state"] == "done", what="the turn's end")
    time.sleep(0.3)  # a fallback, if any, has gone by now


class WeChatCutOffReplyTest(unittest.TestCase):
    """WeChat answers a request once (no editing): a place left held refused every answer after it."""

    def setUp(self):
        self.h = wechat(self)
        self.run = running(self.h, ask(self.h, "/agent 状态"))
        self.before = len(self.h.sent())

    def held(self, h):
        cur = h.app.store.run_get(self.run["id"])
        return cur["reply_inflight"], cur["replies"], cur.get("reply_ids") or [], cur.get("reply_holds") or {}

    def test_cut_after_the_hold_the_same_answer_goes_once(self):
        h = cut_and_restart(self, self.h, after_the_hold, self.run["id"], "一切正常。")
        self.assertEqual(len(h.sent()), self.before, "nothing went out before the stop")
        self.assertEqual(self.held(h), (0, 0, [], {}), "surely not sent: the place is free again")
        h.tool("agent_reply", request=self.run["id"], text="一切正常。")
        self.assertEqual(len(h.sent()), self.before + 1)
        self.assertTrue(h.sent()[-1]["text"].startswith("一切正常。"))
        self.assertIn("已回复", h.tool("agent_reply", request=self.run["id"], text="一切正常。"), "asked again: what it got")
        end_turn(h, self.run)
        self.assertEqual(len(h.sent()), self.before + 1, "once, and no fallback after it")

    def test_cut_after_the_hold_a_reworded_answer_goes_once(self):
        h = cut_and_restart(self, self.h, after_the_hold, self.run["id"], "一切正常。")
        h.tool("agent_reply", request=self.run["id"], text="一切正常，没有告警。")
        with self.assertRaises(HubSideError):
            h.tool("agent_reply", request=self.run["id"], text="一切正常。")  # the first words after all: one reply
        self.assertEqual(len(h.sent()), self.before + 1)
        self.assertTrue(h.sent()[-1]["text"].startswith("一切正常，没有告警。"))

    def test_cut_after_the_hold_the_turn_end_still_answers(self):
        h = cut_and_restart(self, self.h, after_the_hold, self.run["id"], "一切正常。")
        end_turn(h, self.run)
        self.assertEqual(len(h.sent()), self.before + 1, "the turn's last words went as its answer")
        self.assertTrue(h.sent()[-1]["text"].startswith("一切正常，没有告警。"))
        with self.assertRaises(HubSideError):
            h.tool("agent_reply", request=self.run["id"], text="一切正常。")
        self.assertEqual(len(h.sent()), self.before + 1)

    def test_cut_after_the_send_keeps_the_one_reply_taken(self):
        h = cut_and_restart(self, self.h, after_the_send, self.run["id"], "一切正常。")
        self.assertEqual(len(h.sent()), self.before + 1, "it went out before the stop")
        self.assertEqual(self.held(h), (0, 1, [], {}), "it may have gone: counted as the one reply")
        for again in ("一切正常。", "一切正常，没有告警。"):  # the same words and reworded ones
            with self.assertRaises(HubSideError) as e:
                h.tool("agent_reply", request=self.run["id"], text=again)
            self.assertIn("只回复一次", e.exception.message)
        end_turn(h, self.run)
        self.assertEqual(len(h.sent()), self.before + 1, "never a second answer, nor a fallback")

    def test_cut_before_the_bookkeeping_records_the_reply(self):
        h = cut_and_restart(self, self.h, before_the_bookkeeping, self.run["id"], "一切正常。")
        self.assertEqual(len(h.sent()), self.before + 1)
        mid = h.sent()[-1]["id"]
        self.assertEqual(self.held(h), (0, 1, [mid], {}), "it went: recorded as if it had come back")
        self.assertIn(mid, h.tool("agent_reply", request=self.run["id"], text="一切正常。"), "asked again: what it got")
        with self.assertRaises(HubSideError):
            h.tool("agent_reply", request=self.run["id"], text="一切正常，没有告警。")
        end_turn(h, self.run)
        self.assertEqual(len(h.sent()), self.before + 1)

    def test_a_reply_cut_short_in_this_process_gives_its_place_back(self):
        h = self.h
        with patch.object(h.app.agent, "_marked", side_effect=RuntimeError("a bug before the send")):
            with self.assertRaises(HubSideError):
                h.tool("agent_reply", request=self.run["id"], text="一切正常。")
        self.assertEqual(self.held(h), (0, 0, [], {}), "nothing in the journal: surely not sent")
        h.tool("agent_reply", request=self.run["id"], text="一切正常，没有告警。")
        self.assertEqual(len(h.sent()), self.before + 1)


class FeishuCutOffReplyTest(unittest.TestCase):
    """Feishu takes more than one reply for a chat's request, but the turn's end posts its last words when nothing
    answered: a reply that may have gone must count, one surely not sent must not."""

    def test_cut_after_the_send_posts_no_fallback(self):
        h = agent(self)
        run = running(h, ask(h, "/agent 状态"))
        h = cut_and_restart(self, h, after_the_send, run["id"], "一切正常。")
        self.assertEqual(len(replies(h)), 1, "it went out before the stop")
        cur = h.app.store.run_get(run["id"])
        self.assertEqual((cur["reply_inflight"], cur["replies"]), (0, 1))
        with self.assertRaises(HubSideError) as e:
            h.tool("agent_reply", request=run["id"], text="一切正常。")  # the same words: never sent again
        self.assertIn("不确定", e.exception.message)
        end_turn(h, run, "一切正常。最后的总结。")
        self.assertEqual(len(replies(h)), 1, "the turn's last words are no second answer")

    def test_cut_after_the_hold_the_turn_end_still_answers(self):
        h = agent(self)
        run = running(h, ask(h, "/agent 状态"))
        h = cut_and_restart(self, h, after_the_hold, run["id"], "一切正常。")
        self.assertEqual(replies(h), [])
        end_turn(h, run, "一切正常。最后的总结。")
        self.assertEqual([s["text"].split("\n\n")[0] for s in replies(h)], ["一切正常。最后的总结。"])


class DocCutOffReplyTest(unittest.TestCase):
    """A document's comment is answered once whatever its words (one journal key per task)."""

    def test_cut_after_the_hold_a_reworded_comment_goes_once(self):
        h = doc_make(self)
        mention(h)
        run = doc_run(h)
        h = cut_and_restart(self, h, after_the_hold, run["id"], "第一次")
        self.assertEqual(h.world.doc_replies, [])
        h.tool("agent_reply", request=run["id"], text="换个说法回一次")
        self.assertIn("已回复", h.tool("agent_reply", request=run["id"], text="第一次"), "the one comment's answer")
        self.assertEqual([r[2].split("\n\n")[0] for r in h.world.doc_replies], ["换个说法回一次"])

    def test_cut_after_the_send_is_never_sent_again(self):
        h = doc_make(self)
        mention(h)
        run = doc_run(h)
        h = cut_and_restart(self, h, after_the_send, run["id"], "第一次")
        self.assertEqual(len(h.world.doc_replies), 1)
        cur = h.app.store.run_get(run["id"])
        self.assertEqual((cur["reply_inflight"], cur["replies"]), (0, 1))
        for again in ("第一次", "换个说法回一次"):
            with self.assertRaises(HubSideError):
                h.tool("agent_reply", request=run["id"], text=again)
        self.assertEqual(len(h.world.doc_replies), 1)


class SettleAtStartTest(unittest.TestCase):
    def test_each_hold_by_its_journal_and_an_unkeyed_count_left_alone(self):
        h = agent(self)
        st = h.app.store
        now = time.time()
        rid, old = "omr_" + "1" * 20, "omr_" + "2" * 20
        keys = {t: "agent:%s:%s" % (rid, t * 32) for t in ("a", "b", "c")}
        st.send_claim(keys["b"], "agent")  # cut off while sending: uncertain at the next start
        st.send_claim(keys["c"], "agent")
        st.send_finish(keys["c"], "done", {"text": "已回复", "message_ref": "om_done"})
        base = {"chat_id": "chat_example_team", "thread_key": "m", "root_id": "", "fallback": "", "replies": 0,
                "reply_ids": []}
        # three holds and one count a version before this held (no key: nothing tells whether it went)
        st.run_put(dict(base, id=rid, request_id="m1", state="done", created=now, reply_inflight=4,
                        reply_holds={"h1": keys["a"], "h2": keys["b"], "h3": keys["c"]}))
        # one older than the journal's keep: no entry may mean pruned since, so it may have gone (kept by its 🤔)
        st.run_put(dict(base, id=old, request_id="m2", state="done", created=now - 31 * 86400, reply_inflight=1,
                        awaiting="open", awaiting_since=now, reply_holds={"h4": "agent:%s:%s" % (old, "d" * 32)}))
        h = h.restart()
        h.wait_ok()
        cur = h.app.store.run_get(rid)
        self.assertEqual((cur["reply_inflight"], cur["replies"], cur["reply_ids"], cur.get("reply_holds")),
                         (1, 2, ["om_done"], None))
        cur = h.app.store.run_get(old)
        self.assertEqual((cur["reply_inflight"], cur["replies"], cur.get("reply_holds")), (0, 1, None))
        self.assertEqual(h.app.store.send_get(keys["b"])["state"], "uncertain")
        self.assertIsNone(h.app.store.send_get(keys["a"]), "nothing claimed for it, nothing sent")


if __name__ == "__main__":
    unittest.main()
