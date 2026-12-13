"""A reply the extension stopped in the middle of (a crash, a restart) at each point of its way: after its place was
held, after it went out, and before its bookkeeping; and the fallback and the timeout notice, cut off after they were
claimed. The next start settles what was held by the send journal, before anything else reads a run or the journal is
pruned: surely not sent, the place is free again (and an end decided meanwhile is decided again); gone, it is recorded;
may have gone, it keeps the one reply taken. Nothing goes out twice, asked again with the same words or reworded, nor
as a fallback and then the same words again.

Each cut is the store as it was at that point (an SQLite backup taken there), and the next run of the program starts
on it with the same world: what a process killed there leaves behind. Each test counts what really went out."""

try:  # first: every temporary directory of this run in one, removed at its end
    import _runtmp  # noqa: F401
except ImportError:  # (started by its path from elsewhere: its directory is not on the path)
    pass
import hashlib
import json
import os
import shutil
import sqlite3
import tempfile
import threading
import time
import unittest
from unittest.mock import patch

from harness import Harness, HubSideError, fast, wait_until
from openmate_core.agent import AgentRunner
from openmate_core.backend import BackendError, SendRejected
from openmate_core.store import Store
from test_agent import SUFFIX, agent, ask, replies, running
from test_agent_forward import dispatched, forwarded, went_to_the_assistant
from test_docreply import doc_run, make as doc_make, mention
from test_wechat_platform import TEAM, wechat

DAY = 86400.0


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


def cut(test, h, arm, act, must_stop=True) -> str:
    """act() with the extension stopped at the point arm(h, stop) marks (stop() there takes the store as it is and ends
    what is under way there, the first time only); the store taken there. must_stop=False: a point that may never come
    (then the store as act() left it)."""
    taken = []

    def stop():
        if not taken:
            taken.append(_snapshot(h, test))
            _killed(h)
            raise Cut()

    arm(h, stop)
    act()
    if must_stop:
        wait_until(lambda: taken, what="the stop at its point")
    elif not taken:
        taken.append(_snapshot(h, test))
    return taken[0]


def _killed(h) -> None:
    """A killed process does nothing more: what this one would still do after the stop (its runner's threads, a send
    under way) never reaches the world, which the next run shares."""
    h.app.agent.enabled = False
    h.app.agent._stop.set()
    backend = h.app.backend

    def refused(*a, **kw):
        raise SendRejected("the process was stopped")

    def unavailable(*a, **kw):
        raise BackendError("the process was stopped", "unavailable")

    for name in ("send", "send_image"):
        setattr(backend, name, refused)
    for name in ("reply_doc_comment", "edit", "react", "unreact"):
        setattr(backend, name, unavailable)


def aged(snapshot: str, run_id: str, seconds: float) -> None:
    """The run in the store taken at a cut, as if it had ended (and been written) seconds earlier."""
    db = sqlite3.connect(snapshot)
    try:
        with db:
            updated, data = db.execute("SELECT updated, data FROM runs WHERE id = ?", (run_id,)).fetchone()
            run = json.loads(data)
            if run.get("ended_at"):
                run["ended_at"] -= seconds
            db.execute("UPDATE runs SET updated = ?, data = ? WHERE id = ?",
                       (updated - seconds, json.dumps(run, ensure_ascii=False), run_id))
    finally:
        db.close()


def as_a_version_before(snapshot: str, run_id: str, age: float) -> None:
    """The run in the store taken at a cut as a version before this one would have left it, age seconds ago: none of
    this version's fields (its fallback's words, when it ended), created and last written that much earlier."""
    db = sqlite3.connect(snapshot)
    try:
        with db:
            created, updated, data = db.execute("SELECT created, updated, data FROM runs WHERE id = ?",
                                                (run_id,)).fetchone()
            run = json.loads(data)
            for k in ("fallback_text", "ended_at", "reply_holds"):
                run.pop(k, None)
            db.execute("UPDATE runs SET created = ?, updated = ?, data = ? WHERE id = ?",
                       (created - age, updated - age, json.dumps(run, ensure_ascii=False), run_id))
    finally:
        db.close()


def ended_ahead(snapshot: str, run_id: str, ahead: float) -> None:
    """The run in the store taken at a cut as if it had ended with the clock `ahead` seconds fast (set back since):
    its end reads as in the future."""
    db = sqlite3.connect(snapshot)
    try:
        with db:
            data, = db.execute("SELECT data FROM runs WHERE id = ?", (run_id,)).fetchone()
            run = json.loads(data)
            run["ended_at"] = time.time() + ahead
            db.execute("UPDATE runs SET data = ? WHERE id = ?", (json.dumps(run, ensure_ascii=False), run_id))
    finally:
        db.close()


def restart_on(test, h, snapshot: str):
    """The next run of the program, on the store taken at a cut."""
    h.close()
    wait_until(lambda: h.world.listener is None, what="the stopped run's live link gone")
    for ext in ("", "-wal", "-shm"):
        try:
            os.remove(os.path.join(h.data_dir, "openmate.db" + ext))
        except FileNotFoundError:
            pass
    shutil.copyfile(snapshot, os.path.join(h.data_dir, "openmate.db"))
    h2 = h.restart(platform=h.platform)
    h2.wait_ok()
    return h2


def reply(test, h, request: str, text: str, must_stop=True, **more):
    """The act of a cut: agent_reply(request, text), which the stop ends (when it comes)."""
    def act():
        try:
            h.tool("agent_reply", request=request, text=text, **more)
        except HubSideError:
            return
        test.assertFalse(must_stop, "the reply was meant to be stopped")

    return act


def cut_reply(test, h, arm, request: str, text: str, must_stop=True, **more):
    return restart_on(test, h, cut(test, h, arm, reply(test, h, request, text, must_stop, **more), must_stop))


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


def after_its_send(what):
    """Right after the journal recorded the run's fallback or timeout notice (what) done, before the run was told."""
    def arm(h, stop):
        finish = h.app.store.send_finish

        def send_finish(key, state, result, now=None):
            finish(key, state, result, now)
            if state == "done" and key.endswith(":" + what):
                stop()

        h.app.store.send_finish = send_finish

    return arm


def clock_ahead(days=31):
    """A start whose clock is days ahead, as its journal prune sees it."""
    real = Store.sends_prune

    def ahead(store, before, *a, **kw):
        return real(store, before + days * DAY, *a, **kw)

    return patch.object(Store, "sends_prune", ahead)


def after_the_claim(field):
    """Right after the run claimed its fallback or its timeout notice (field), before its send was taken."""
    def arm(h, stop):
        put = h.app.store.run_put

        def run_put(run, now=None):
            ok = put(run, now)
            if run.get(field) == "claimed":
                stop()
            return ok

        h.app.store.run_put = run_put

    return arm


def ended(h, run):
    """The run's end and what it posts are over: not running, its fallback not on its way, nothing to decide again."""
    def over():
        cur = h.app.store.run_get(run["id"])
        return (cur["state"] != "running" and "claimed" not in (cur.get("fallback"), cur.get("timeout_notice"))
                and not cur.get("end_again"))

    wait_until(over, what="the turn's end and its fallback, if any")


def end_turn(h, run, words="一切正常，没有告警。"):
    h.http.add(run["session_id"], "assistant", "text", words)
    h.http.end_turn(run["session_id"])
    ended(h, run)


def fallback_sent(h, run):
    wait_until(lambda: h.app.store.run_get(run["id"]).get("fallback") == "sent", what="the fallback")


def failing_once(key: str, failed: list, times: int = 1):
    """Store.send_get failing for key (an SQLite error) the first `times` times, as it may at start."""
    real = Store.send_get

    def send_get(store, k):
        if k == key and len(failed) < times:
            failed.append(k)
            raise sqlite3.OperationalError("database is locked")
        return real(store, k)

    return patch.object(Store, "send_get", send_get)


def ended_while_held(sid: str, run_id: str, words: str, then):
    """An arm: the reply holds its place while its turn ends (with words as its last; the end posts nothing for it),
    then then(h, stop) (a cut: stop(); a refusal: set it up) before the reply's send."""
    def arm(h, stop):
        deliver, once = h.app.agent._deliver_reply, []

        def held_while_it_ends(*a, **kw):
            if not once:  # (the first reply only)
                once.append(1)
                h.http.add(sid, "assistant", "text", words)
                h.http.end_turn(sid)
                wait_until(lambda: h.app.store.run_get(run_id)["state"] == "done", what="the end while held")
                then(h, stop)
            return deliver(*a, **kw)

        h.app.agent._deliver_reply = held_while_it_ends

    return arm


class WeChatCutOffReplyTest(unittest.TestCase):
    """WeChat answers a request once (no editing): a place left held refused every answer after it."""

    def setUp(self):
        self.h = wechat(self)
        self.run = running(self.h, ask(self.h, "/agent 状态"))
        self.before = len(self.h.sent())

    def held(self, h):
        cur = h.app.store.run_get(self.run["id"])
        return cur["reply_inflight"], cur["replies"], cur.get("reply_ids") or [], cur.get("reply_holds") or {}

    def answered_once(self, h, text):
        """text asked again: what the request got (the reply's own result, or "one reply" refused), nothing sent."""
        n = len(h.sent())
        try:
            self.assertIn("已回复", h.tool("agent_reply", request=self.run["id"], text=text))
        except HubSideError as e:
            self.assertIn("只回复一次", e.message)
        self.assertEqual(len(h.sent()), n, "asked again: nothing more went out")

    def refused(self, h, *texts):
        for text in texts:
            with self.assertRaises(HubSideError) as e:
                h.tool("agent_reply", request=self.run["id"], text=text)
            self.assertIn("只回复一次", e.exception.message)

    def test_cut_after_the_hold_the_same_answer_goes_once(self):
        h = cut_reply(self, self.h, after_the_hold, self.run["id"], "一切正常。")
        self.assertEqual(len(h.sent()), self.before, "nothing went out before the stop")
        self.assertEqual(self.held(h), (0, 0, [], {}), "surely not sent: the place is free again")
        h.tool("agent_reply", request=self.run["id"], text="一切正常。")
        self.assertEqual(len(h.sent()), self.before + 1)
        self.assertTrue(h.sent()[-1]["text"].startswith("一切正常。"))
        self.assertIn("已回复", h.tool("agent_reply", request=self.run["id"], text="一切正常。"), "asked again: what it got")
        end_turn(h, self.run)
        self.assertEqual(len(h.sent()), self.before + 1, "once, and no fallback after it")

    def test_cut_after_the_hold_a_reworded_answer_goes_once(self):
        h = cut_reply(self, self.h, after_the_hold, self.run["id"], "一切正常。")
        h.tool("agent_reply", request=self.run["id"], text="一切正常，没有告警。")
        self.refused(h, "一切正常。")  # the first words after all: one reply
        self.assertEqual(len(h.sent()), self.before + 1)
        self.assertTrue(h.sent()[-1]["text"].startswith("一切正常，没有告警。"))

    def test_cut_after_the_hold_the_turn_end_still_answers(self):
        h = cut_reply(self, self.h, after_the_hold, self.run["id"], "一切正常。")
        end_turn(h, self.run)
        self.assertEqual(len(h.sent()), self.before + 1, "the turn's last words went as its answer")
        self.assertTrue(h.sent()[-1]["text"].startswith("一切正常，没有告警。"))
        self.refused(h, "一切正常。")
        self.assertEqual(len(h.sent()), self.before + 1)

    def test_cut_after_the_send_keeps_the_one_reply_taken(self):
        h = cut_reply(self, self.h, after_the_send, self.run["id"], "一切正常。")
        self.assertEqual(len(h.sent()), self.before + 1, "it went out before the stop")
        self.refused(h, "一切正常。", "一切正常，没有告警。")  # the same words and reworded ones
        end_turn(h, self.run)
        self.assertEqual(len(h.sent()), self.before + 1, "never a second answer, nor a fallback")
        self.assertEqual(self.held(h), (0, 1, [], {}), "it may have gone: counted as the one reply")

    def test_cut_before_the_bookkeeping_records_the_reply(self):
        h = cut_reply(self, self.h, before_the_bookkeeping, self.run["id"], "一切正常。")
        self.assertEqual(len(h.sent()), self.before + 1)
        mid = h.sent()[-1]["id"]
        self.assertIn(mid, h.tool("agent_reply", request=self.run["id"], text="一切正常。"), "asked again: what it got")
        self.refused(h, "一切正常，没有告警。")
        end_turn(h, self.run)
        self.assertEqual(len(h.sent()), self.before + 1)
        self.assertEqual(self.held(h), (0, 1, [mid], {}), "it went: recorded as if it had come back")

    def test_a_reply_cut_short_in_this_process_gives_its_place_back(self):
        h = self.h
        with patch.object(h.app.agent, "_marked", side_effect=RuntimeError("a bug before the send")):
            with self.assertRaises(HubSideError):
                h.tool("agent_reply", request=self.run["id"], text="一切正常。")
        h.tool("agent_reply", request=self.run["id"], text="一切正常，没有告警。")
        self.assertEqual(len(h.sent()), self.before + 1)
        self.assertEqual(self.held(h)[0], 0, "nothing in the journal: surely not sent")

    def test_a_reply_that_went_and_then_failed_its_bookkeeping_keeps_the_one_reply(self):
        # the journal wrote it done, then the store failed (in this process): it went, so it is the one reply; given
        # back as "not sent" instead, a reworded answer would go out a second time
        h = self.h
        finish, failed = h.app.store.send_finish, []

        def send_finish(key, state, result, now=None):
            finish(key, state, result, now)
            if state == "done" and not failed:
                failed.append(key)
                raise RuntimeError("written, then the store failed")

        h.app.store.send_finish = send_finish
        with self.assertRaises(HubSideError):
            h.tool("agent_reply", request=self.run["id"], text="一切正常。")
        self.refused(h, "一切正常，没有告警。")
        self.assertEqual(len(h.sent()), self.before + 1)
        self.assertEqual(self.held(h), (0, 1, [h.sent()[-1]["id"]], {}))

    def test_a_failed_first_write_of_the_hold_gives_it_back(self):
        # the hold's first write failed after it was committed: the reply never went and is no answer
        h = self.h
        put, failed = h.app.store.run_put, []

        def run_put(run, now=None):
            ok = put(run, now)
            if run.get("reply_holds") and not failed:
                failed.append(1)
                raise sqlite3.OperationalError("disk I/O error")
            return ok

        h.app.store.run_put = run_put
        with self.assertRaises(HubSideError):
            h.tool("agent_reply", request=self.run["id"], text="一切正常。")
        h.tool("agent_reply", request=self.run["id"], text="一切正常，没有告警。")
        self.assertEqual(len(h.sent()), self.before + 1)
        self.assertEqual(self.held(h)[0], 0)

    def test_cut_after_the_fallback_was_claimed_it_is_only_given_back(self):
        # nothing is ever sent at start for what a stop cut off: the claim is dropped as a refused send leaves it, and
        # a reply still goes, once
        h, run = self.h, self.run

        def act():
            h.http.add(run["session_id"], "assistant", "text", "一切正常，没有告警。")
            h.http.end_turn(run["session_id"])

        h = restart_on(self, h, cut(self, h, after_the_claim("fallback"), act))
        ended(h, run)
        self.assertEqual(len(h.sent()), self.before, "nothing sent at start")
        self.assertEqual(h.app.store.run_get(run["id"])["fallback"], "failed")
        h.tool("agent_reply", request=run["id"], text="一切正常。")
        self.assertEqual(len(h.sent()), self.before + 1, "a reply still goes, once")

    def test_cut_after_the_timeout_notice_was_claimed_it_is_only_given_back(self):
        h, rid = self.h, self.run["id"]
        post_once = h.app.agent._post_once

        def arm(h, stop):
            def post(run, key, *a, **kw):
                if key == "agent:%s:timeout" % rid:
                    stop()
                return post_once(run, key, *a, **kw)

            h.app.agent._post_once = post

        def act():
            try:
                h.app.agent._timeout(rid)
            except Cut:
                pass

        h = restart_on(self, h, cut(self, h, arm, act))
        ended(h, self.run)
        self.assertEqual(len(h.sent()), self.before, "no notice at start")
        h.tool("agent_reply", request=rid, text="终于好了")
        self.assertEqual(len(h.sent()), self.before + 1, "a late reply goes, once")

    def test_a_turn_that_ends_while_the_reply_holds_its_place_is_only_given_back(self):
        # the turn ended while the reply held its place (so its end posted nothing), then the reply was cut off before
        # it went: the place is given back, nothing is posted for the end, a reply still goes
        h, run = self.h, self.run
        arm = ended_while_held(run["session_id"], run["id"], "一切正常，没有告警。", lambda h, stop: stop())
        h = restart_on(self, h, cut(self, h, arm, reply(self, h, run["id"], "一切正常。")))
        ended(h, run)
        self.assertEqual(len(h.sent()), self.before, "nothing sent at start")
        self.assertEqual(h.app.store.run_get(run["id"])["reply_inflight"], 0)
        h.tool("agent_reply", request=run["id"], text="一切正常。")
        self.assertEqual(len(h.sent()), self.before + 1, "a reply still goes, once")

    def test_a_turn_that_ends_while_a_refused_reply_holds_its_place_posts_nothing_later(self):
        # the same in this process: the reply held its place while the turn ended, then was refused for sure
        def refuse(h, stop):
            h.world.send_fail = "rejected"

        h, run = self.h, self.run
        ended_while_held(run["session_id"], run["id"], "一切正常，没有告警。", refuse)(h, None)
        with self.assertRaises(HubSideError):
            h.tool("agent_reply", request=run["id"], text="一切正常。")
        ended(h, run)
        self.assertEqual(len(h.sent()), self.before, "nothing posted for the end later")
        h.tool("agent_reply", request=run["id"], text="一切正常。")
        self.assertEqual(len(h.sent()), self.before + 1, "a reply still goes, once")

    def test_a_stop_after_a_restart_meets_nothing_on_its_way(self):
        # (fa137a2 decided such an end again after the restart, and a /stop while it read the model after claiming the
        # fallback did not keep the fallback from going.) Now nothing is on its way: after a /stop, nothing at all
        h = wechat(self, agent_reply_header="> 🤖 AI 回复 · {model}")
        run = running(h, ask(h, "/agent 状态"))
        before = len(h.sent())
        arm = ended_while_held(run["session_id"], run["id"], "一切正常，没有告警。", lambda h, stop: stop())
        snapshot = cut(self, h, arm, reply(self, h, run["id"], "一切正常。"))
        model_of, killed, stopped = AgentRunner._model_of, h.app, []

        def stop_now(runner):
            wait_until(lambda: h.world.listener is not None, what="the live link")
            stopped.append(h.world.push(TEAM, "me", "/stop", parent_id=run["request_id"]))
            wait_until(lambda: runner.store.run_get(run["id"])["state"] == "stopped", what="the /stop")

        def stop_meanwhile(runner, r, *a, **kw):
            if runner.app is not killed and r and r.get("id") == run["id"] and r.get("fallback") == "claimed" \
                    and not stopped:
                stop_now(runner)
            return model_of(runner, r, *a, **kw)

        with patch.object(AgentRunner, "_model_of", stop_meanwhile):
            h = restart_on(self, h, snapshot)
            if not stopped:
                stop_now(h.app.agent)
            ended(h, run)
        self.assertEqual([s for s in h.sent()[before:] if s["text"].startswith("一切正常，没有告警。")], [])
        self.assertEqual(h.app.store.run_get(run["id"])["state"], "stopped")

    def test_a_claimed_fallback_cut_off_again_at_its_next_start_posts_nothing(self):
        # claimed and cut off; the next start, 9 minutes later, is cut off again right after anything it claims; the
        # one after it, 18 minutes after the end, posts nothing either
        h, run = self.h, self.run

        def act():
            h.http.add(run["session_id"], "assistant", "text", "一切正常，没有告警。")
            h.http.end_turn(run["session_id"])

        first = cut(self, h, after_the_claim("fallback"), act)
        aged(first, run["id"], 540)
        taken, real_put = [], Store.run_put

        def put(store, r, now=None):
            ok = real_put(store, r, now)
            if r.get("id") == run["id"] and r.get("fallback") == "claimed" and not taken:
                taken.append(_snapshot(h, self))
                raise Cut()
            return ok

        with patch.object(Store, "run_put", put):
            h2 = restart_on(self, h, first)
            wait_until(lambda: taken or h2.app.store.run_get(run["id"]).get("fallback") == "failed",
                       what="the claim settled, or claimed again")
        if taken:
            _killed(h2)
        second = taken[0] if taken else _snapshot(h2, self)
        aged(second, run["id"], 540)
        h3 = restart_on(self, h2, second)
        ended(h3, run)
        self.assertEqual(len(h3.sent()), self.before, "nothing posted")

    def test_a_claimed_fallback_that_ended_in_the_future_posts_nothing(self):
        # the request ended while the clock was a day fast, then the clock was set back: its end reads as in the
        # future. Nothing is posted for its claim at start, however its end reads; a reply still goes
        h, run = self.h, self.run

        def act():
            h.http.add(run["session_id"], "assistant", "text", "一切正常，没有告警。")
            h.http.end_turn(run["session_id"])

        snapshot = cut(self, h, after_the_claim("fallback"), act)
        ended_ahead(snapshot, run["id"], DAY)
        h = restart_on(self, h, snapshot)
        ended(h, run)
        self.assertEqual(len(h.sent()), self.before, "nothing sent at start")
        h.tool("agent_reply", request=run["id"], text="一切正常。")
        self.assertEqual(len(h.sent()), self.before + 1, "a reply still goes, once")

    def test_a_claimed_fallback_a_version_before_left_posts_nothing(self):
        # a claim a version before this one left (none of this version's fields), cut off just now, an hour ago and two
        # days ago: nothing is posted for any of them at start, and a reply still goes
        for age in (0.0, 3600.0, 2 * DAY):
            with self.subTest(age=age):
                h = wechat(self)
                run = running(h, ask(h, "/agent 状态"))
                before = len(h.sent())

                def act():
                    h.http.add(run["session_id"], "assistant", "text", "一切正常，没有告警。")
                    h.http.end_turn(run["session_id"])

                snapshot = cut(self, h, after_the_claim("fallback"), act)
                as_a_version_before(snapshot, run["id"], age)
                h = restart_on(self, h, snapshot)
                ended(h, run)
                self.assertEqual(len(h.sent()), before, "nothing sent at start")
                h.tool("agent_reply", request=run["id"], text="一切正常。")
                self.assertEqual(len(h.sent()), before + 1, "a reply still goes, once")

    def test_a_journal_pruned_with_the_clock_ahead_still_keeps_the_one_reply(self):
        # it went (journal done, run not told); the next start had the clock 31 days ahead (its prune took the entry),
        # the one after it the right time again
        snapshot = cut(self, self.h, before_the_bookkeeping, reply(self, self.h, self.run["id"], "一切正常。"))
        real = Store.sends_prune

        def ahead(store, before, *a, **kw):
            return real(store, before + 31 * DAY, *a, **kw)

        with patch.object(Store, "sends_prune", ahead):
            h = restart_on(self, self.h, snapshot)
        h = h.restart(platform=h.platform)
        h.wait_ok()
        self.answered_once(h, "一切正常。")
        self.refused(h, "一切正常，没有告警。")
        self.assertEqual(len(h.sent()), self.before + 1, "the reply that went is never sent again")

    def test_a_fallback_that_went_and_a_pruned_journal_keep_the_one_reply(self):
        # the fallback went (its journal done, the run still "claimed"); the next start had the clock 31 days ahead
        h, run = self.h, self.run

        def act():
            h.http.add(run["session_id"], "assistant", "text", "一切正常，没有告警。")
            h.http.end_turn(run["session_id"])

        snapshot = cut(self, h, after_its_send("fallback"), act)
        with clock_ahead():
            h = restart_on(self, h, snapshot)
        h = h.restart(platform=h.platform)
        h.wait_ok()
        self.answered_once(h, "一切正常。")
        self.assertEqual(len(h.sent()), self.before + 1, "the fallback, and nothing after it")

    def test_a_timeout_notice_that_went_and_a_pruned_journal_keep_the_one_reply(self):
        h, rid = self.h, self.run["id"]

        def act():
            try:
                h.app.agent._timeout(rid)
            except Cut:
                pass

        snapshot = cut(self, h, after_its_send("timeout"), act)
        with clock_ahead():
            h = restart_on(self, h, snapshot)
        h = h.restart(platform=h.platform)
        h.wait_ok()
        self.answered_once(h, "终于好了")
        self.assertEqual(len(h.sent()), self.before + 1, "the notice, and nothing after it")

    def test_data_not_as_written_holds_the_start_and_tells_once_until_it_is_mended(self):
        # two runs whose data no version of this program writes (a held place whose key is a list; a document's count
        # too big for an integer) and a plain one held when the extension stopped. The start stays held: no live link,
        # nothing sent, the user told once. Mended (one row fixed, the other deleted), the same start goes on by
        # itself and settles the plain one
        h, rid = self.h, self.run["id"]
        with h.app.agent._lock(rid):
            cur = h.app.store.run_get(rid)
            cur["reply_inflight"], cur["reply_holds"] = 1, {"cut": "agent:%s:%s" % (rid, "0" * 32)}
            h.app.store.run_put(cur)
        before = len(h.sent())
        h.close()
        wait_until(lambda: h.world.listener is None, what="the stopped run's live link gone")
        path = os.path.join(h.data_dir, "openmate.db")
        odd_key, odd_count = "omr_" + "5" * 20, "omr_" + "6" * 20
        db = sqlite3.connect(path, timeout=5)
        with db:
            for run_id, data in ((odd_key, '{"reply_inflight": 1, "reply_holds": {"cut": ["bad"]}, "replies": 0}'),
                                 (odd_count, '{"kind": "doc", "reply_inflight": 1e999, "replies": 0}')):
                db.execute("INSERT INTO runs (id, chat_id, request_id, thread_key, state, created, updated, data) "
                           "VALUES (?, ?, ?, ?, 'done', ?, ?, ?)", (run_id, TEAM, run_id, run_id, time.time(),
                                                                  time.time(), data))
        db.close()
        h = h.restart(platform=h.platform, timing=fast(cut_off_alert_after=0.3), scopes=h.scopes + ["notify"],
                      initialize=False)
        with patch("harness.wait_until", lambda *a, **kw: None):
            h.initialize()  # (not waiting for the start: it is held)
        notes = lambda: h.http.posts("/api/v1/notify")  # noqa: E731
        wait_until(lambda: notes(), what="the user told")
        time.sleep(0.6)  # (a few more tries meanwhile: still held, told no more)
        self.assertFalse(h.app.ready.is_set(), "the start is held")
        self.assertIsNone(h.world.listener, "no live link")
        self.assertEqual(len(h.sent()), before, "nothing sent")
        self.assertEqual(len(notes()), 1, "told once")
        self.assertIn("还没启动完", notes()[0]["body"]["title"])
        db = sqlite3.connect(path, timeout=5)
        with db:  # mended: one fixed, the other deleted
            db.execute("UPDATE runs SET data = ? WHERE id = ?", ('{"reply_inflight": 0, "replies": 0}', odd_key))
            db.execute("DELETE FROM runs WHERE id = ?", (odd_count,))
        db.close()
        wait_until(h.app.ready.is_set, timeout=15, what="the same start going on")
        h.wait_ok()
        self.assertEqual(h.app.store.run_get(rid)["reply_inflight"], 0, "the plain one settled")
        self.assertEqual((len(notes()), len(h.sent())), (1, before), "(told, sent)")
        h.tool("agent_reply", request=rid, text="一切正常。")
        self.assertEqual(len(h.sent()), before + 1, "its reply now goes, once")

    def test_one_run_failing_to_settle_leaves_the_others_settled_and_is_tried_again(self):
        h = self.h
        second = running(h, ask(h, "/agent 状态二"))
        before = len(h.sent())
        keys = {}
        for r in (self.run, second):
            keys[r["id"]] = "agent:%s:%s" % (r["id"], "0" * 32)
            with h.app.agent._lock(r["id"]):  # a place held when the extension stopped, nothing sent under it
                cur = h.app.store.run_get(r["id"])
                cur["reply_inflight"], cur["reply_holds"] = 1, {"cut": keys[r["id"]]}
                h.app.store.run_put(cur)
        failed = []
        with failing_once(keys[self.run["id"]], failed):
            h = h.restart(platform=h.platform)
            h.wait_ok()
        self.assertEqual(failed, [keys[self.run["id"]]], "its settling failed once at start")
        wait_until(lambda: all(h.app.store.run_get(r["id"])["reply_inflight"] == 0 for r in (self.run, second)),
                   what="both settled")
        for r in (self.run, second):
            h.tool("agent_reply", request=r["id"], text="一切正常。")
        self.assertEqual(len(h.sent()), before + 2, "each answers once")


class FeishuCutOffReplyTest(unittest.TestCase):
    """Feishu takes more than one reply for a chat's request, but the turn's end posts its last words when nothing
    answered: a reply that may have gone must count, one surely not sent must not, and the same words never go both as
    the fallback and through the tool."""

    def test_cut_after_the_send_posts_no_fallback(self):
        h = agent(self)
        run = running(h, ask(h, "/agent 状态"))
        h = cut_reply(self, h, after_the_send, run["id"], "一切正常。")
        self.assertEqual(len(replies(h)), 1, "it went out before the stop")
        with self.assertRaises(HubSideError) as e:
            h.tool("agent_reply", request=run["id"], text="一切正常。")  # the same words: never sent again
        self.assertIn("不确定", e.exception.message)
        end_turn(h, run, "一切正常。最后的总结。")
        self.assertEqual(len(replies(h)), 1, "the turn's last words are no second answer")
        cur = h.app.store.run_get(run["id"])
        self.assertEqual((cur["reply_inflight"], cur["replies"]), (0, 2))

    def test_cut_after_the_hold_the_turn_end_still_answers(self):
        h = agent(self)
        run = running(h, ask(h, "/agent 状态"))
        h = cut_reply(self, h, after_the_hold, run["id"], "一切正常。")
        self.assertEqual(replies(h), [])
        end_turn(h, run, "一切正常。最后的总结。")
        self.assertEqual([s["text"].split("\n\n")[0] for s in replies(h)], ["一切正常。最后的总结。"])

    def test_the_fallback_that_went_is_not_sent_again_by_the_same_words(self):
        h = agent(self)
        run = running(h, ask(h, "/agent 状态"))
        h = cut_reply(self, h, after_the_hold, run["id"], "一切正常。")
        end_turn(h, run, "一切正常。")  # its last words are the words the cut-off reply had
        self.assertEqual(len(replies(h)), 1)
        self.assertIn("已回复", h.tool("agent_reply", request=run["id"], text="一切正常。"))
        self.assertEqual(len(replies(h)), 1, "the same words went as the fallback: never a second time")
        h.tool("agent_reply", request=run["id"], text="补充：日志也查过了。")
        self.assertEqual(len(replies(h)), 2, "other words still go: Feishu answers more than once")

    def test_a_fallback_that_may_have_gone_is_not_sent_again_by_the_same_words(self):
        h = agent(self)
        run = running(h, ask(h, "/agent 状态"))
        h = cut_reply(self, h, after_the_hold, run["id"], "一切正常。")
        h.world.send_fail = "uncertain"  # the fallback: no answer came back
        end_turn(h, run, "一切正常。")
        n = len(h.sent())
        with self.assertRaises(HubSideError):
            h.tool("agent_reply", request=run["id"], text="一切正常。")
        self.assertEqual(len(h.sent()), n, "it may have gone as the fallback: not sent again")

    def test_a_fallback_on_its_way_is_not_sent_again_by_the_same_words(self):
        h = agent(self)
        run = running(h, ask(h, "/agent 状态"))
        real, entered, gate = h.app.backend.send, threading.Event(), threading.Event()

        def send(chat, text, *a, **kw):
            if text.startswith("一切正常。") and not entered.is_set():  # the fallback: held on its way
                entered.set()
                gate.wait(5)
            return real(chat, text, *a, **kw)

        h.app.backend.send = send
        h.http.add(run["session_id"], "assistant", "text", "一切正常。")
        h.http.end_turn(run["session_id"])
        wait_until(entered.is_set, what="the fallback on its way")
        try:
            with self.assertRaises(HubSideError):
                h.tool("agent_reply", request=run["id"], text="一切正常。")
        finally:
            gate.set()
        fallback_sent(h, run)
        self.assertEqual(len(replies(h)), 1)


    def test_a_place_left_held_and_the_same_words_again_each_keep_their_own_place(self):
        # a reply's place is left held in this process (its settling failed: the store was busy); the same words again
        # are refused for sure. Each hold is its own (a token of its own, not the key, which both share): the next
        # start still finds the first, gives it back, and the turn's end answers
        h = agent(self)
        run = running(h, ask(h, "/agent 状态"))
        with patch.object(h.app.agent, "_marked", side_effect=RuntimeError("a bug before the send")), \
                patch("openmate_core.agent.count_held", side_effect=sqlite3.OperationalError("database is locked")):
            with self.assertRaises(HubSideError):
                h.tool("agent_reply", request=run["id"], text="一切正常。")
        self.assertEqual(h.app.store.run_get(run["id"])["reply_inflight"], 1, "left held")
        h.world.send_fail = "rejected"
        with self.assertRaises(HubSideError):
            h.tool("agent_reply", request=run["id"], text="一切正常。")
        h = h.restart(platform=h.platform)
        h.wait_ok()
        end_turn(h, run, "一切正常。最后的总结。")
        self.assertEqual([s["text"].split("\n\n")[0] for s in replies(h)], ["一切正常。最后的总结。"])

    def test_the_same_words_with_a_mark_of_a_model_read_later_go_once(self):
        # the words end with a mark of the model, which is known only once the fallback has read it: the same words
        # asked again are the fallback's all the same
        h = Harness(self, config={"agent": True, "agent_reply_header": "—— {model}（{effort}）", "agent_mark_effort": True})
        h.sign_in()
        wait_until(lambda: h.app._catchup_done.is_set(), what="catch-up")
        run = running(h, ask(h, "/agent 写个周报"))
        words = "周报写好了\n\n—— Opus 5.5（xhigh）"
        h = cut_reply(self, h, after_the_hold, run["id"], words)
        self.assertFalse(h.app.store.run_get(run["id"]).get("model"), "the model not read yet")
        answers = lambda: [s for s in h.sent() if s["text"].startswith("周报写好了")]  # noqa: E731
        end_turn(h, run, words)
        self.assertEqual(len(answers()), 1)
        self.assertIn("已回复", h.tool("agent_reply", request=run["id"], text=words))
        self.assertEqual(len(answers()), 1, "the same words: never a second time")

    def test_the_named_requests_fallback_is_not_sent_again_to_a_follow_up(self):
        # the first request's turn ended with its last words as its answer; a follow-up waits for the task's result.
        # The same words naming the first request are its answer asked again, never one to the follow-up
        h, first, run1, sid = dispatched(self)
        forwarded(self, h, first, sid)  # B: waits for the task's result
        _, c = went_to_the_assistant(self, h, first, sid, "/agent 问助手：现在整体进度怎么样")
        h.app.platform.agent_task_wait = False  # C's turn's end posts its last words as its answer
        h.http.add(sid, "assistant", "text", "整体进度过半")
        h.http.end_turn(sid)
        fallback_sent(h, c)
        said = lambda: [s for s in h.sent() if s["text"].startswith("整体进度过半")]  # noqa: E731
        self.assertEqual(len(said()), 1, "C's answer")
        self.assertIn("已回复", h.tool("agent_reply", request=c["id"], text="整体进度过半"))
        self.assertEqual(len(said()), 1, "the same words naming C: C's answer again, never one to B")

    def test_a_stop_quoting_the_reply_finds_its_request_after_a_failed_first_settling(self):
        # as below, with the first settling of the request failing once at start: the live link starts only after
        # it is settled
        dm = "chat_example_dm_a"
        h = agent(self)
        run = running(h, ask(h, "/agent 状态", chat=dm))
        key = "agent:%s:%s" % (run["id"], hashlib.sha256("一切正常。".encode("utf-8")).hexdigest()[:32])
        snapshot = cut(self, h, before_the_bookkeeping, reply(self, h, run["id"], "一切正常。"))
        mid = h.sent()[-1]["id"]
        real_start = AgentRunner.start

        def start(runner):
            wait_until(lambda: h.world.listener is not None, what="the live link")
            m = h.world.push(dm, "me", "/stop", parent_id=mid)
            wait_until(lambda: runner.store.seen_has("stop:%s:%s" % (dm, m.id)), what="the /stop taken")
            wait_until(lambda: not any(t.name == "openmate-agent-stop" for t in threading.enumerate()),
                       what="the /stop handled")
            real_start(runner)

        failed = []
        with failing_once(key, failed), patch.object(AgentRunner, "start", start):
            h = restart_on(self, h, snapshot)
        self.assertEqual(failed, [key], "its first settling failed")
        wait_until(lambda: h.app.store.run_get(run["id"])["state"] == "stopped", what="its request stopped")

    def test_a_request_handed_to_a_newer_one_is_never_answered_again_at_start(self):
        # A's turn goes on as B's (B asked in the same conversation): A is done and never posts its own end. A reply
        # naming A held its place and was cut off before it went: settling it gives the place back, nothing more
        h = agent(self)
        first = ask(h, "/agent 帮我把发版说明整理一下")
        a = running(h, first)
        sid = a["session_id"]
        h.http.add(sid, "assistant", "text", "先看一下现有的说明")
        wait_until(lambda: (h.app.store.run_get(a["id"]).get("last_text") or {}).get("text"), what="A's words")
        _, b = went_to_the_assistant(self, h, first, sid, "/agent 问助手 顺便看看进度")
        self.assertEqual(h.app.store.run_get(a["id"]).get("superseded_by"), b["id"])
        n = len(h.sent())
        h = cut_reply(self, h, after_the_hold, a["id"], "说明已经整理好了")
        time.sleep(0.5)  # (an answer of A's own would be on its way by now)
        self.assertEqual(len(h.sent()), n, "nothing of A's posted at start")
        self.assertEqual(h.app.store.run_get(a["id"])["reply_inflight"], 0)

    def test_the_fallbacks_words_asked_again_with_their_picture_send_the_picture(self):
        # a reply with a picture held its place and was cut off; its words went as the turn's fallback. Asked again
        # with its picture: the words are that answer, the picture still goes, once
        h = agent(self)
        h.world.images_ok = True
        where = os.path.realpath(tempfile.mkdtemp(prefix="openmate-image-test-"))
        self.addCleanup(shutil.rmtree, where, True)
        path = os.path.join(where, "flow.png")
        with open(path, "wb") as f:
            f.write(b"\x89PNG\r\n\x1a\n" + b"\x00" * 64)
        run = running(h, ask(h, "/agent 画个流程"))
        h = cut_reply(self, h, after_the_hold, run["id"], "流程见图", image=path)
        h.world.images_ok = True
        end_turn(h, run, "流程见图")
        self.assertEqual((len(replies(h)), len(h.world.images)), (1, 0))
        out = h.tool("agent_reply", request=run["id"], text="流程见图", image=path)
        self.assertEqual((len(replies(h)), len(h.world.images)), (1, 1), "(answers, pictures)")
        self.assertIn("已回复", out)
        self.assertIn("图片也发出了", out)
        h.tool("agent_reply", request=run["id"], text="流程见图", image=path)
        self.assertEqual((len(replies(h)), len(h.world.images)), (1, 1), "asked again: neither goes twice")

    def test_a_cut_off_answer_asked_again_goes_once_and_its_end_posts_nothing_more(self):
        # C's turn ended while C's reply held its place (a follow-up B waits for the task's result) and the reply was cut
        # off before it went. After the restart the same words, asked again naming C, go once; C's end posts nothing
        # (fa137a2 decided it again and posted the same words as C's fallback after the retry went to B)
        h, first, run1, sid = dispatched(self)
        forwarded(self, h, first, sid)
        _, c = went_to_the_assistant(self, h, first, sid, "/agent 问助手：现在整体进度怎么样")
        h.app.platform.agent_task_wait = False
        words = "整体进度过半"
        arm = ended_while_held(sid, c["id"], words, lambda h, stop: stop())
        snapshot = cut(self, h, arm, reply(self, h, c["id"], words))
        card_waits, killed, box, asked = AgentRunner._card_waits, h.app, {}, []

        def ask_again(target):
            asked.append(1)
            try:
                target.tool("agent_reply", request=c["id"], text=words)
            except HubSideError:
                pass

        def ask_meanwhile(runner, r, *a, **kw):
            if runner.app is not killed and r["id"] == c["id"] and not asked:
                wait_until(lambda: "h" in box, what="the next run")
                ask_again(box["h"])
            return card_waits(runner, r, *a, **kw)

        with patch.object(AgentRunner, "_card_waits", ask_meanwhile):
            h = box["h"] = restart_on(self, h, snapshot)
            if not asked:
                ask_again(h)
            ended(h, c)
        self.assertEqual(len([s for s in h.sent() if s["text"].startswith(words)]), 1, "the words went once")

    def test_a_stop_quoting_the_reply_finds_its_request_however_often_settling_fails_first(self):
        # its settling fails five times in a row at start, then the store is fine again at once: the live link starts
        # only once it is settled, so a /stop quoting the reply still finds its request
        dm = "chat_example_dm_a"
        h = agent(self)
        run = running(h, ask(h, "/agent 状态", chat=dm))
        key = "agent:%s:%s" % (run["id"], hashlib.sha256("一切正常。".encode("utf-8")).hexdigest()[:32])
        snapshot = cut(self, h, before_the_bookkeeping, reply(self, h, run["id"], "一切正常。"))
        mid = h.sent()[-1]["id"]
        real_start = AgentRunner.start

        def start(runner):
            wait_until(lambda: h.world.listener is not None, what="the live link")
            m = h.world.push(dm, "me", "/stop", parent_id=mid)
            wait_until(lambda: runner.store.seen_has("stop:%s:%s" % (dm, m.id)), what="the /stop taken")
            wait_until(lambda: not any(t.name == "openmate-agent-stop" for t in threading.enumerate()),
                       what="the /stop handled")
            real_start(runner)

        failed = []
        with failing_once(key, failed, times=5), patch.object(AgentRunner, "start", start):
            h = restart_on(self, h, snapshot)
        self.assertEqual(len(failed), 5)
        wait_until(lambda: h.app.store.run_get(run["id"])["state"] == "stopped", what="its request stopped")

    def test_a_start_held_by_what_cannot_be_settled_is_told_once(self):
        h = agent(self)
        run = running(h, ask(h, "/agent 状态"))
        key = "agent:%s:%s" % (run["id"], hashlib.sha256("一切正常。".encode("utf-8")).hexdigest()[:32])
        snapshot = cut(self, h, before_the_bookkeeping, reply(self, h, run["id"], "一切正常。"))
        h.close()
        wait_until(lambda: h.world.listener is None, what="the stopped run's live link gone")
        for ext in ("", "-wal", "-shm"):
            try:
                os.remove(os.path.join(h.data_dir, "openmate.db" + ext))
            except FileNotFoundError:
                pass
        shutil.copyfile(snapshot, os.path.join(h.data_dir, "openmate.db"))
        failed = []
        with failing_once(key, failed, times=5):
            h = h.restart(platform=h.platform, timing=fast(cut_off_alert_after=0.3), scopes=h.scopes + ["notify"])
            h.wait_ok()
        notes = h.http.posts("/api/v1/notify")
        self.assertEqual(len(notes), 1, "told once")
        self.assertIn("还没启动完", notes[0]["body"]["title"])
        self.assertEqual(h.app.store.run_get(run["id"])["reply_inflight"], 0, "settled, then started")

    def test_the_fallbacks_words_with_its_mark_and_the_picture_send_the_picture_once(self):
        # the same picture asked again with the fallback's words as it rendered them (its mark written back in): the
        # same answer, so the same picture, never a second one
        h = agent(self)
        h.world.images_ok = True
        where = os.path.realpath(tempfile.mkdtemp(prefix="openmate-image-test-"))
        self.addCleanup(shutil.rmtree, where, True)
        path = os.path.join(where, "flow.png")
        with open(path, "wb") as f:
            f.write(b"\x89PNG\r\n\x1a\n" + b"\x00" * 64)
        run = running(h, ask(h, "/agent 画个流程"))
        h = cut_reply(self, h, after_the_hold, run["id"], "流程见图", image=path)
        h.world.images_ok = True
        end_turn(h, run, "流程见图")
        for words in ("流程见图", "流程见图", "流程见图\n\n" + SUFFIX):
            self.assertIn("已回复", h.tool("agent_reply", request=run["id"], text=words, image=path))
        self.assertEqual((len(replies(h)), len(h.world.images)), (1, 1), "(answers, pictures)")

    def test_a_follow_ups_answer_asked_again_is_never_recorded_for_another_request(self):
        # B: a follow-up handed to the task's Agent; C: a request asked after it, already answered and ended. The
        # task's result names C and goes under B (its message M). Asked again (here with a stop after its place would
        # be held), it is the same reply: M stays B's, and a /stop quoting M finds B
        h, first, run1, sid = dispatched(self)
        msg, b = forwarded(self, h, first, sid)
        _, c = went_to_the_assistant(self, h, first, sid, "/agent 问助手：现在整体进度怎么样")
        h.tool("agent_reply", request=c["id"], text="整体进度过半")
        h.http.end_turn(sid)
        wait_until(lambda: h.app.store.run_get(c["id"])["state"] == "done", what="C's turn's end")
        h.tool("agent_reply", request=c["id"], text="README 也改好了")
        m = h.sent()[-1]
        self.assertEqual(m["reply_to"], msg.id)
        n = len(h.sent())
        h = cut_reply(self, h, after_the_hold, c["id"], "README 也改好了", must_stop=False)
        self.assertEqual(len(h.sent()), n, "asked again: never sent again")
        self.assertNotIn(m["id"], h.app.store.run_get(c["id"]).get("reply_ids") or [])
        self.assertEqual((h.app.store.run_get(b["id"]).get("reply_ids") or []).count(m["id"]), 1)
        self.assertEqual(h.app.agent._quoted_run(m["chat"], m["id"], first.id)["id"], b["id"], "a /stop quoting M")

    def test_a_stop_quoting_the_reply_while_the_extension_starts_finds_its_request(self):
        # a private chat's reply went (journal done, run not told); while the next start had its live link up and its
        # runner not yet started, a /stop quoting that reply came
        dm = "chat_example_dm_a"
        h = agent(self)
        run = running(h, ask(h, "/agent 状态", chat=dm))
        snapshot = cut(self, h, before_the_bookkeeping, reply(self, h, run["id"], "一切正常。"))
        mid = h.sent()[-1]["id"]
        real_start = AgentRunner.start

        def start(runner):
            wait_until(lambda: h.world.listener is not None, what="the live link")
            m = h.world.push(dm, "me", "/stop", parent_id=mid)
            wait_until(lambda: runner.store.seen_has("stop:%s:%s" % (dm, m.id)), what="the /stop taken")
            wait_until(lambda: not any(t.name == "openmate-agent-stop" for t in threading.enumerate()),
                       what="the /stop handled")
            real_start(runner)

        with patch.object(AgentRunner, "start", start):
            h = restart_on(self, h, snapshot)
        wait_until(lambda: h.app.store.run_get(run["id"])["state"] == "stopped", what="its request stopped")


class DocCutOffReplyTest(unittest.TestCase):
    """A document's comment is answered once whatever its words (one journal key per task)."""

    def test_cut_after_the_hold_a_reworded_comment_goes_once(self):
        h = doc_make(self)
        mention(h)
        run = doc_run(h)
        h = cut_reply(self, h, after_the_hold, run["id"], "第一次")
        self.assertEqual(h.world.doc_replies, [])
        h.tool("agent_reply", request=run["id"], text="换个说法回一次")
        self.assertIn("已回复", h.tool("agent_reply", request=run["id"], text="第一次"), "the one comment's answer")
        self.assertEqual([r[2].split("\n\n")[0] for r in h.world.doc_replies], ["换个说法回一次"])

    def test_cut_after_the_send_is_never_sent_again(self):
        h = doc_make(self)
        mention(h)
        run = doc_run(h)
        h = cut_reply(self, h, after_the_send, run["id"], "第一次")
        self.assertEqual(len(h.world.doc_replies), 1)
        for again in ("第一次", "换个说法回一次"):
            with self.assertRaises(HubSideError):
                h.tool("agent_reply", request=run["id"], text=again)
        self.assertEqual(len(h.world.doc_replies), 1)
        cur = h.app.store.run_get(run["id"])
        self.assertEqual((cur["reply_inflight"], cur["replies"]), (0, 1))

    def test_a_place_held_by_the_version_before_is_settled_by_the_tasks_one_key(self):
        # before reply_holds, a comment's place was a count alone; its key was the task's one all the same
        h = doc_make(self)
        mention(h)
        run = doc_run(h)
        with h.app.agent._lock(run["id"]):
            cur = h.app.store.run_get(run["id"])
            cur["reply_inflight"] = 1  # held, then the extension stopped before anything was sent
            h.app.store.run_put(cur)
        h = h.restart(platform=h.platform)
        h.wait_ok()
        h.tool("agent_reply", request=run["id"], text="换个说法回一次")
        self.assertEqual([r[2].split("\n\n")[0] for r in h.world.doc_replies], ["换个说法回一次"])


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
        st.run_put(dict(base, id=old, request_id="m2", state="done", created=now - 31 * DAY, reply_inflight=1,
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

    def test_the_journal_is_pruned_after_settling_and_keeps_what_is_still_held(self):
        # a run older than the journal's keep holds a place whose entry is just as old; its settling fails once at
        # start: the prune that follows leaves that entry (and takes an unheld one as old), the retry finds it done
        h = agent(self)
        st = h.app.store
        now, old = time.time(), time.time() - 31 * DAY
        rid = "omr_" + "3" * 20
        held, unheld = "agent:%s:%s" % (rid, "e" * 32), "agent:%s:%s" % ("omr_" + "4" * 20, "f" * 32)
        for key, ref in ((held, "om_old"), (unheld, "om_gone")):
            st.send_claim(key, "agent", now=old)
            st.send_finish(key, "done", {"text": "已回复", "message_ref": ref}, now=old)
        st.run_put({"id": rid, "chat_id": "chat_example_team", "request_id": "m3", "thread_key": "m3", "root_id": "",
                    "state": "done", "created": old, "replies": 0, "reply_ids": [], "fallback": "",
                    "reply_inflight": 1, "reply_holds": {"h5": held}, "awaiting": "open", "awaiting_since": now})
        failed = []
        with failing_once(held, failed):
            h = h.restart()
            h.wait_ok()
        self.assertEqual(failed, [held])
        self.assertIsNone(h.app.store.send_get(unheld), "the journal is pruned")
        wait_until(lambda: h.app.store.run_get(rid)["reply_inflight"] == 0, what="settled on a later try")
        cur = h.app.store.run_get(rid)
        self.assertEqual((cur["replies"], cur["reply_ids"]), (1, ["om_old"]), "its entry was kept for it")


if __name__ == "__main__":
    unittest.main()
