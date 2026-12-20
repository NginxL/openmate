"""A follow-up (in the topic, or quoting) to an /agent request whose conversation is over marks that Persona
conversation unread again (Platform.agent_unread_promote, Feishu: POST /api/v1/sessions/{mid}/{sid}/unread-promote
with {"promoted": true}), at best: a refusal (403, 404, 405, 501) is left be and the follow-up goes on as ever."""

try:  # first: every temporary directory of this run in one, removed at its end
    import _runtmp  # noqa: F401
except ImportError:  # (started by its path from elsewhere: its directory is not on the path)
    pass
import time
import unittest

from harness import wait_until
from test_agent import agent, ask, replies, running, started


def promotes(h, sid=None):
    return [r for r in h.http.posts("/unread-promote") if sid is None or ("/%s/unread-promote" % sid) in r["path"]]


class UnreadPromoteTest(unittest.TestCase):
    def answered(self, h, text="/agent 第一个问题"):
        first = ask(h, text)
        sid = running(h, first)["session_id"]
        h.http.add(sid, "assistant", "text", "第一个回答")
        h.http.end_turn(sid)
        wait_until(lambda: replies(h), what="first answer")
        return first, sid

    def test_a_follow_up_in_the_topic_marks_it_unread_again(self):
        h = agent(self)
        first, sid = self.answered(h)
        second = ask(h, "/agent 接着问", root_id=first.id)
        wait_until(lambda: promotes(h, sid), what="unread-promote")
        self.assertEqual(promotes(h, sid)[0]["body"], {"promoted": True})
        self.assertIn("/api/v1/sessions/mac-example/%s/unread-promote" % sid, promotes(h, sid)[0]["path"])
        running(h, second)

    def test_quoting_its_answer_does_too(self):
        h = agent(self)
        first, sid = self.answered(h)
        answer = replies(h)[0]
        ask(h, "/agent 这个答案再展开说说", parent_id=answer["id"])
        wait_until(lambda: promotes(h, sid), what="unread-promote")

    def test_a_refusal_is_left_be_and_the_follow_up_goes_on(self):
        for status in (403, 404, 405, 501):
            with self.subTest(status=status):
                h = agent(self)
                first, sid = self.answered(h)
                h.http.promote_status = status
                second = ask(h, "/agent 接着问", root_id=first.id)
                running(h, second)
                wait_until(lambda: promotes(h, sid), what="asked once")
                self.assertFalse(any("unread" in s["text"] or "未读" in s["text"] for s in h.sent()))

    def test_a_run_still_at_work_or_a_new_request_is_not_promoted(self):
        h = agent(self)
        first = ask(h, "/agent 还在做")
        running(h, first)
        ask(h, "/agent 追问", root_id=first.id)
        ask(h, "/agent 一个新问题")
        started(h, 2)
        time.sleep(0.4)
        self.assertEqual(promotes(h), [])

    def test_wechat_does_not(self):
        from test_wechat_platform import wechat

        h = wechat(self)
        first = ask(h, "/agent 第一个问题")
        sid = running(h, first)["session_id"]
        h.http.add(sid, "assistant", "text", "第一个回答")
        h.http.end_turn(sid)
        wait_until(lambda: any("第一个回答" in s["text"] for s in h.sent()), what="first answer")
        ask(h, "/agent 接着问", parent_id=first.id)
        time.sleep(0.5)
        self.assertEqual(promotes(h), [])


if __name__ == "__main__":
    unittest.main()
