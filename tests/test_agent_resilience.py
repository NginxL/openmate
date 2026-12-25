"""What a bad moment must not cost a request: a stop or the user's own answer that comes while an answer is checked, a
read lost on the way, a slow conversation beside it, a restart in the middle of a send, a computer that slept."""

try:  # first: every temporary directory of this run in one, removed at its end
    import _runtmp  # noqa: F401
except ImportError:  # (started by its path from elsewhere: its directory is not on the path)
    pass
import threading
import time
import unittest
from types import SimpleNamespace
from unittest.mock import patch

import harness  # noqa: F401  (puts the core on the path)
from harness import fast, wait_until
from openmate_core import agent as agent_module
from openmate_core.backend import Message, SendRejected
from openmate_core.hub import HubError
from test_agent import agent, ask, replies, run_of, running
from test_agent_forward import dispatched, follow_up

TEAM = "chat_example_team"


def state(h, run):
    return h.app.store.run_get(run["id"])["state"]


def made_older(h, run, seconds):
    h.app.store._tx(lambda db: db.execute("UPDATE runs SET created = created - ? WHERE id = ?", (seconds, run["id"])))


class FinalSendTest(unittest.TestCase):
    def test_a_stop_while_the_answer_is_checked_keeps_it_in(self):
        h = agent(self)
        run = running(h, ask(h, "/agent 查一下"))
        runner = h.app.agent
        checked = runner._check_final_request

        def stopped_meanwhile(*a):
            checked(*a)
            with runner._lock(run["id"]):
                cur = h.app.store.run_get(run["id"])
                cur["state"] = "stopped"
                h.app.store.run_put(cur)

        with patch.object(runner, "_check_final_request", stopped_meanwhile):
            with self.assertRaises(Exception) as refused:
                h.tool("agent_reply", request=run["id"], text="算出来了")
        self.assertIn("停止", str(refused.exception))
        self.assertFalse([s for s in h.sent() if "算出来了" in s["text"]])

    def test_a_backend_that_takes_no_last_check_is_given_one(self):
        h = agent(self)
        with self.assertRaises(SendRejected):
            h.app.send_as_user(TEAM, "不该发出", source="tool", gate_checked=True, before_send=self.refuse)
        self.assertFalse([s for s in h.sent() if "不该发出" in s["text"]])

    @staticmethod
    def refuse():
        raise SendRejected("停了", status=409, code="REQUEST_STOPPED")

    def answer_after(self, h, failures, **reject):
        """The turn ends with its last words while the backend refuses that many sends first; the tries made."""
        run = running(h, ask(h, "/agent 查一下"))
        send, tries = h.app.backend.send, []

        def flaky(*a, **kw):
            tries.append(1)
            if len(tries) <= failures:
                raise SendRejected("外部服务暂时连不上", status=503, code="UPSTREAM_TIMEOUT", **reject)
            return send(*a, **kw)

        h.app.backend.send = flaky
        with patch.object(agent_module.AgentRunner, "_send_when_reachable", self.quick(agent_module.AgentRunner)):
            h.http.add(run["session_id"], "assistant", "text", "最后的答案")
            h.http.add(run["session_id"], "assistant", "turn_duration")
            wait_until(lambda: h.app.store.run_get(run["id"]).get("fallback") in ("sent", "failed"), what="the answer's end")
        return len(tries), [s for s in replies(h) if "最后的答案" in s["text"]]

    @staticmethod
    def quick(cls):
        original = cls._send_when_reachable

        def call(self, patience, *a, **kw):
            with patch.object(self._stop, "wait", lambda timeout=None: self._stop.is_set()):
                return original(self, patience, *a, **kw)
        return call

    def test_an_answer_the_network_kept_from_starting_goes_out_later(self):
        tries, went = self.answer_after(agent(self), 2, unsent=True)
        self.assertEqual((tries, len(went)), (3, 1))

    def test_an_answer_the_service_refused_is_not_tried_again(self):
        tries, went = self.answer_after(agent(self), 1)
        self.assertEqual((tries, went), (1, []))


class TurnTest(unittest.TestCase):
    def test_the_words_of_the_next_turn_are_not_this_requests_answer(self):
        h = agent(self)
        run = running(h, ask(h, "/agent 第一轮"))
        sid = run["session_id"]
        with h.http.lock:  # all of it read at once, as after a sleep
            h.http.add(sid, "assistant", "text", "第一轮的答案")
            h.http.add(sid, "assistant", "turn_duration")
            h.http.add(sid, "user", "text", "在 Persona 里问的别的事")
            h.http.add(sid, "assistant", "text", "半截私下的话")
        wait_until(lambda: replies(h), what="the answer")
        texts = "\n".join(s["text"] for s in h.sent())
        self.assertIn("第一轮的答案", texts)
        self.assertNotIn("半截私下的话", texts)

    def test_a_slow_conversation_holds_up_no_other(self):
        h = agent(self)
        slow, quick = running(h, ask(h, "/agent 慢的")), running(h, ask(h, "/agent 快的"))
        items, held, release = h.app.hub.items, threading.Event(), threading.Event()
        self.addCleanup(release.set)

        def read(mid, sid, *a, **kw):
            if sid == slow["session_id"]:
                held.set()
                release.wait(20)
            return items(mid, sid, *a, **kw)

        h.app.hub.items = read
        self.assertTrue(held.wait(5))  # …and only then the other's answer comes: a later round has to see it
        time.sleep(0.1)
        h.http.add(quick["session_id"], "assistant", "text", "快的好了")
        h.http.add(quick["session_id"], "assistant", "turn_duration")
        wait_until(lambda: [s for s in replies(h) if "快的好了" in s["text"]], what="the other's answer")
        self.assertFalse(release.is_set())
        self.assertEqual(state(h, slow), "running")

    def test_a_conversation_the_hub_no_longer_knows_is_not_waited_for(self):
        h = agent(self)
        run = running(h, ask(h, "/agent 会话没了"))
        with patch.object(agent_module, "MISSING_AFTER", 0.05):
            h.app.hub.items = lambda *a, **kw: (_ for _ in ()).throw(HubError(404, "no such session", "not_found"))
            wait_until(lambda: state(h, run) == "failed", what="given up")
        wait_until(lambda: [s for s in h.sent() if "找不到" in s["text"]], what="said so")

    def test_one_that_is_known_again_starts_the_count_anew(self):
        h = agent(self)
        run = running(h, ask(h, "/agent 时有时无"))
        items, n = h.app.hub.items, []

        def read(*a, **kw):
            n.append(1)
            if len(n) % 3:  # twice not known, then there after all
                raise HubError(404, "no such session", "not_found")
            return items(*a, **kw)

        with patch.object(agent_module, "MISSING_AFTER", 0.0):
            h.app.hub.items = read
            wait_until(lambda: len(n) >= 12 or state(h, run) != "running", what="some rounds")
        self.assertEqual(state(h, run), "running")

    def test_more_conversations_than_are_read_at_once_each_have_their_turn(self):
        read = []
        runs = [{"id": "r%d" % n, "machine_id": "m", "session_id": "s%d" % n} for n in range(4)]
        runner = SimpleNamespace(_mu=threading.Lock(), _polled={}, _polling=set(),
                                 _poll_group=lambda key, _runs: read.append(key[1]),
                                 app=SimpleNamespace(timing=SimpleNamespace(agent_poll=1.0)))
        with patch.object(agent_module, "POLL_AT_ONCE", 2):
            for _ in range(2):
                agent_module.AgentRunner._poll_all(runner, runs)
                runner._polling.clear()  # each took longer than the round, and is done before the next
        self.assertEqual(sorted(read), ["s0", "s1", "s2", "s3"])

    def test_a_hub_that_cannot_answer_is_waited_for(self):
        h = agent(self)
        run = running(h, ask(h, "/agent 网断了"))
        asked = []
        with patch.object(agent_module, "MISSING_AFTER", 0.0):
            h.app.hub.items = lambda *a, **kw: (asked.append(1), (_ for _ in ()).throw(HubError(503, "", "manager_offline")))
            wait_until(lambda: len(asked) >= 5, what="some rounds")
        self.assertEqual(state(h, run), "running")


class SleepTest(unittest.TestCase):
    def test_the_time_asleep_counts_in_no_limit(self):
        h = agent(self)
        runner, now = h.app.agent, time.time()
        self.assertLess(runner._waited_since(now - 100), 1.0)
        runner._note_sleep(now - 5 * 3600, time.monotonic() - 60)  # five hours by the clock, a minute awake
        self.assertAlmostEqual(runner._waited_since(now - 6 * 3600), 5 * 3600 - 60, delta=5)
        self.assertAlmostEqual(runner._waited_since(now - 3600), 3600, delta=5)  # asked while it slept
        self.assertLess(runner._waited_since(time.time() + 1), 1.0)
        runner._note_sleep(time.time() - 40, time.monotonic() - 35)  # a busy moment is no sleep
        self.assertEqual(len(runner._slept), 1)

    def test_a_night_waited_through_for_the_sign_in_is_counted_once(self):
        clock, noted, rounds = {"wall": 1e9, "ran": 500.0}, [], []
        clocks = SimpleNamespace(time=lambda: clock["wall"], monotonic=lambda: clock["ran"])

        def sign_in():
            if not rounds:
                clock["wall"] += 9 * 3600  # the lid closed for a night while it waited: the other clock stood still
            return True

        def note(wall, ran):
            noted.append((clock["wall"] - wall) - (clock["ran"] - ran))
            return clock["wall"], clock["ran"]

        stop, wake = threading.Event(), threading.Event()
        runner = SimpleNamespace(
            _stop=stop, _wake=wake, enabled=True, _note_sleep=note, _sign_in_back=sign_in, _marks_left=lambda: None,
            _round=lambda: (rounds.append(1), len(rounds) > 1 and stop.set()),
            app=SimpleNamespace(timing=SimpleNamespace(agent_poll=0.001)))
        with patch.object(agent_module, "time", clocks):
            agent_module.AgentRunner._loop(runner)
        self.assertEqual(noted[:2], [0.0, 0.0])
        self.assertEqual(runner._waited, (1e9, 1e9 + 9 * 3600))

    def test_a_request_goes_on_after_a_night(self):
        h = agent(self)
        run = running(h, ask(h, "/agent 合盖前问的"))
        runner, night = h.app.agent, 9 * 3600.0
        runner._note_sleep(time.time() - night, time.monotonic() - 1)
        made_older(h, run, night)
        h.http.add(run["session_id"], "assistant", "text", "醒来后写完的")
        h.http.add(run["session_id"], "assistant", "turn_duration")
        wait_until(lambda: replies(h), what="the answer")
        self.assertIn("醒来后写完的", replies(h)[0]["text"])

    def test_an_at_that_grew_old_while_it_was_got_ready_is_left_for_the_user(self):
        h = agent(self, auto_reply=True)
        h.app.store.autoreply_set(TEAM, True)
        runner, start_op = h.app.agent, h.app.agent._start_op

        def slept(run, *a):
            made_older(h, run, 3600)
            return start_op(run, *a)

        runner._start_op = slept
        m = h.world.push(TEAM, "user_example_b", "@示例用户 在吗", at_me=True)
        run = run_of(h, m)
        wait_until(lambda: state(h, run) == "failed", what="left")
        self.assertEqual(h.http.starts(), [])
        self.assertEqual(h.sent(), [])


class OwnAnswerTest(unittest.TestCase):
    def test_the_users_answer_while_the_asker_was_looked_up_ends_it(self):
        h = agent(self, auto_reply=True)
        h.app.store.autoreply_set(TEAM, True)
        kind_now, left = h.app.people.kind_now, []

        def answered_meanwhile(sender, epoch=None):
            out = kind_now(sender, epoch)
            h.world.push(TEAM, "me", "我来答：已经好了")
            left.append(1)
            return out

        h.app.people.kind_now = answered_meanwhile
        m = h.world.push(TEAM, "user_example_b", "@示例用户 好了吗", at_me=True, ago=0.5)
        wait_until(lambda: left, what="the asker looked up")
        time.sleep(0.4)
        self.assertEqual([r for r in h.app.store.runs_in_chat(TEAM) if r["request_id"] == m.id], [])


class HandOverTest(unittest.TestCase):
    def test_a_follow_up_that_never_left_leaves_the_earlier_request_waiting(self):
        h = agent(self)
        m = ask(h, "/agent 第一条")
        first = running(h, m)
        h.app.hub.send_message = lambda *a, **kw: (_ for _ in ()).throw(HubError(400, "refused", "bad_request", delivered="none"))
        second = ask(h, "/agent 第二条", root_id=m.id)
        wait_until(lambda: run_of(h, second)["state"] == "failed", what="the follow-up refused")
        self.assertEqual(state(h, first), "running")
        h.http.add(first["session_id"], "assistant", "text", "第一条的答案")
        h.http.add(first["session_id"], "assistant", "turn_duration")
        wait_until(lambda: [s for s in replies(h) if "第一条的答案" in s["text"]], what="its answer")

    def test_an_answer_that_comes_while_a_follow_up_is_on_its_way_is_given_once(self):
        h = agent(self)
        m = ask(h, "/agent 第一条")
        first = running(h, m)
        send, there, go = h.app.hub.send_message, threading.Event(), threading.Event()
        self.addCleanup(go.set)

        def slow(*a, **kw):
            out = send(*a, **kw)  # it arrived; only the word of it is late
            there.set()
            go.wait(10)
            return out

        h.app.hub.send_message = slow
        second = ask(h, "/agent 第二条", root_id=m.id)
        self.assertTrue(there.wait(5))
        h.http.add(first["session_id"], "assistant", "text", "两条一起答")
        h.http.add(first["session_id"], "assistant", "turn_duration")
        time.sleep(0.5)
        self.assertEqual([s for s in replies(h) if "两条一起答" in s["text"]], [], "whose it is is not known yet")
        go.set()
        wait_until(lambda: [s for s in replies(h) if "两条一起答" in s["text"]], what="the answer")
        time.sleep(0.3)
        self.assertEqual(len([s for s in replies(h) if "两条一起答" in s["text"]]), 1)
        self.assertEqual(h.app.store.run_get(first["id"])["superseded_by"], run_of(h, second)["id"])

    def test_a_follow_up_refused_after_the_answer_came_leaves_that_answer_alone(self):
        h = agent(self)
        m = ask(h, "/agent 第一条")
        first = running(h, m)
        there, go = threading.Event(), threading.Event()
        self.addCleanup(go.set)

        def refused(*a, **kw):
            there.set()
            go.wait(10)
            raise HubError(400, "refused", "bad_request", delivered="none")

        h.app.hub.send_message = refused
        second = ask(h, "/agent 第二条", root_id=m.id)
        self.assertTrue(there.wait(5))
        with h.http.lock:
            h.http.add(first["session_id"], "assistant", "text", "第一条的答案")
            h.http.add(first["session_id"], "assistant", "turn_duration")
        time.sleep(0.4)
        with h.http.lock:
            h.http.add(first["session_id"], "user", "text", "在 Persona 里问的别的事")
            h.http.add(first["session_id"], "assistant", "text", "半截私下的话")
        go.set()
        wait_until(lambda: run_of(h, second)["state"] == "failed", what="the follow-up refused")
        wait_until(lambda: [s for s in replies(h) if "第一条的答案" in s["text"]], what="its answer")
        self.assertNotIn("半截私下的话", "\n".join(s["text"] for s in h.sent()))

    def test_a_read_that_was_slow_while_a_follow_up_arrived_is_not_used(self):
        h = agent(self)
        m = ask(h, "/agent 第一条")
        first = running(h, m)
        items, send = h.app.hub.items, h.app.hub.send_message
        reading, there, go = threading.Event(), threading.Event(), threading.Event()
        self.addCleanup(go.set)

        def slow_read(mid, sid, *a, **kw):
            if threading.current_thread().name == "openmate-agent-poll" and not there.is_set():
                reading.set()
                there.wait(10)
                time.sleep(0.1)
                h.http.add(sid, "assistant", "text", "两条一起答")
                h.http.add(sid, "assistant", "turn_duration")
            return items(mid, sid, *a, **kw)

        def slow_send(*a, **kw):
            out = send(*a, **kw)
            there.set()
            go.wait(10)
            return out

        h.app.hub.items, h.app.hub.send_message = slow_read, slow_send
        self.assertTrue(reading.wait(5))
        ask(h, "/agent 第二条", root_id=m.id)
        self.assertTrue(there.wait(5))
        time.sleep(0.5)
        go.set()
        wait_until(lambda: [s for s in replies(h) if "两条一起答" in s["text"]], what="the answer")
        time.sleep(0.3)
        self.assertEqual(len([s for s in replies(h) if "两条一起答" in s["text"]]), 1)

    def test_a_follow_up_nobody_can_tell_of_holds_nothing_up_for_ever(self):
        h = agent(self)
        run = {"id": "a", "session_id": "s", "kind": ""}
        other = {"id": "b", "state": "starting", "send_pending": {"at": time.time(), "fields": {"session_id": "s"}}}
        with patch.object(h.app.store, "runs_in_state", return_value=[other]):
            self.assertTrue(h.app.agent._follow_up_going(run))
            self.assertFalse(h.app.agent._follow_up_going(dict(run, session_id="t")))
            other["send_pending"]["at"] -= agent_module.FOLLOW_UP_GOING + 1
            self.assertFalse(h.app.agent._follow_up_going(run))

    def test_one_that_arrived_takes_over(self):
        h = agent(self)
        m = ask(h, "/agent 第一条")
        first = running(h, m)
        second = ask(h, "/agent 第二条", root_id=m.id)
        running(h, second)
        cur = h.app.store.run_get(first["id"])
        self.assertEqual((cur["state"], cur["superseded_by"]), ("done", run_of(h, second)["id"]))


class ResumeTest(unittest.TestCase):
    def test_a_conversation_that_cannot_be_read_is_not_sent_to_again(self):
        h = agent(self)
        run = running(h, ask(h, "/agent 一条"))
        runner = h.app.agent
        runner._transcript = lambda *a, **kw: (_ for _ in ()).throw(HubError(503, "", "manager_offline"))
        self.assertIsNone(runner._send_seen(run, run, "openmate-x", time.monotonic() + 0.1))
        runner._transcript = lambda *a, **kw: ([], 0)
        self.assertIs(runner._send_seen(run, run, "openmate-x", time.monotonic() + 0.1), False)

    def test_a_forward_in_doubt_is_only_looked_for_after_a_restart(self):
        h, first, run1, sid = dispatched(self)
        msg = follow_up(h, first, "这条是追问的原文")
        rid = "omr_" + "2" * 20
        target = {"todo_id": "todo_1", "machine_id": "mac-agent", "session_id": "agent-1"}
        h.app.store.run_put({"id": rid, "chat_id": TEAM, "request_id": msg.id, "thread_key": first.id,
                             "root_id": first.id, "placement": "thread", "state": "starting", "created": time.time(),
                             "request_text": "这条是追问的原文", "replies": 0, "reply_inflight": 0, "reply_ids": [],
                             "machine_id": "mac-example", "session_id": sid, "continued": run1["id"], "asked": run1["id"],
                             "forward_pending": target, "forward_wait_until": time.time() + 0.5})
        h2 = h.restart(timing=fast(agent_send_wait=0.5))
        h2.wait_ok()
        wait_until(lambda: h2.app.store.run_get(rid)["state"] == "failed", what="said to be in doubt")
        self.assertEqual(h2.http.messages_to("mac-agent", "agent-1"), [])
        self.assertEqual(h2.http.messages_to("mac-example", sid), [])


    def test_a_forward_in_doubt_is_looked_for_though_its_time_ran_out_meanwhile(self):
        h, first, run1, sid = dispatched(self)
        msg = follow_up(h, first, "这条是追问的原文")
        rid = "omr_" + "3" * 20
        target = {"todo_id": "todo_1", "machine_id": "mac-agent", "session_id": "agent-1"}
        h.app.store.run_put({"id": rid, "chat_id": TEAM, "request_id": msg.id, "thread_key": first.id,
                             "root_id": first.id, "placement": "thread", "state": "starting", "created": time.time(),
                             "request_text": "这条是追问的原文", "replies": 0, "reply_inflight": 0, "reply_ids": [],
                             "machine_id": "mac-example", "session_id": sid, "continued": run1["id"], "asked": run1["id"],
                             "forward_pending": target, "forward_wait_until": time.time() - 3600})
        until = []
        with patch.object(agent_module.AgentRunner, "_confirm_forward",
                          lambda self, run, target, cmid, epoch, t: until.append(t - time.time()) or True):
            h2 = h.restart()
            h2.wait_ok()
            wait_until(lambda: until, what="looked for")
        self.assertGreater(until[0], h2.app.timing.agent_send_wait / 2)


class QuoteTest(unittest.TestCase):
    def test_a_quote_recalled_since_it_was_read_is_not_shown_again(self):
        h = agent(self)
        runner = h.app.agent
        old = Message("9001", TEAM, 1, sender_id="u1", text="已经撤回的旧消息", at=time.time() - 9000)
        with patch.object(h.app, "read_quoted_message", return_value=old) as read:
            self.assertEqual(runner._message_context(TEAM, old.id, None)["text"], old.text)
            self.assertEqual(runner._message_context(TEAM, old.id, None)["text"], old.text)
            self.assertEqual(read.call_count, 1, "kept for the same request")
            runner.on_recalled(TEAM, old.id, h.app.account_epoch())
            self.assertIsNone(runner._message_context(TEAM, old.id, None))


if __name__ == "__main__":
    unittest.main()
