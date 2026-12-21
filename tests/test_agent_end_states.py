"""How an /agent request ends in the chat when nothing good came of it, and the commands that come first:

- a turn that said nothing, one stopped in Persona, one a follow-up took over: never a ✅ (the 🤔 goes);
- an earlier request's ❌ stays when a later one in its topic is answered;
- a follow-up sent while the conversation's turn is under way says so once (Feishu; WeChat as before);
- "/stop @自己" stops and "<the routes command> @自己" lists the routes: never an @自己 request of those words."""

try:  # first: every temporary directory of this run in one, removed at its end
    import _runtmp  # noqa: F401
except ImportError:  # (started by its path from elsewhere: its directory is not on the path)
    pass
import time
import unittest
from unittest.mock import patch

from harness import Harness, wait_until
from openmate_core import agent as core_agent
from openmate_core.agent import BUSY_NOTE
from test_agent import ask, run_of, running, started

TEAM = "chat_example_team"


def make(test, **cfg):
    config = {"agent": True}
    config.update(cfg)
    h = Harness(test, config=config)
    h.sign_in()
    wait_until(lambda: h.app._catchup_done.is_set(), what="catch-up")
    return h


def marks(h, msg):
    return [k for c, m, k in h.world.reactions if m == msg.id]


class EndsWithoutDoneTest(unittest.TestCase):
    def test_a_turn_that_said_nothing_puts_no_done(self):
        h = make(self)
        msg = ask(h, "/agent 看一下")
        run = running(h, msg)
        wait_until(lambda: marks(h, msg) == ["THINKING"], what="the 🤔")
        h.http.end_turn(run["session_id"])
        wait_until(lambda: h.app.store.run_get(run["id"])["state"] == "done", what="done")
        wait_until(lambda: h.app.store.run_get(run["id"]).get("ack_end"), what="ended")
        # (the end is written before the 🤔 is taken back: wait for that, not only for the end)
        wait_until(lambda: marks(h, msg) == [], what="the 🤔 taken back")
        self.assertEqual(h.app.store.run_get(run["id"])["ack_end"], "stopped", "stopped: no ✅ is put")

    def test_an_answer_still_puts_done(self):
        h = make(self)
        msg = ask(h, "/agent 看一下")
        run = running(h, msg)
        h.http.add(run["session_id"], "assistant", "text", "看完了，没问题")
        h.http.end_turn(run["session_id"])
        wait_until(lambda: marks(h, msg) == ["DONE"], what="✅")

    def test_stopped_in_persona_takes_the_thinking_away(self):
        h = make(self)
        msg = ask(h, "/agent 做个长任务")
        run = running(h, msg)
        wait_until(lambda: marks(h, msg) == ["THINKING"], what="the 🤔")
        h.http.add(run["session_id"], "assistant", "text", "做到一半")
        h.http.add(run["session_id"], "system", "notice", "已中断")
        h.http.end_turn(run["session_id"])
        wait_until(lambda: any("已在 Persona 里停止" in s["text"] for s in h.sent()), what="the notice")
        wait_until(lambda: marks(h, msg) == [], what="the 🤔 goes")
        time.sleep(0.2)
        self.assertEqual(marks(h, msg), [], "never a ✅")

    def test_a_request_a_follow_up_took_over_loses_its_thinking(self):
        h = make(self)
        first = ask(h, "/agent 第一个问题")
        running(h, first)
        wait_until(lambda: marks(h, first) == ["THINKING"], what="the first 🤔")
        second = ask(h, "/agent 再补一句", root_id=first.id)
        run2 = running(h, second)
        wait_until(lambda: marks(h, first) == [], what="the first's 🤔 goes")
        self.assertEqual(marks(h, second), ["THINKING"])
        h.http.add(run2["session_id"], "assistant", "text", "两个都答了")
        h.http.end_turn(run2["session_id"])
        wait_until(lambda: marks(h, second) == ["DONE"], what="✅ on the one that took over")
        self.assertEqual(marks(h, first), [], "no ✅ of its own")

    def test_an_earlier_failure_stays_when_a_later_one_is_answered(self):
        h = make(self)
        h.http.start_fail = 500
        first = ask(h, "/agent 第一个问题")
        wait_until(lambda: run_of(h, first)["state"] == "failed", timeout=10, what="failed")
        wait_until(lambda: marks(h, first) == ["CrossMark"], what="❌")
        h.http.start_fail = None
        second = ask(h, "/agent 再试一次", root_id=first.id)
        run2 = running(h, second)
        h.http.add(run2["session_id"], "assistant", "text", "这次好了")
        h.http.end_turn(run2["session_id"])
        wait_until(lambda: marks(h, second) == ["DONE"], what="✅ on the later one")
        self.assertEqual(marks(h, first), ["CrossMark"], "the earlier ❌ stays")


class BusyNoticeTest(unittest.TestCase):
    def setUp(self):
        patcher = patch.object(core_agent, "BUSY_NOTICE_AFTER", 0.3)
        patcher.start()
        self.addCleanup(patcher.stop)

    def notes(self, h):
        return [s for s in h.sent() if BUSY_NOTE in s["text"]]

    def test_a_follow_up_while_the_turn_is_under_way_says_so_once(self):
        h = make(self)
        first = ask(h, "/agent 第一个问题")
        run1 = running(h, first)
        second = ask(h, "/agent 再补一句", root_id=first.id)
        running(h, second)
        wait_until(lambda: self.notes(h), what="the notice")
        note = self.notes(h)[0]
        self.assertEqual(note["reply_to"], second.id)
        self.assertEqual(len(h.http.starts()), 1, "the same conversation")
        h.app.agent.on_message(h.app.store.message(TEAM, second.id))  # delivered again: said once
        time.sleep(0.3)
        self.assertEqual(len(self.notes(h)), 1)
        self.assertTrue(run1["session_id"])

    def test_a_follow_up_answered_soon_says_nothing_of_it(self):
        h = make(self)
        first = ask(h, "/agent 第一个问题")
        run1 = running(h, first)
        second = ask(h, "/agent 再补一句", root_id=first.id)
        run2 = running(h, second)
        h.http.add(run2["session_id"], "assistant", "text", "两个都答了")
        h.http.end_turn(run2["session_id"])
        wait_until(lambda: run_of(h, second)["state"] == "done", what="answered")
        time.sleep(0.6)
        self.assertEqual(self.notes(h), [])
        self.assertEqual(run1["session_id"], run2["session_id"])

    def test_a_follow_up_after_the_turn_ended_says_nothing_of_it(self):
        h = make(self)
        first = ask(h, "/agent 第一个问题")
        run1 = running(h, first)
        h.http.add(run1["session_id"], "assistant", "text", "第一个回答")
        h.http.end_turn(run1["session_id"])
        wait_until(lambda: run_of(h, first)["state"] == "done", what="done")
        second = ask(h, "/agent 接着问", root_id=first.id)
        running(h, second)
        time.sleep(0.4)
        self.assertEqual(self.notes(h), [])

    def test_wechat_says_nothing_of_it(self):
        from test_wechat_platform import wechat

        h = wechat(self)
        self.assertFalse(h.app.platform.agent_busy_notice)
        first = ask(h, "/agent 第一个问题")
        running(h, first)
        second = ask(h, "/agent 再补一句", root_id=first.id)
        running(h, second)
        time.sleep(0.4)
        self.assertEqual(self.notes(h), [])


class CommandsBeforeSelfAtTest(unittest.TestCase):
    def test_a_stop_with_the_user_s_own_at_after_it_stops(self):
        h = make(self)
        msg = ask(h, "/agent 慢慢做")
        run = running(h, msg)
        ask(h, "/stop @示例用户", root_id=msg.id, at_me=True)
        wait_until(lambda: h.app.store.run_get(run["id"])["state"] == "stopped", what="stopped")
        time.sleep(0.2)
        self.assertEqual(len(h.app.store.runs_in_chat(TEAM)), 1, "no request of those words")

    def test_the_routes_command_with_the_user_s_own_at_after_it_lists_them(self):
        h = make(self, agent_routes_command="/rt", agent_routes=["/d launcher=L2 conv=global"])
        m = ask(h, "/rt @示例用户", at_me=True)
        wait_until(lambda: any("当前路由" in s["text"] for s in h.sent()), what="the list")
        time.sleep(0.3)
        self.assertEqual(h.http.starts(), [], "no conversation")
        self.assertEqual([r for r in h.app.store.runs_in_chat(TEAM) if r["request_id"] == m.id], [])

    def test_words_with_the_user_s_own_at_after_them_are_still_a_request(self):
        h = make(self)
        m = ask(h, "帮我看下 @示例用户", at_me=True)
        start = started(h)
        self.assertIn("帮我看下", str(start))
        self.assertEqual(run_of(h, m)["request_text"], "帮我看下 @示例用户", "as before")

    def test_an_at_of_someone_else_after_a_stop_is_no_stop(self):
        h = make(self)
        msg = ask(h, "/agent 慢慢做")
        run = running(h, msg)
        ask(h, "/stop @示例同事甲", root_id=msg.id)
        time.sleep(0.4)
        self.assertEqual(h.app.store.run_get(run["id"])["state"], "running")


if __name__ == "__main__":
    unittest.main()
