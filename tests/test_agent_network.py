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

from harness import HubSideError, fast, openmate_feishu, wait_until
from openmate_core.agent import AgentRunner
from openmate_core.app import ConnectorApp
from openmate_core.hub import HubError
from openmate_core.store import Store
from test_agent import agent, ask, replies, run_of, running, started
from test_agent_forward import FORWARDED, dispatched, follow_up, forwarded


def timing(scale=1.0, **overrides):
    options = dict(agent_hub_wait=0.8, agent_hub_probe=0.035, agent_doubt_age=0.24, agent_doubt_stable=0.12,
                   agent_doubt_lookup=0.10, agent_doubt_cleanup=0.9, agent_send_wait=0.4)
    options.update(overrides)
    # The same tests run against origin/main, whose Timing doesn't have these fields yet.
    available = {f.name for f in fields(fast())}
    return fast(**{k: v * scale for k, v in options.items() if k in available})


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
    milliseconds. Each timing's relation to the others stays as it is."""
    stop, late = threading.Event(), 0.0
    for _ in range(12):
        began = time.monotonic()
        stop.wait(0.035)
        late = max(late, time.monotonic() - began - 0.035)
    factor = max(2.0, 2 * (late + 0.005) / 0.035)
    if factor > 2:
        print("test_agent_network: timed waits wake up to %.0f ms late here; StartNetworkTest's timings x%.1f"
              % (late * 1000, factor), file=sys.stderr)
    return factor


def settle(h, msg, state):
    def matches():
        run = run_of(h, msg)
        return run if run["state"] == state else None
    try:
        run = wait_until(matches, timeout=2.5 * unit(), what=state)
        if state == "failed" and run.get("error"):
            wait_until(lambda: any(run["error"] in sent["text"] for sent in replies(h)), what="failure notice")
        return run
    except AssertionError as e:
        run = run_of(h, msg)
        raise AssertionError("wanted %s, got %s (ours_seen=%s, error=%s)" %
                             (state, run["state"], run.get("ours_seen"), run.get("error"))) from e


def resolve(h, msg, sid="sess-1", text="对账后的回答"):
    run = running(h, msg)
    assert run["session_id"] == sid, run
    h.http.add(sid, "assistant", "text", text)
    h.http.end_turn(sid)
    wait_until(lambda: any(x["text"].startswith(text) for x in replies(h)), what=text)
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
    @staticmethod
    def timing(**overrides):
        return timing(unit(), **overrides)

    def test_in_doubt_adopts_reporter_and_delivers_answer(self):
        h = agent(self, timing=self.timing())
        h.http.list_sessions = False
        h.http.start_doubts = [("assistant_in_doubt", True)]
        msg = ask(h, "/agent 这一单的状态")
        run = resolve(h, msg)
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
                started(h)
                wait_until(lambda: h.http.sessions, what="session created")
                h.http.sessions["sess-1"]["hidden"] = True
                h.http.probe_status = 200
                resolve(h, msg)
                self.assertEqual(len(h.http.starts()), 1)
                self.assertTrue(list_lookups(h))
                self.assertTrue(all("cursor" not in p["query"] for p in list_lookups(h)))

    def test_clear_lookups_reopen_once_even_after_original_wait(self):
        h = agent(self, timing=self.timing(agent_hub_wait=0.38, agent_doubt_age=0.22))
        h.http.lost_starts = 1000
        msg = ask(h, "/agent 等回执")
        first = started(h)
        # Hide the first conversation from the hub permanently to exercise two negative snapshots after the POST deadline.
        wait_until(lambda: h.http.sessions, what="hub received first start")
        with h.http.lock:
            h.http.sessions.clear()
        wait_until(lambda: list_lookups(h), what="POST deadline led to lookup")
        h.http.lost_starts = 0
        run = resolve(h, msg, "sess-2")
        ops = {r["op"] for r in h.http.starts()}
        self.assertEqual(len(ops), 2)
        self.assertEqual(run["ref"], run["id"] + ".2")
        self.assertNotEqual(run["start_op"], first["op"])
        self.assertGreaterEqual(len(list_lookups(h)), 2)

    def test_second_lookup_discovers_the_original(self):
        h = agent(self, timing=self.timing(agent_doubt_lookup=0.18))
        h.http.start_doubts = [("assistant_in_doubt", False)]
        msg = ask(h, "/agent 会话晚一点登记")
        post = started(h)
        wait_until(lambda: h.http.session_pages, what="first snapshot built")
        self.assertEqual(h.http.session_pages[0], [])
        h.http.add_conversation(post["body"])
        resolve(h, msg)
        self.assertEqual(h.http.session_pages[1], ["sess-1"])
        self.assertEqual(len(h.http.starts()), 1)

    def test_first_item_pending_disqualifies_negative_lookups(self):
        h = agent(self, timing=self.timing())
        h.http.hide_first_item = True
        h.http.start_doubts = [("assistant_in_doubt", True)]
        msg = ask(h, "/agent 会话已有，首条未到")
        self.assertIn("还没法确认", settle(h, msg, "failed")["error"])
        self.assertGreaterEqual(len(list_lookups(h)), 2)
        self.assertEqual(len(h.http.starts()), 1)

    def test_health_without_bus_never_counts_as_clear(self):
        h = agent(self, timing=self.timing())
        h.http.probe_status = 503
        h.http.start_doubts = [("assistant_in_doubt", False)]
        msg = ask(h, "/agent bus 掉线")
        self.assertIn("还没法确认", settle(h, msg, "failed")["error"])
        self.assertTrue(any(r["path"] == "/api/v1/health" for r in h.http.requests))
        self.assertTrue(any(r["path"] == "/api/v1/assistant" for r in h.http.requests))
        self.assertEqual(list_lookups(h), [])
        self.assertEqual(len(h.http.starts()), 1)

    def test_stability_gate_prevents_reopen(self):
        h = agent(self, timing=self.timing(agent_doubt_stable=3))
        h.http.start_doubts = [("assistant_in_doubt", False)]
        msg = ask(h, "/agent bus 刚通")
        self.assertIn("还没法确认", settle(h, msg, "failed")["error"])
        self.assertGreaterEqual(len(list_lookups(h)), 2)
        self.assertEqual(len(h.http.starts()), 1)

    def test_truncated_first_page_cannot_establish_absence(self):
        h = agent(self, timing=self.timing())
        h.http.start_doubts = [("assistant_in_doubt", False)]
        h.http.list_more = True
        h.http.add_conversation({"prompt": "无关的首条消息"})
        msg = ask(h, "/agent snapshot 装不下")
        self.assertIn("还没法确认", settle(h, msg, "failed")["error"])
        self.assertTrue(all("cursor" not in p["query"] for p in list_lookups(h)))
        self.assertEqual(len(h.http.starts()), 1)

    def test_ignores_tool_result_and_later_user_text(self):
        h = agent(self, timing=self.timing())
        h.http.list_reporters = False
        h.http.probe_status = 503
        h.http.start_doubts = [("assistant_in_doubt", False)]
        msg = ask(h, "/agent 不认后面的引用")
        first = started(h)
        ref = run_of(h, msg)["id"]
        h.http.add_conversation(first["body"], "real")
        other = h.http.add_conversation({"prompt": "另一个请求"})
        h.http.add(other, "user", "tool_result", 'request 填 "%s"' % ref)
        h.http.add(other, "user", "text", 'request 填 "%s"' % ref)
        h.http.probe_status = 200
        resolve(h, msg, "real")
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
        run = resolve(h, msg)
        self.assertTrue(started(h)["body"]["images"])
        self.assertGreater(len(run["start_prompt"]), len(h.http.sessions["sess-1"]["items"][0]["text"]))

    def test_reopened_op_rejects_old_reply_and_stops_late_original(self):
        h = agent(self, timing=self.timing())
        h.http.start_doubts = [("assistant_in_doubt", False)]
        msg = ask(h, "/agent 原请求后来才到")
        original = started(h)
        run = running(h, msg)
        self.assertNotEqual(started(h, 2)["op"], original["op"])
        self.assertIn('request 填 "%s.2"' % run["id"], started(h, 2)["body"]["prompt"])
        with self.assertRaisesRegex(HubSideError, "另一个会话"):
            h.tool("agent_reply", request=run["id"], text="旧回答")
        old = h.http.add_conversation(original["body"])
        wait_until(lambda: h.http.sessions[old]["stopped"], what="late original stopped")
        h.tool("agent_reply", request=run["ref"], text="重开的回答")
        self.assertEqual(len(replies(h)), 1)

    def run_second_doubt(self, *, last_lookup_delay=0.0, last_probe_delay=0.0, early_wake=0.0, cut="", lookup=1):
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

        def advance(seconds):
            nonlocal elapsed
            if start.call_count == 2 and elapsed + seconds == 7 and not woke:  # the second pass's deadline (2 + 5)
                woke.append(seconds)
                seconds -= early_wake
            elapsed += seconds
            return False

        # The second pass starts at t=2 and has enough clear probes by t=4. Delay its last lookup
        # past one probe interval, or make its last healthy probe arrive >2 intervals after the previous one.
        # Or wake its last wait early_wake short of its deadline, and let what then runs use all the time left, as a
        # real request would: the probe times out (cut="probe"), or answers just in time and leaves the lookup none
        # (cut="lookup"), or the lookup, due then too (lookup=0.9), gets an answer at the deadline: a first page that
        # does not cover the window (cut="truncated").
        def probe(timeout):
            if start.call_count == 2 and timeout == 2:
                advance(last_probe_delay)
            if start.call_count == 2 and timeout < 0.01 and cut in ("probe", "lookup"):
                advance(timeout)
                if cut == "probe":
                    raise HubError(0, "timed out")

        def candidates(timeout):
            if start.call_count == 2 and timeout == 1:
                advance(last_lookup_delay)
            if start.call_count == 2 and timeout < 0.01 and cut == "truncated":
                advance(timeout)
                return {"sessions": [], "has_more": True}
            return {"sessions": []}

        app.hub = SimpleNamespace(health=Mock(), start_conversation=start, assistant_probe=probe,
                                  reporters=Mock(return_value=[]), start_candidates=candidates)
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
        return run["error"]

    def test_second_doubt_cannot_reopen(self):
        self.assertIn("没找到", self.run_second_doubt())

    def test_second_doubt_with_a_slow_last_lookup_is_uncertain(self):
        self.assertEqual(self.run_second_doubt(last_lookup_delay=1.25),
                         "网络中断，还没法确认 Persona 有没有为这条请求开会话。")

    def test_second_doubt_with_a_late_probe_is_uncertain(self):
        self.assertEqual(self.run_second_doubt(last_probe_delay=1.5),
                         "网络中断，还没法确认 Persona 有没有为这条请求开会话。")

    def test_second_doubt_keeps_its_clear_result_when_the_window_cuts_the_last_probe(self):
        self.assertIn("没找到", self.run_second_doubt(early_wake=0.001, cut="probe"))

    def test_second_doubt_keeps_its_clear_result_when_the_window_cuts_the_last_lookup(self):
        self.assertIn("没找到", self.run_second_doubt(early_wake=0.001, cut="lookup"))

    def test_second_doubt_with_a_truncated_view_at_the_deadline_is_uncertain(self):
        self.assertEqual(self.run_second_doubt(early_wake=0.001, cut="truncated", lookup=0.9),
                         "网络中断，还没法确认 Persona 有没有为这条请求开会话。")

    def test_only_marked_start_401_is_retried(self):
        h = agent(self, timing=self.timing())
        h.http.start_auth = [True]
        msg = ask(h, "/agent hub 拒绝令牌")
        run = running(h, msg)
        self.assertEqual(len(h.http.starts()), 2)
        self.assertEqual({p["op"] for p in h.http.starts()}, {run["start_op"]})
        h.http.start_auth = [False]
        msg2 = ask(h, "/agent 普通 401")
        self.assertIn("令牌无效", settle(h, msg2, "failed")["error"])
        self.assertEqual(len(h.http.starts()), 3)

    def test_same_op_survives_three_relay_eofs(self):
        h = agent(self, timing=self.timing())
        h.http.lost_starts = 3
        msg = ask(h, "/agent 回包丢三次")
        run = resolve(h, msg)
        self.assertEqual(len(h.http.starts()), 4)
        self.assertEqual({p["op"] for p in h.http.starts()}, {run["start_op"]})

    def test_pending_at_deadline_adopts_the_session(self):
        h = agent(self, timing=self.timing(agent_hub_wait=0.28))
        h.http.start_pending = 1000
        msg = ask(h, "/agent 期限到还在 pending")
        run = resolve(h, msg)
        self.assertTrue(list_lookups(h))
        self.assertEqual({p["op"] for p in h.http.starts()}, {run["start_op"]})

    def test_restart_resumes_lookup_without_posting_old_op(self):
        h = agent(self, timing=self.timing())
        h.http.probe_status = 503
        h.http.start_doubts = [("assistant_in_doubt", True)]
        msg = ask(h, "/agent 对账时重启")
        first = wait_until(lambda: run_of(h, msg).get("start_doubt", {}).get("at"), timeout=1.5 * unit(),
                           what="persisted doubt")
        h2 = h.restart()
        h2.wait_ok()
        h.http.probe_status = 200
        run = resolve(h2, msg)
        self.assertGreaterEqual(first, run["start_doubt"]["first_sent"])
        self.assertEqual(len(h.http.starts()), 1)

    def test_overnight_resume_adopts_or_reports_absence_without_reopening(self):
        for opened in (True, False):
            with self.subTest(opened=opened):
                h = agent(self, timing=self.timing())
                h.http.probe_status = 503
                h.http.start_doubts = [("assistant_in_doubt", opened)]
                msg = ask(h, "/agent 隔夜恢复")
                started(h)
                rid = run_of(h, msg)["id"]
                wait_until(lambda: run_of(h, msg).get("start_doubt", {}).get("at"), timeout=1.5 * unit(), what="doubt")
                h.app.store._tx(lambda db: db.execute("UPDATE runs SET created = ? WHERE id = ?",
                                                      (time.time() - 86400, rid)))
                cur = run_of(h, msg)
                cur["start_doubt"]["at"] -= 86400
                h.app.store.run_put(cur)
                h2 = h.restart()
                h2.wait_ok()
                h.http.probe_status = 200
                if opened:
                    self.assertEqual(resolve(h2, msg)["session_id"], "sess-1")
                else:
                    self.assertIn("没找到", settle(h2, msg, "failed")["error"])
                self.assertEqual(len(h.http.starts()), 1)

    def test_stop_during_lookup_stops_late_session(self):
        h = agent(self, timing=self.timing())
        h.http.probe_status = 503
        h.http.start_doubts = [("assistant_in_doubt", False)]
        msg = ask(h, "/agent 一会停掉")
        first = started(h)
        wait_until(lambda: run_of(h, msg).get("start_doubt", {}).get("at"), timeout=1.5 * unit(), what="doubt")
        ask(h, "/stop", root_id=msg.id, parent_id=msg.id, placement="thread")
        settle(h, msg, "stopped")
        sid = h.http.add_conversation(first["body"])
        h.http.probe_status = 200
        wait_until(lambda: h.http.sessions[sid]["stopped"], what="late original stopped")

    def test_wiped_run_stops_late_session_without_chat_message(self):
        h = agent(self, timing=self.timing())
        h.http.probe_status = 503
        h.http.start_doubts = [("assistant_in_doubt", False)]
        msg = ask(h, "/agent 换账号以后要停")
        first = started(h)
        wait_until(lambda: run_of(h, msg).get("start_doubt", {}).get("at"), timeout=1.5 * unit(), what="doubt")
        h.app.store.wipe_account_data()
        sid = h.http.add_conversation(first["body"])
        h.http.probe_status = 200
        wait_until(lambda: h.http.sessions[sid]["stopped"], what="late original stopped")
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
        started(h)
        wait_until(lambda: run_of(h, first).get("start_doubt", {}).get("at"), timeout=1.5 * unit(), what="doubt")
        second = follow_up(h, first, "/agent 问助手 接着说")
        run_of(h, second)
        time.sleep(0.08 * unit())
        self.assertEqual(len(h.http.starts()), 1)
        h.http.probe_status = 200
        run = running(h, second)
        self.assertEqual(run["session_id"], "sess-1")
        self.assertEqual(len(h.http.starts()), 1)
        self.assertEqual(len(h.http.messages_to("mac-example", "sess-1")), 1)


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
