"""Right after a restart the saved sign-in takes a moment to be taken again, and until then nothing can be sent (both
adapters refuse it before it leaves). What the program finds out in that moment, an answer that came while it was away,
a request that failed or ran out of time, waits for the sign-in instead of being decided, refused and never said."""

try:  # first: every temporary directory of this run in one, removed at its end
    import _runtmp  # noqa: F401
except ImportError:  # (started by its path from elsewhere: its directory is not on the path)
    pass
import threading
import time
import unittest
from unittest.mock import patch

from harness import HubSideError, fast, wait_until
from openmate_core import agent as agent_module
from openmate_core.backend import BackendError, CredentialsExpired, SendRejected
from openmate_core.fixture import FixtureBackend
from openmate_core.store import Store
from test_agent import agent, ask, run_of, running
from test_agent_forward import FORWARDED, dispatched, forwarded
from test_wechat_platform import wechat

GROUP = "chat_example_team"


class Slow(FixtureBackend):
    """As the real adapters are: no session before restore gave one, and a send without one is refused before anything
    leaves (Feishu: 还没有登录; WeChat: AgentWechat 的微信号还没确认). The test says when, and how, the restore ends."""

    def __init__(self, world, test):
        super().__init__(world)
        self.go, self.error, self.tried, self.recalled = threading.Event(), None, 0, False
        test.addCleanup(self.go.set)

    def restore(self, credentials):
        self.go.wait(10)
        if self.error is not None:
            raise self.error
        return super().restore(credentials)

    def send(self, *a, **kw):
        self.tried += 1
        if self.signed_in is None:
            raise SendRejected("还没有登录")
        return super().send(*a, **kw)

    def message_gone(self, chat_id, message_id):
        return self.recalled if self.signed_in is not None else None


class Cases:
    """The same on both platforms (make: test_agent.agent, test_wechat_platform.wechat)."""

    def restarted(self, h, before=lambda b: None, **kw):
        """The next run on the same data, its sign-in not back yet: (it, its backend)."""
        box = []

        def factory(cfg, data_dir):
            b = Slow(h.world, self)
            if h.platform.name != "飞书":
                b.can_mention = b.topic_groups = False
            before(b)
            box.append(b)
            return b

        h2 = h.restart(platform=h.platform, backend_factory=factory, **kw)
        return h2, box[0] if box else None

    def put(self, h, run):
        store = Store(h.app.store.path)
        store.run_put(run)
        store.close()

    def said(self, h, text):
        return [s for s in h.sent() if text in s["text"]]

    def once(self, h, text):
        wait_until(lambda: self.said(h, text), what="said once the sign-in is back")
        time.sleep(0.3)
        self.assertEqual(len(self.said(h, text)), 1)

    def answered_meanwhile(self, h):
        """A request whose answer came with nobody there to post it."""
        asked = ask(h, "/agent 查一下发布时间")
        sid = running(h, asked)["session_id"]
        h.close()
        h.http.add(sid, "assistant", "text", "周四上午")
        h.http.end_turn(sid)
        return asked

    def test_the_answer_that_came_while_it_was_away(self):
        h = self.make()
        asked = self.answered_meanwhile(h)
        h2, b = self.restarted(h)
        time.sleep(0.5)  # many polls
        self.assertEqual((run_of(h2, asked)["state"], b.tried), ("running", 0))  # not decided, not tried
        b.go.set()
        self.once(h2, "周四上午")
        run = wait_until(lambda: (lambda r: r if r["fallback"] == "sent" else None)(run_of(h2, asked)), what="kept")
        self.assertEqual((run["state"], b.tried), ("done", 1))

    def test_stopped_again_before_the_sign_in_is_back(self):
        h = self.make()
        asked = self.answered_meanwhile(h)
        h2, _ = self.restarted(h)
        time.sleep(0.2)
        began = time.monotonic()
        h2.close()
        self.assertLess(time.monotonic() - began, 3.0)  # the hub waits 5 s, then kills it
        h3, b = self.restarted(h2)
        self.assertEqual(run_of(h3, asked)["state"], "running")
        b.go.set()
        self.once(h3, "周四上午")

    def test_an_outcome_nobody_knows_is_never_sent_again(self):
        h = self.make()
        asked = self.answered_meanwhile(h)
        h2, b = self.restarted(h)
        h.world.send_fail_always = "uncertain"
        b.go.set()
        wait_until(lambda: run_of(h2, asked)["fallback"] == "failed", what="tried")
        h.world.send_fail_always = None
        time.sleep(0.3)
        self.assertEqual((b.tried, h2.sent()), (1, []))
        self.assertEqual(h2.app.store.send_get("agent:%s:fallback" % run_of(h2, asked)["id"])["state"], "uncertain")
        h3, b = self.restarted(h2)
        b.go.set()
        h3.wait_ok()
        time.sleep(0.3)
        self.assertEqual((b.tried, h3.sent()), (0, []))

    def test_a_request_recalled_meanwhile_stays_unanswered(self):
        h = self.make()
        asked = self.answered_meanwhile(h)
        h2, b = self.restarted(h, lambda b: setattr(b, "recalled", True))
        b.go.set()
        wait_until(lambda: run_of(h2, asked)["state"] == "stopped", what="the recall found")
        time.sleep(0.2)
        self.assertEqual((b.tried, h2.sent()), (0, []))

    def test_a_sign_in_gone_for_good_holds_nothing_up(self):
        h = self.make()
        asked = self.answered_meanwhile(h)
        h2, b = self.restarted(h, lambda b: setattr(b, "error", CredentialsExpired()))
        b.go.set()
        wait_until(lambda: run_of(h2, asked)["state"] == "done", what="ended, as before")
        self.assertEqual(h2.sent(), [])

    def test_a_service_away_for_long_is_waited_for_at_most_as_long_as_an_answer(self):
        h = self.make()
        asked = self.answered_meanwhile(h)
        h2, b = self.restarted(h, lambda b: setattr(b, "error", BackendError("连不上", "unreachable")),
                               timing=fast(agent_timeout=1.0))
        b.go.set()
        time.sleep(0.4)
        self.assertEqual(run_of(h2, asked)["state"], "running")
        wait_until(lambda: run_of(h2, asked)["state"] == "timeout", what="ended, as before")

    def test_out_of_time_while_it_was_away(self):
        h = self.make()
        asked = ask(h, "/agent 查一下发布时间")
        running(h, asked)
        h.close()
        time.sleep(0.6)
        h2, b = self.restarted(h, timing=fast(agent_timeout=0.5))
        time.sleep(0.3)
        b.go.set()
        self.once(h2, "不再等待")
        self.assertEqual(run_of(h2, asked)["state"], "timeout")

    def test_a_start_nobody_knows_about_is_told(self):
        h = self.make()
        asked = ask(h, "/agent 查一下发布时间")
        run = running(h, asked)
        h.close()
        cut = {k: v for k, v in run.items() if not k.startswith("start_")}  # as before anything was asked
        cut.update(state="starting", machine_id="", session_id="")
        self.put(h, cut)
        h2, b = self.restarted(h)
        time.sleep(0.3)
        self.assertEqual(b.tried, 0)
        h2, b = self.restarted(h2)  # stopped again before it was back: still to be told
        b.go.set()
        self.once(h2, "扩展重启了")
        self.assertEqual(run_of(h2, asked)["error"], "restart")

    def test_a_start_that_fails_after_the_restart_is_told(self):
        h = self.make()
        asked = ask(h, "/agent 查一下发布时间")
        run = running(h, asked)
        h.close()
        cut = dict(run, state="starting", machine_id="", session_id="")  # cut off before the hub was asked
        cut.pop("start_doubt")
        self.put(h, cut)
        h.http.ops.clear()
        h.http.start_script = [(400, {"error": "这台电脑开不了"})] * 2
        h2, b = self.restarted(h)
        time.sleep(0.3)
        self.assertEqual(b.tried, 0)
        h2, b = self.restarted(h2)  # stopped again before it was back: still to be told
        b.go.set()
        self.once(h2, "没能启动 Agent")
        self.assertEqual(run_of(h2, asked)["state"], "failed")

    def test_a_saved_sign_in_that_could_not_be_read_is_left_to_the_next_start(self):
        h = self.make()
        asked = self.answered_meanwhile(h)
        h2, _ = self.restarted(h, initialize=False)
        h2.hub.secrets_fail = True
        h2.initialize()
        self.assertEqual(h2.app.creds, "error")
        time.sleep(0.3)
        self.assertEqual((run_of(h2, asked)["state"], h2.sent()), ("running", []))
        h2.hub.secrets_fail = False
        h3, b = self.restarted(h2)
        b.go.set()
        self.once(h3, "周四上午")

    def reply(self, h, run, **kw):
        out = []

        def call():
            try:
                out.append(h.tool("agent_reply", request=run["id"], text="周四上午", **kw))
            except HubSideError as e:
                out.append(e)

        th = threading.Thread(target=call, daemon=True)
        th.start()
        return out, th

    def test_a_reply_that_comes_first_waits_a_little(self):
        h = self.make()
        run = running(h, ask(h, "/agent 查一下发布时间"))
        h2, b = self.restarted(h)
        out, th = self.reply(h2, run)
        time.sleep(0.3)
        self.assertEqual((out, b.tried), ([], 0))
        b.go.set()
        th.join(5)
        self.assertIn("已回复", out[0])
        self.once(h2, "周四上午")

    def test_and_is_refused_in_time_when_the_sign_in_stays_away(self):
        h = self.make()
        asked = ask(h, "/agent 查一下发布时间")
        run = running(h, asked)
        h2, b = self.restarted(h)
        with patch.object(agent_module, "REPLY_SIGN_IN_WAIT", 0.2, create=True):
            out, th = self.reply(h2, run)
            th.join(5)
        self.assertIn("没有发出去", out[0].message)
        self.assertEqual(run_of(h2, asked)["reply_inflight"], 0)
        b.go.set()
        h2.wait_ok()
        self.assertIn("已回复", h2.tool("agent_reply", request=run["id"], text="周四上午"))  # it may be asked again
        self.once(h2, "周四上午")

    def test_an_automatic_reply_too(self):
        """It has no other way out than the tool."""
        h = self.make(auto_reply=True)
        h.app.store.autoreply_set(GROUP, True)
        asked = h.world.push(GROUP, "user_example_a", "@示例用户 上线时间定了吗？", at_me=True)
        run = running(h, asked)
        self.assertEqual(run["kind"], "auto")
        h2, b = self.restarted(h)
        out, th = self.reply(h2, run)
        time.sleep(0.3)
        self.assertEqual((out, b.tried), ([], 0))
        b.go.set()
        th.join(5)
        self.assertIn("已回复", out[0])
        self.once(h2, "周四上午")


class FeishuTest(Cases, unittest.TestCase):
    def make(self, **cfg):
        return agent(self, **cfg)

    def test_a_follow_up_handed_on_before_is_told(self):
        h, first, _, sid = dispatched(self)
        _, run = forwarded(self, h, first, sid)
        h.close()
        said = len(self.said(h, FORWARDED))
        # another one, an hour old: cut off between its handing on and the thread being told
        self.put(h, dict(run, id=run["id"][:-4] + "abcd", noted=False, created=time.time() - 3600))
        h2, b = self.restarted(h)
        time.sleep(0.3)
        self.assertEqual(b.tried, 0)
        b.go.set()
        wait_until(lambda: len(self.said(h2, FORWARDED)) == said + 1, what="told")
        time.sleep(0.3)
        self.assertEqual((len(self.said(h2, FORWARDED)), b.tried), (said + 1, 1))


class WeChatTest(Cases, unittest.TestCase):
    def make(self, **cfg):
        return wechat(self, **cfg)


if __name__ == "__main__":
    unittest.main()
