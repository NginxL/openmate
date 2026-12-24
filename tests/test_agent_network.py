"""Lost replies and disconnects around /agent writes, through the scoped HTTP client."""

import functools
import os
import sys
import tempfile
import threading
import time
import unittest
from dataclasses import fields
from types import SimpleNamespace
from unittest.mock import Mock, patch

from harness import HubSideError, fast, openmate_feishu, stamp, wait_until
from openmate_core.agent import AgentRunner
from openmate_core.app import ConnectorApp
from openmate_core.hub import HubError
from openmate_core.store import Store
from test_agent import agent, ask, replies, run_of, running, started
from test_agent_forward import FORWARDED, dispatched, follow_up, forwarded


ABSENT = "网络中断，已核对 Persona，没找到这个请求开的会话。"
UNSURE = "网络中断，还没法确认 Persona 有没有为这条请求开会话。"


def timing(scale=1.0, **overrides):
    options = dict(agent_hub_wait=0.8, agent_hub_probe=0.035, agent_doubt_age=0.24, agent_doubt_stable=0.12,
                   agent_doubt_lookup=0.10, agent_doubt_cleanup=0.9, agent_send_wait=0.4)
    options.update(overrides)
    # The same tests run against origin/main, whose Timing doesn't have these fields yet.
    available = {f.name for f in fields(fast())}
    return fast(**{k: v * scale for k, v in options.items() if k in available})


UNIT_MOST = 12.0


@functools.lru_cache(maxsize=None)
def unit() -> float:
    """How many of timing()'s seconds make one here: at least 2, more where a timed wait wakes late.

    The start reconciliation takes a probe as continuous with the one before only when it comes within two probe
    periods, and a lookup as current only when it takes under one (10 s and 5 s in production). At timing()'s 35 ms
    period that leaves 35 ms for all that delays a probe: how late its wait wakes, the step's own work, and any moment
    the thread is kept off the CPU. GitHub's macOS VMs coalesce timers and woke 35 ms waits 50 to 150 ms late
    (2026-12-14; Linux under 1 ms, a Mac at normal priority about 10 ms): there the clear and re-open tests failed every
    run, and the negative ones passed without testing anything. And on a Mac running a second suite alongside, 35 ms
    was once too little for test_clear_lookups_reopen_once_even_after_original_wait (a 0.38 s window). So
    StartNetworkTest's real-clock tests stretch every timing, and every bound they wait for, by this one factor: two at
    least, more where half a probe period would not cover the latest of a few waits measured here plus the step's few
    milliseconds. Each timing's relation to the others stays as it is, and so does each bound a wait of theirs has
    (StartNetworkTest's own helpers). At most UNIT_MOST: CI's macOS VMs needed 4.7 to 8.9 (2026-12-14), and a host
    later than that fails these tests rather than keep them running for many minutes."""
    stop, late = threading.Event(), 0.0
    for _ in range(12):
        began = time.monotonic()
        stop.wait(0.035)
        late = max(late, time.monotonic() - began - 0.035)
    factor = min(UNIT_MOST, max(2.0, 2 * (late + 0.005) / 0.035))
    if factor > 2:
        print("test_agent_network: timed waits wake up to %.0f ms late here; StartNetworkTest's timings x%.1f%s"
              % (late * 1000, factor, " (at most)" if factor == UNIT_MOST else ""), file=sys.stderr)
    return factor


def settle(h, msg, state, timeout=2.5):
    def matches():
        run = run_of(h, msg)
        return run if run["state"] == state else None
    try:
        run = wait_until(matches, timeout=timeout, what=state)
        if state == "failed" and run.get("error"):
            wait_until(lambda: any(run["error"] in sent["text"] for sent in replies(h)), timeout=2 * timeout,
                       what="failure notice")
        return run
    except AssertionError as e:
        run = run_of(h, msg)
        raise AssertionError("wanted %s, got %s (ours_seen=%s, error=%s)" %
                             (state, run["state"], run.get("ours_seen"), run.get("error"))) from e


def resolve(h, msg, sid="sess-1", text="对账后的回答", timeout=5.0):
    run = running(h, msg, timeout=timeout)
    assert run["session_id"] == sid, run
    h.http.add(sid, "assistant", "text", text)
    h.http.end_turn(sid)
    wait_until(lambda: any(x["text"].startswith(text) for x in replies(h)), timeout=timeout, what=text)
    return run


def list_lookups(h):
    return [r for r in h.http.session_rows() if r["query"].get("include_hidden") == "1" and
            "state" not in r["query"] and "session_id" not in r["query"]]


class RestartWriteTest(unittest.TestCase):
    def cut_off(self, h, method, *, post=False):
        """Exit the worker at the HTTP boundary, after the pending write has been saved."""
        runner = h.app.agent
        submit = getattr(runner.hub, method)
        cut = threading.Event()
        responses = []

        def interrupted(*args, **kwargs):
            try:
                if post:
                    responses.append(submit(*args, **kwargs))
            except HubError as e:
                responses.append(e.code)
            runner._stop.set()
            cut.set()
            raise SystemExit

        interceptor = patch.object(runner.hub, method, side_effect=interrupted)
        call = interceptor.start()
        self.addCleanup(interceptor.stop)
        return cut, call, responses

    def test_restart_before_start_post_uses_the_kept_op_and_body(self):
        h = agent(self, timing=timing())
        cut, call, _ = self.cut_off(h, "start_conversation")
        msg = ask(h, "/agent 启动发出前重启")
        self.assertTrue(cut.wait(2))
        kept = run_of(h, msg)
        self.assertTrue(kept["start_doubt"]["op_sent_at"])
        self.assertFalse(kept["start_doubt"].get("at"))
        self.assertEqual(h.http.starts(), [])

        h2 = h.restart()
        h2.wait_ok()
        resumed = resolve(h2, msg)
        self.assertEqual([p["op"] for p in h.http.starts()], [call.call_args.kwargs["op_id"]])
        self.assertEqual(h.http.starts()[0]["body"]["prompt"], call.call_args.args[0])
        self.assertEqual(resumed.get("ref", kept["id"]), kept["id"])
        self.assertFalse(resumed.get("error"))
        self.assertFalse(list_lookups(h2))

    def test_restart_after_lost_success_adopts_the_same_op_receipt(self):
        h = agent(self, timing=timing())
        h.http.lost_starts = 1
        cut, _, responses = self.cut_off(h, "start_conversation", post=True)
        msg = ask(h, "/agent 成功回执丢失后重启")
        self.assertTrue(cut.wait(2))
        self.assertEqual(responses, ["hub_unreachable"])
        first = h.http.starts()[0]
        self.assertEqual(h.http.ops[first["op"]]["answer"]["session"]["session_id"], "sess-1")
        self.assertFalse(run_of(h, msg)["start_doubt"].get("at"))

        h2 = h.restart()
        h2.wait_ok()
        resumed = resolve(h2, msg)
        self.assertEqual([(p["op"], p["body"]) for p in h.http.starts()], [(first["op"], first["body"])] * 2)
        self.assertEqual(list(h.http.sessions), ["sess-1"])
        self.assertFalse(resumed.get("reconciled_at"))
        self.assertFalse(list_lookups(h2))

    def test_restart_after_unknown_reasks_before_reconciling(self):
        h = agent(self, timing=timing())
        h.http.start_unknown = True
        cut, _, responses = self.cut_off(h, "start_conversation", post=True)
        msg = ask(h, "/agent 收到 unknown 时重启")
        self.assertTrue(cut.wait(2))
        self.assertEqual(responses, ["unknown"])
        first = h.http.starts()[0]
        self.assertFalse(run_of(h, msg)["start_doubt"].get("at"))

        h2 = h.restart()
        h2.wait_ok()
        resumed = resolve(h2, msg)
        starts = h.http.starts()
        self.assertEqual([(p["op"], p["body"]) for p in starts], [(first["op"], first["body"])] * 2)
        self.assertEqual(h.http.ops[first["op"]]["state"], "unknown")
        self.assertTrue(resumed["reconciled_at"])
        lookup = h.http.requests.index(list_lookups(h2)[0])
        self.assertEqual(sum(p is starts[0] or p is starts[1] for p in h.http.requests[:lookup]), 2)
        self.assertEqual(list(h.http.sessions), ["sess-1"])

    def test_restart_before_followup_post_sends_once_to_the_original_session(self):
        h = agent(self, timing=timing())
        first = ask(h, "/agent 开会话")
        resolve(h, first)
        cut, _, _ = self.cut_off(h, "send_message")
        msg = follow_up(h, first, "/agent 问助手 续聊发出前重启")
        self.assertTrue(cut.wait(2))
        fields = run_of(h, msg)["send_pending"]["fields"]
        self.assertFalse(h.http.messages_to("mac-example", "sess-1"))
        before = len(h.http.requests)

        h2 = h.restart()
        h2.wait_ok()
        resumed = resolve(h2, msg, text="续聊的回答")
        done = settle(h2, msg, "done")
        sends = h.http.messages_to("mac-example", "sess-1")
        self.assertEqual([p["body"]["client_msg_id"] for p in sends], [fields["client_msg_id"]])
        self.assertIn("续聊发出前重启", sends[0]["body"]["text"])
        self.assertTrue(any(p["path"].endswith("/sess-1/items") and p["query"].get("after_seq") == str(fields["last_seq"])
                            for p in h.http.requests[before:h.http.requests.index(sends[0])]))
        self.assertEqual(resumed["continued"], fields["continued"])
        self.assertFalse(done.get("error"))
        self.assertEqual(len(h.http.starts()), 1)

    def test_restart_after_the_conversation_was_found_deleted_starts_a_new_one(self):
        # (Feishu's agent_restart_gone) cut off between dropping the deleted conversation's send and asking for the new
        # one: nothing was delivered anywhere, so the resume starts the new conversation, never "cannot confirm"; also
        # for a follow-up that first waited for the earlier request's start (waiting_start)
        for waited in (False, True):
            with self.subTest(waited=waited):
                h = agent(self, timing=timing())
                first = ask(h, "/agent 开会话")
                run1 = resolve(h, first)
                h.http.send_refused["sess-1"] = (410, "conversation_deleted", "none")
                runner = h.app.agent
                cut = threading.Event()

                def interrupted(*args, **kwargs):
                    runner._stop.set()
                    cut.set()
                    raise SystemExit

                for name, fake in (("_start_op", Mock(side_effect=interrupted)),
                                   ("_topic_doubt", Mock(return_value=run1["id"] if waited else ""))):
                    interceptor = patch.object(runner, name, fake)
                    interceptor.start()
                    self.addCleanup(interceptor.stop)
                msg = follow_up(h, first, "/agent 会话删了以后重启")
                self.assertTrue(cut.wait(2))
                kept = run_of(h, msg)
                self.assertTrue(kept.get("gone_restart"))
                self.assertFalse(kept.get("send_pending") or kept.get("start_op") or kept.get("waiting_start"))
                self.assertEqual(len(h.http.starts()), 1)

                h2 = h.restart()
                h2.wait_ok()
                resumed = running(h2, msg)
                self.assertNotEqual(resumed["session_id"], "sess-1")
                self.assertEqual(len(h.http.starts()), 2)
                self.assertEqual(len(h.http.messages_to("mac-example", "sess-1")), 1, "the deleted one: asked once")
                self.assertFalse(any("扩展重启了" in m["text"] or "没有发出" in m["text"] for m in h2.sent()))

    def test_restart_before_forward_post_sends_once_to_the_task_agent(self):
        h, first, original, sid = dispatched(self, timing=timing())
        cut, call, _ = self.cut_off(h, "send_message")
        msg = follow_up(h, first, "/agent 转交发出前重启")
        self.assertTrue(cut.wait(2))
        target = run_of(h, msg)["forward_pending"]
        self.assertFalse(h.http.messages_to("mac-agent", "agent-1"))
        before = len(h.http.requests)

        h2 = h.restart()
        h2.wait_ok()
        resumed = settle(h2, msg, "forwarded")
        sends = h.http.messages_to("mac-agent", "agent-1")
        self.assertEqual([p["body"]["client_msg_id"] for p in sends], [call.call_args.args[3]])
        self.assertIn("转交发出前重启", sends[0]["body"]["text"])
        self.assertTrue(any(p["path"].endswith("/agent-1/items")
                            for p in h.http.requests[before:h.http.requests.index(sends[0])]))
        self.assertEqual(resumed["forward"], target)
        self.assertFalse(resumed.get("error"))
        self.assertFalse(h.http.messages_to("mac-example", sid))
        self.assertEqual(len(h.http.starts()), 1)
        wait_until(lambda: any(FORWARDED in p["text"] and p["reply_to"] == msg.id for p in h2.sent()), what="forward note")
        h2.tool("agent_reply", request=original["id"], text="转交的回答")
        self.assertTrue(any(p["text"].startswith("转交的回答") and p["reply_to"] == msg.id for p in replies(h2)))


class StartNetworkTest(unittest.TestCase):
    # Its real-clock tests count in unit()s: the timings, and every bound a wait of theirs has.
    @staticmethod
    def timing(**overrides):
        return timing(unit(), **overrides)

    @staticmethod
    def wait_until(cond, timeout=5.0, what="condition"):
        return wait_until(cond, timeout * unit(), what)

    @staticmethod
    def settle(h, msg, state):
        return settle(h, msg, state, 2.5 * unit())

    @staticmethod
    def resolve(h, msg, sid="sess-1", text="对账后的回答"):
        return resolve(h, msg, sid, text, 5 * unit())

    @staticmethod
    def running(h, msg):
        return running(h, msg, timeout=5 * unit())

    @staticmethod
    def started(h, n=1):
        return started(h, n, timeout=5 * unit())

    def test_in_doubt_adopts_reporter_and_delivers_answer(self):
        h = agent(self, timing=self.timing())
        h.http.list_sessions = False
        h.http.start_doubts = [("assistant_in_doubt", True)]
        msg = ask(h, "/agent 这一单的状态")
        run = self.resolve(h, msg)
        self.assertEqual(run["start_doubt"]["ref"], run["id"])
        self.assertEqual(len(h.http.starts()), 1)
        self.assertEqual(len(replies(h)), 1)

    def test_unknown_and_reused_receipts_adopt_from_hidden_session_list(self):
        for code in ("unknown", "op_id_reused"):
            with self.subTest(code=code):
                h = agent(self, timing=self.timing())
                h.http.probe_status = 503
                h.http.list_reporters = False
                if code == "unknown":
                    h.http.start_unknown = True
                else:
                    h.http.start_doubts = [(code, True)]
                msg = ask(h, "/agent 隐藏会话")
                self.started(h)
                self.wait_until(lambda: h.http.sessions, what="session created")
                h.http.sessions["sess-1"]["hidden"] = True
                h.http.probe_status = 200
                self.resolve(h, msg)
                self.assertEqual(len(h.http.starts()), 1)
                self.assertTrue(list_lookups(h))
                self.assertTrue(all("cursor" not in p["query"] for p in list_lookups(h)))

    def test_clear_lookups_reopen_once_even_after_original_wait(self):
        h = agent(self, timing=self.timing(agent_hub_wait=0.38, agent_doubt_age=0.22))
        h.http.lost_starts = 1000
        msg = ask(h, "/agent 等回执")
        first = self.started(h)
        # Hide the first conversation from the hub permanently to exercise two negative snapshots after the POST deadline.
        self.wait_until(lambda: h.http.sessions, what="hub received first start")
        with h.http.lock:
            h.http.sessions.clear()
        self.wait_until(lambda: list_lookups(h), what="POST deadline led to lookup")
        h.http.lost_starts = 0
        run = self.resolve(h, msg, "sess-2")
        ops = {r["op"] for r in h.http.starts()}
        self.assertEqual(len(ops), 2)
        self.assertEqual(run["ref"], run["id"] + ".2")
        self.assertNotEqual(run["start_op"], first["op"])
        self.assertGreaterEqual(len(list_lookups(h)), 2)

    def test_second_lookup_discovers_the_original(self):
        h = agent(self, timing=self.timing(agent_doubt_lookup=0.18))
        h.http.start_doubts = [("assistant_in_doubt", False)]
        msg = ask(h, "/agent 会话晚一点登记")
        post = self.started(h)
        self.wait_until(lambda: h.http.session_pages, what="first snapshot built")
        self.assertEqual(h.http.session_pages[0], [])
        h.http.add_conversation(post["body"])
        self.resolve(h, msg)
        self.assertEqual(h.http.session_pages[1], ["sess-1"])
        self.assertEqual(len(h.http.starts()), 1)

    def test_first_item_pending_disqualifies_negative_lookups(self):
        h = agent(self, timing=self.timing())
        h.http.hide_first_item = True
        h.http.start_doubts = [("assistant_in_doubt", True)]
        msg = ask(h, "/agent 会话已有，首条未到")
        self.assertIn("还没法确认", self.settle(h, msg, "failed")["error"])
        self.assertGreaterEqual(len(list_lookups(h)), 2)
        self.assertEqual(len(h.http.starts()), 1)

    def test_health_without_bus_never_counts_as_clear(self):
        h = agent(self, timing=self.timing())
        h.http.probe_status = 503
        h.http.start_doubts = [("assistant_in_doubt", False)]
        msg = ask(h, "/agent bus 掉线")
        self.assertIn("还没法确认", self.settle(h, msg, "failed")["error"])
        self.assertTrue(any(r["path"] == "/api/v1/health" for r in h.http.requests))
        self.assertTrue(any(r["path"] == "/api/v1/assistant" for r in h.http.requests))
        self.assertEqual(list_lookups(h), [])
        self.assertEqual(len(h.http.starts()), 1)

    def test_stability_gate_prevents_reopen(self):
        h = agent(self, timing=self.timing(agent_doubt_stable=3))
        h.http.start_doubts = [("assistant_in_doubt", False)]
        msg = ask(h, "/agent bus 刚通")
        self.assertIn("还没法确认", self.settle(h, msg, "failed")["error"])
        self.assertGreaterEqual(len(list_lookups(h)), 2)
        self.assertEqual(len(h.http.starts()), 1)

    def test_truncated_first_page_cannot_establish_absence(self):
        h = agent(self, timing=self.timing())
        h.http.start_doubts = [("assistant_in_doubt", False)]
        h.http.list_more = True
        h.http.add_conversation({"prompt": "无关的首条消息"})
        msg = ask(h, "/agent snapshot 装不下")
        self.assertIn("还没法确认", self.settle(h, msg, "failed")["error"])
        self.assertTrue(all("cursor" not in p["query"] for p in list_lookups(h)))
        self.assertEqual(len(h.http.starts()), 1)

    def test_ignores_tool_result_and_later_user_text(self):
        h = agent(self, timing=self.timing())
        h.http.list_reporters = False
        h.http.probe_status = 503
        h.http.start_doubts = [("assistant_in_doubt", False)]
        msg = ask(h, "/agent 不认后面的引用")
        first = self.started(h)
        ref = run_of(h, msg)["id"]
        h.http.add_conversation(first["body"], "real")
        other = h.http.add_conversation({"prompt": "另一个请求"})
        h.http.add(other, "user", "tool_result", 'request 填 "%s"' % ref)
        h.http.add(other, "user", "text", 'request 填 "%s"' % ref)
        h.http.probe_status = 200
        self.resolve(h, msg, "real")
        self.assertEqual(h.http.session_pages[0], [other, "real"])
        self.assertTrue(any(r["path"].endswith("/%s/items" % other) for r in h.http.requests))
        self.assertEqual(len(h.http.starts()), 1)

    def test_clipped_first_text_with_image_matches(self):
        h = agent(self, timing=self.timing())
        h.http.start_doubts = [("assistant_in_doubt", True)]
        h.http.clip_start = 2400
        h.app.agent._request_images = lambda run, row: [{"mime": "image/png", "data": "aW1hZ2U="}]
        original = h.app.agent.build_prompt
        h.app.agent.build_prompt = lambda *args: original(*args) + "长" * 26000
        msg = ask(h, "/agent 读图与长文本")
        run = self.resolve(h, msg)
        self.assertTrue(self.started(h)["body"]["images"])
        self.assertGreater(len(run["start_prompt"]), len(h.http.sessions["sess-1"]["items"][0]["text"]))

    def test_reopened_op_rejects_old_reply_and_stops_late_original(self):
        h = agent(self, timing=self.timing())
        h.http.start_doubts = [("assistant_in_doubt", False)]
        msg = ask(h, "/agent 原请求后来才到")
        original = self.started(h)
        run = self.running(h, msg)
        self.assertNotEqual(self.started(h, 2)["op"], original["op"])
        self.assertIn('request 填 "%s.2"' % run["id"], self.started(h, 2)["body"]["prompt"])
        self.assertNotIn('"%s"' % run["id"], self.started(h, 2)["body"]["prompt"])  # the old id is no longer given
        with self.assertRaisesRegex(HubSideError, "另一个会话"):
            h.tool("agent_reply", request=run["id"], text="旧回答")
        old = h.http.add_conversation(original["body"])
        self.wait_until(lambda: h.http.sessions[old]["stopped"], what="late original stopped")
        h.tool("agent_reply", request=run["ref"], text="重开的回答")
        self.assertEqual(len(replies(h)), 1)

    def run_second_doubt(self, *, last_lookup_delay=0.0, last_probe_delay=0.0, case="", lookup=1):
        app = ConnectorApp(openmate_feishu.platform(), timing=timing(
            agent_hub_wait=5, agent_hub_probe=1, agent_doubt_age=1, agent_doubt_stable=2, agent_doubt_lookup=lookup))
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        app.store = Store(os.path.join(temp.name, "openmate.db"))
        self.addCleanup(app.store.close)
        start = Mock(side_effect=[HubError(502, "lost receipt", "assistant_in_doubt") for _ in range(2)])
        elapsed = 0.0
        created = time.time()
        clock = SimpleNamespace(monotonic=lambda: elapsed, time=lambda: created + elapsed)
        woke = []
        early = case not in ("", "whole_probe_times_out", "whole_lookup_times_out")

        def advance(seconds):
            nonlocal elapsed
            if early and start.call_count == 2 and elapsed + seconds == 7 and not woke:  # the second pass's deadline
                woke.append(seconds)
                seconds -= 0.001
            elapsed += seconds
            return False

        def until(at):  # a request that ends then: it used its time, or the hub answered late
            nonlocal elapsed
            elapsed = at

        def timeout_at(at):
            until(at)
            return HubError(0, "连不上 Persona hub（timeout）", "network", timed_out=True)

        def second():
            return start.call_count == 2

        def last():  # the step after the last wait (woke 1 ms short of the deadline): less than a period left
            return second() and bool(woke)

        def row(sid, at):
            return {"machine_id": "mac", "session_id": sid, "at": stamp(created + at)}

        # The second pass starts at t=2 and has enough clear probes by t=4; its deadline is t=7. Delay its last lookup
        # past one probe interval, or make its last healthy probe arrive >2 intervals after the previous one. Or make
        # the hub do something else in the step at t=6 (a whole period left), or in one more step after the last wait
        # (case: what the hub does then; lookup=0.9 makes a lookup due there too).
        def probe(timeout):
            if second() and timeout == 2:
                advance(last_probe_delay)
            if case == "whole_probe_times_out" and second() and timeout == 1:
                raise timeout_at(7.0)
            if not last():
                return
            if case == "probe_cut":
                raise timeout_at(elapsed + timeout)
            if case == "lookup_cut":
                until(elapsed + timeout)  # answers just in time, and leaves the lookup none
            if case == "early_fail_probe":
                raise HubError(0, "连不上 Persona hub（ConnectionRefusedError）", "not_connected")
            if case == "probe_503_at_deadline":
                until(7.0)
                raise HubError(503, "assistant bus is down", "assistant_offline")
            if case == "connection_cut_at_deadline":
                until(7.0)
                raise HubError(0, "和 Persona hub 的连接中途断了（IncompleteRead）", "network")
            if case == "probe_cut_after_pause":
                raise timeout_at(9.5)
            if case.startswith("probe_cut_at_"):  # the last good probe was at t=6: two periods, and just past them
                raise timeout_at({"probe_cut_at_two_periods": 8.0, "probe_cut_at_just_past_two_periods": 8.001,
                                  "probe_cut_at_two_and_a_half_periods": 8.5}[case])
            if case == "probe_times_out_early":  # it gave up with time still left: not the window's end
                raise timeout_at(6.9995)

        def reporters(timeout):
            if case in ("known_candidate_unread", "pending_then_cut", "partial_at_deadline", "seq_stuck_at_deadline",
                        "new_beside_known_read_times_out"):
                # another request's session, there all along; and one new at the last step, read first
                new = case in ("pending_then_cut", "new_beside_known_read_times_out") and last()
                return ([row("new", elapsed)] if new else []) + [row("old", 1)]
            if not last():
                return []
            if case == "missing_id_at_deadline":
                return [dict(row("x", elapsed), machine_id="")]
            if case == "early_fail_lookup":
                raise HubError(503, "assistant bus is down", "assistant_offline")
            if case == "lookup_403_at_deadline":
                until(7.0)
                raise HubError(403, "forbidden", "forbidden")
            if case == "new_candidate_unread":
                until(7.0)
                return [row("new", 7)]
            if case == "new_candidate_read_times_out":
                return [row("new", elapsed)]
            if case == "lookup_cut_after_pause":
                raise timeout_at(8.5)
            if case == "lookup_times_out_early":
                raise timeout_at(6.9995)
            return []

        def candidates(timeout):
            if second() and timeout == 1:
                advance(last_lookup_delay)
            if case == "whole_lookup_times_out" and second() and timeout == 1:
                raise timeout_at(7.0)
            if last() and case == "early_fail_lookup":
                raise timeout_at(7.0)
            if last() and case == "list_malformed_at_deadline":
                until(7.0)
                raise HubError(0, "hub 的会话列表不是列表")
            if last() and case == "truncated":
                until(elapsed + timeout)
                return {"sessions": [], "has_more": True}
            return {"sessions": []}

        def items(mid, sid, **kw):
            if sid == "old" and not last():
                return {"items": [{"seq": 1, "role": "user", "kind": "text", "text": 'request 填 "another"'}]}
            if sid == "old" and case == "partial_at_deadline":
                return {"items": [], "partial": True}
            if sid == "old" and case == "seq_stuck_at_deadline":  # no user text yet, and a next page that never moves on
                return {"items": [{"seq": 0, "role": "assistant", "kind": "text", "text": "…"}], "more_after": True}
            if sid == "new" and case == "pending_then_cut":
                return {"items": [], "more_after": False}  # its first item is still on its way
            raise timeout_at(7.0)

        app.hub = SimpleNamespace(health=Mock(), start_conversation=start, assistant_probe=probe,
                                  reporters=reporters, start_candidates=candidates, items=items)
        runner = AgentRunner(app)
        run = dict(id="run", chat_id="chat", request_id="msg", thread_key="msg", kind="agent", state="starting",
                   created=created, start_machine="", start_prompt='request 填 "run"')
        app.store.run_put(run)
        with patch("openmate_core.agent.time", clock), patch.object(runner._stop, "wait", side_effect=advance), \
                patch.object(runner, "_watch_old_start"), patch.object(runner, "_post_once") as notice:
            runner._start_go(run, None, None)

        run = app.store.run_get("run")
        self.assertEqual(run["state"], "failed")
        notice.assert_called_once()
        self.assertEqual(notice.call_args.args[2], run["error"])
        self.assertEqual(start.call_count, 2)
        self.assertNotEqual(start.call_args_list[0].kwargs["op_id"], start.call_args_list[1].kwargs["op_id"])
        self.assertEqual(start.call_args_list[1].args[0], 'request 填 "run.2"')
        self.assertEqual(run["start_doubt"]["reopens"], 1)
        self.assertEqual(run["start_doubt"]["op_sent_at"], created + 2)
        self.assertEqual(bool(woke), early, "the last wait woke short of the deadline" if early else "it did not")
        return run["error"]

    def assert_second_doubt(self, want, *cases):
        for case in cases:
            with self.subTest(case=case):
                self.assertEqual(self.run_second_doubt(case=case, lookup=0.9), want)

    def test_second_doubt_cannot_reopen(self):
        self.assertIn("没找到", self.run_second_doubt())

    def test_second_doubt_with_a_slow_last_lookup_is_uncertain(self):
        self.assertEqual(self.run_second_doubt(last_lookup_delay=1.25), UNSURE)

    def test_second_doubt_with_a_late_probe_is_uncertain(self):
        self.assertEqual(self.run_second_doubt(last_probe_delay=1.5), UNSURE)

    def test_second_doubt_keeps_its_clear_result_when_the_window_cuts_the_last_step(self):
        # timed out as the deadline came, begun with less than a period left, within the limits a success keeps to;
        # the session the last lookup could not read again is one whose first text was another request's
        self.assert_second_doubt(ABSENT, "probe_cut", "lookup_cut", "known_candidate_unread", "probe_cut_at_two_periods")

    def test_second_doubt_is_uncertain_after_what_the_hub_said_at_the_deadline(self):
        # before the deadline or as it came, whatever the time left: refusals, error statuses, a cut-off or malformed
        # answer, a first page that does not cover the window, a first item on its way
        self.assert_second_doubt(UNSURE, "early_fail_probe", "early_fail_lookup", "probe_503_at_deadline",
                                 "lookup_403_at_deadline", "list_malformed_at_deadline", "connection_cut_at_deadline",
                                 "truncated", "pending_then_cut", "missing_id_at_deadline", "partial_at_deadline",
                                 "seq_stuck_at_deadline")

    def test_second_doubt_is_uncertain_with_a_listed_session_nobody_read(self):
        # one new to this pass: not to be taken for the old one it did check (another request's)
        self.assert_second_doubt(UNSURE, "new_candidate_unread", "new_candidate_read_times_out",
                                 "new_beside_known_read_times_out")

    def test_second_doubt_is_uncertain_when_the_last_step_had_time_or_took_too_long(self):
        # a whole period and still timed out (slow); begun short of time, but timed out with time still left; or a
        # probe more than two periods after the last good one, a lookup longer than a period
        self.assert_second_doubt(UNSURE, "whole_probe_times_out", "whole_lookup_times_out", "probe_times_out_early",
                                 "lookup_times_out_early", "probe_cut_at_just_past_two_periods",
                                 "probe_cut_at_two_and_a_half_periods", "probe_cut_after_pause", "lookup_cut_after_pause")

    def test_only_marked_start_401_is_retried(self):
        h = agent(self, timing=self.timing())
        h.http.start_auth = [True]
        msg = ask(h, "/agent hub 拒绝令牌")
        run = self.running(h, msg)
        self.assertEqual(len(h.http.starts()), 2)
        self.assertEqual({p["op"] for p in h.http.starts()}, {run["start_op"]})
        h.http.start_auth = [False]
        msg2 = ask(h, "/agent 普通 401")
        self.assertIn("令牌无效", self.settle(h, msg2, "failed")["error"])
        self.assertEqual(len(h.http.starts()), 3)

    def test_same_op_survives_three_relay_eofs(self):
        h = agent(self, timing=self.timing())
        h.http.lost_starts = 3
        msg = ask(h, "/agent 回包丢三次")
        run = self.resolve(h, msg)
        self.assertEqual(len(h.http.starts()), 4)
        self.assertEqual({p["op"] for p in h.http.starts()}, {run["start_op"]})

    def test_pending_at_deadline_adopts_the_session(self):
        h = agent(self, timing=self.timing(agent_hub_wait=0.28))
        h.http.start_pending = 1000
        msg = ask(h, "/agent 期限到还在 pending")
        run = self.resolve(h, msg)
        self.assertTrue(list_lookups(h))
        self.assertEqual({p["op"] for p in h.http.starts()}, {run["start_op"]})

    def test_restart_resumes_lookup_without_posting_old_op(self):
        h = agent(self, timing=self.timing())
        h.http.probe_status = 503
        h.http.start_doubts = [("assistant_in_doubt", True)]
        msg = ask(h, "/agent 对账时重启")
        first = self.wait_until(lambda: run_of(h, msg).get("start_doubt", {}).get("at"), timeout=1.5,
                           what="persisted doubt")
        h2 = h.restart()
        h2.wait_ok()
        h.http.probe_status = 200
        run = self.resolve(h2, msg)
        self.assertGreaterEqual(first, run["start_doubt"]["first_sent"])
        self.assertEqual(len(h.http.starts()), 1)

    def test_overnight_resume_adopts_or_reports_absence_without_reopening(self):
        for opened in (True, False):
            with self.subTest(opened=opened):
                h = agent(self, timing=self.timing())
                h.http.probe_status = 503
                h.http.start_doubts = [("assistant_in_doubt", opened)]
                msg = ask(h, "/agent 隔夜恢复")
                self.started(h)
                rid = run_of(h, msg)["id"]
                self.wait_until(lambda: run_of(h, msg).get("start_doubt", {}).get("at"), timeout=1.5, what="doubt")
                h.app.store._tx(lambda db: db.execute("UPDATE runs SET created = ? WHERE id = ?",
                                                      (time.time() - 86400, rid)))
                cur = run_of(h, msg)
                cur["start_doubt"]["at"] -= 86400
                h.app.store.run_put(cur)
                h2 = h.restart()
                h2.wait_ok()
                h.http.probe_status = 200
                if opened:
                    self.assertEqual(self.resolve(h2, msg)["session_id"], "sess-1")
                else:
                    self.assertIn("没找到", self.settle(h2, msg, "failed")["error"])
                self.assertEqual(len(h.http.starts()), 1)

    def test_stop_during_lookup_stops_late_session(self):
        h = agent(self, timing=self.timing())
        h.http.probe_status = 503
        h.http.start_doubts = [("assistant_in_doubt", False)]
        msg = ask(h, "/agent 一会停掉")
        first = self.started(h)
        self.wait_until(lambda: run_of(h, msg).get("start_doubt", {}).get("at"), timeout=1.5, what="doubt")
        ask(h, "/stop", root_id=msg.id, parent_id=msg.id, placement="thread")
        self.settle(h, msg, "stopped")
        sid = h.http.add_conversation(first["body"])
        h.http.probe_status = 200
        self.wait_until(lambda: h.http.sessions[sid]["stopped"], what="late original stopped")

    def test_wiped_run_stops_late_session_without_chat_message(self):
        h = agent(self, timing=self.timing())
        h.http.probe_status = 503
        h.http.start_doubts = [("assistant_in_doubt", False)]
        msg = ask(h, "/agent 换账号以后要停")
        first = self.started(h)
        self.wait_until(lambda: run_of(h, msg).get("start_doubt", {}).get("at"), timeout=1.5, what="doubt")
        h.app.store.wipe_account_data()
        sid = h.http.add_conversation(first["body"])
        h.http.probe_status = 200
        self.wait_until(lambda: h.http.sessions[sid]["stopped"], what="late original stopped")
        self.assertFalse(replies(h))

    def test_quiet_guest_and_document_doubts_fail_silently(self):
        for kind, opened in (("auto", True), ("doc", True), ("auto", False), ("doc", False)):
            with self.subTest(kind=kind, opened=opened):
                h = agent(self, timing=self.timing(), auto_reply_full=False)
                h.http.start_doubts = [("assistant_in_doubt", opened)]
                row = {"id": "message", "chat_id": "chat_example_team", "text": "请代答", "position": 0}
                if kind == "doc":
                    m = SimpleNamespace(id="comment", doc_url="https://example.org/doc", doc_title="例",
                                        text="请代答", comment_id="c")
                    run = h.app.agent._doc_run(m, "doc:example", "同事", time.time())
                else:
                    run = dict(h.app.agent._new_run(row, "请代答", time.time()), kind=kind)
                h.app.store.run_put(run)
                h.app.agent._start(run, row)
                self.assertEqual(h.app.store.run_get(run["id"])["state"], "failed")
                self.assertEqual(len(h.http.starts()), 1)
                self.assertTrue(list_lookups(h))
                if opened:
                    self.assertTrue(h.http.sessions["sess-1"].get("interrupted"))
                self.assertFalse(h.sent())

    def test_topic_followup_waits_then_continues_in_recovered_session(self):
        h = agent(self, timing=self.timing())
        h.http.probe_status = 503
        h.http.start_doubts = [("assistant_in_doubt", True)]
        first = ask(h, "/agent 话题里的首条")
        self.started(h)
        self.wait_until(lambda: run_of(h, first).get("start_doubt", {}).get("at"), timeout=1.5, what="doubt")
        second = follow_up(h, first, "/agent 问助手 接着说")
        run_of(h, second)
        time.sleep(0.08 * unit())
        self.assertEqual(len(h.http.starts()), 1)
        h.http.probe_status = 200
        run = self.running(h, second)
        self.assertEqual(run["session_id"], "sess-1")
        self.assertEqual(len(h.http.starts()), 1)
        self.assertEqual(len(h.http.messages_to("mac-example", "sess-1")), 1)


class TimedOutTest(unittest.TestCase):
    """Only a request that got no answer in its time (or was not made: the reconciliation's own time gone) is timed_out.
    The start reconciliation keeps a clear result through such a step at its deadline, and through nothing else."""

    def test_only_no_answer_in_time_is_timed_out(self):
        import http.server
        import socket

        from openmate_core.hub import HubAPI

        class H(http.server.BaseHTTPRequestHandler):
            def log_message(self, *a):
                pass

            def do_GET(self):
                if self.path.startswith("/slow"):
                    time.sleep(1.0)
                status, body = {"/busy": (503, b'{"code":"assistant_offline"}'), "/cut": (200, b'{"sessions":'),
                                "/text": (200, b"not json"), "/api/v1/sessions": (200, b'{"sessions":{}}')}.get(
                    self.path.split("?")[0], (200, b"{}"))
                self.send_response(status)
                self.send_header("Content-Length", "100" if self.path == "/cut" else str(len(body)))
                self.end_headers()
                self.wfile.write(body)

        srv = http.server.ThreadingHTTPServer(("127.0.0.1", 0), H)
        threading.Thread(target=srv.serve_forever, daemon=True).start()
        self.addCleanup(srv.server_close)
        self.addCleanup(srv.shutdown)
        hub = HubAPI("http://127.0.0.1:%d" % srv.server_address[1], "t")

        def error(call):
            with self.assertRaises(HubError) as e:
                call()
            return e.exception

        self.assertTrue(error(lambda: hub.request("GET", "/slow", timeout=0.2)).timed_out, "no answer in time")
        self.assertTrue(error(lambda: AgentRunner._lookup_timeout(time.monotonic() - 0.001)).timed_out, "time gone")
        sock = socket.socket()
        sock.bind(("127.0.0.1", 0))
        port = sock.getsockname()[1]
        sock.close()  # nothing listens there
        for what, call in (("an error status", lambda: hub.request("GET", "/busy", timeout=2)),
                           ("a cut-off answer", lambda: hub.request("GET", "/cut", timeout=2)),
                           ("an answer that is not JSON", lambda: hub.request("GET", "/text", timeout=2)),
                           ("a list that is not a list", lambda: hub.start_candidates(2)),
                           ("refused", lambda: HubAPI("http://127.0.0.1:%d" % port, "t").assistant_probe(2))):
            with self.subTest(what):
                self.assertFalse(error(call).timed_out)


class SendNetworkTest(unittest.TestCase):
    def test_unknown_continuation_observes_delivery_and_relays_answer(self):
        h = agent(self, timing=timing())
        first = ask(h, "/agent 开会话")
        resolve(h, first)
        h.http.send_outcomes = [(502, "internal", "unknown", True)]
        second = follow_up(h, first, "/agent 问助手 再问一下")
        resolve(h, second, text="续聊答案")
        self.assertEqual(len(h.http.messages_to("mac-example", "sess-1")), 1)

    def test_unknown_or_later_continuation_times_out_without_resending(self):
        for outcome in ((502, "internal", "unknown", False), (504, "timeout", "", False),
                        (202, "", "later", False)):
            with self.subTest(outcome=outcome):
                h = agent(self, timing=timing())
                first = ask(h, "/agent 开会话")
                resolve(h, first)
                h.http.send_outcomes = [outcome]
                second = follow_up(h, first, "/agent 问助手 再问一下")
                run = run_of(h, second)
                wait_until(lambda: not h.http.send_outcomes, what="hub answered the send")
                h.http.add("sess-1", "user", "tool_result", '"%s"' % run["id"],
                           client_msg_id="openmate-" + run["id"])
                h.http.add("sess-1", "user", "text", '"%s.2"' % run["id"])
                self.assertIn("可能稍后送达", settle(h, second, "failed")["error"])
                self.assertEqual(len(h.http.messages_to("mac-example", "sess-1")), 1)

    def test_unknown_forward_does_not_resend_when_seen(self):
        h, first, _, sid = dispatched(self, timing=timing())
        h.http.send_outcomes = [(502, "internal", "unknown", True)]
        forwarded(self, h, first, sid)
        self.assertEqual(len(h.http.messages_to("mac-agent", "agent-1")), 1)

    def test_unknown_or_later_forward_times_out_without_fallback(self):
        for outcome in ((502, "internal", "unknown", False), (202, "", "later", False)):
            with self.subTest(outcome=outcome):
                h, first, _, sid = dispatched(self, timing=timing())
                h.http.send_outcomes = [outcome]
                second = follow_up(h, first, "/agent 转交给任务")
                self.assertIn("可能稍后送达", settle(h, second, "failed")["error"])
                self.assertEqual(len(h.http.messages_to("mac-agent", "agent-1")), 1)
                self.assertFalse(h.http.messages_to("mac-example", sid))

    def test_only_marked_send_401_is_retried(self):
        h = agent(self, timing=timing())
        first = ask(h, "/agent 开会话")
        resolve(h, first)
        h.http.send_auth = [True]
        second = follow_up(h, first, "/agent 问助手 重试令牌")
        run = running(h, second)
        self.assertEqual(len(h.http.messages_to("mac-example", "sess-1")), 2)
        self.assertEqual({p["body"]["client_msg_id"] for p in h.http.messages_to("mac-example", "sess-1")},
                         {run["client_msg_id"]})
        h.http.send_auth = [False]
        third = follow_up(h, first, "/agent 问助手 普通 401")
        self.assertIn("令牌无效", settle(h, third, "failed")["error"])
        self.assertEqual(len(h.http.messages_to("mac-example", "sess-1")), 3)
