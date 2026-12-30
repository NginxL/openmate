"""An answer the Agent posts for a 「！」, an @自己 or a 自动代答 goes out formatted where the backend can_format, as the
send tools' messages do; a format that is refused never costs the answer."""

try:  # first: every temporary directory of this run in one, removed at its end
    import _runtmp  # noqa: F401
except ImportError:  # (started by its path from elsewhere: its directory is not on the path)
    pass
import time
import unittest
from unittest.mock import patch

from harness import wait_until
from openmate_core.agent import LAYOUT_WORDS
from openmate_core.backend import SendRejected

import test_autoreply as auto
from test_agent import agent, ask, running

ANSWER = "核过了，两处要改。\n\n**一、配置**\n1. `mode` 要小写\n   - 见 [文档](https://example.com/d)\n2. 缺 `enabled`"


class FormattedAnswerTest(unittest.TestCase):
    def test_an_answer_goes_formatted_and_plain_words_stay_plain(self):
        h = agent(self, agent_reply_suffix="")
        for text, rich in ((ANSWER, True), ("周五前上线。", False)):
            run = running(h, ask(h, "/agent 看下配置 %s" % rich))
            h.tool("agent_reply", request=run["id"], text=text)
            sent = h.sent()[-1]
            self.assertEqual((sent["text"], sent["rich"]), (text, rich))
        time.sleep(0.3)
        self.assertEqual(len(h.http.starts()), 2, "the answers read back start nothing")

    def test_the_turns_last_words_go_formatted_too(self):
        h = agent(self, agent_reply_suffix="")
        run = running(h, ask(h, "/agent 看下配置"))
        h.http.add(run["session_id"], "assistant", "text", ANSWER)
        h.http.end_turn(run["session_id"])
        sent = wait_until(lambda: h.sent()[-1] if h.sent() else None, timeout=8, what="the fallback")
        self.assertEqual((sent["text"], sent["rich"]), (ANSWER, True))

    def test_a_progress_message_is_plain_it_is_edited_in_place(self):
        h = agent(self, agent_reply_suffix="")
        run = running(h, ask(h, "/agent 看下配置"))
        h.tool("agent_reply", request=run["id"], text="**在看** `mode`", progress=True)
        self.assertFalse(h.sent()[-1]["rich"])

    def test_a_refused_format_goes_as_words_and_any_other_refusal_does_not(self):
        h = agent(self, agent_reply_suffix="")
        real = h.app.backend.send
        tried = []

        def send(code):
            def fn(*a, **kw):
                tried.append(bool(kw.get("rich")))
                if kw.get("rich"):
                    raise SendRejected("不行", status=400, code=code)
                return real(*a, **kw)
            return fn

        run = running(h, ask(h, "/agent 看下配置"))
        with patch.object(h.app.backend, "send", send("REJECTED")):
            h.tool("agent_reply", request=run["id"], text=ANSWER)
        self.assertEqual((tried, h.sent()[-1]["text"], h.sent()[-1]["rich"]), ([True, False], ANSWER, False))
        del tried[:]
        run = running(h, ask(h, "/agent 再看下"))
        with patch.object(h.app.backend, "send", send("TEXT_TOO_LONG")):
            with self.assertRaises(Exception):
                h.tool("agent_reply", request=run["id"], text=ANSWER + "\n- 三")
        self.assertEqual(tried, [True])

    def test_the_layout_is_asked_for_only_where_it_shows(self):
        h = agent(self)
        running(h, ask(h, "/agent 看下配置"))
        self.assertIn(LAYOUT_WORDS, h.http.starts()[-1]["body"]["prompt"])
        h.world.format_ok = False
        run = running(h, ask(h, "/agent 再看下"))
        self.assertNotIn(LAYOUT_WORDS, h.http.starts()[-1]["body"]["prompt"])
        h.tool("agent_reply", request=run["id"], text=ANSWER)
        self.assertFalse(h.sent()[-1]["rich"])


class FormattedAutoReplyTest(unittest.TestCase):
    def test_the_at_stays_out_of_a_heading_or_a_list(self):
        h = auto.make(self)
        h.app.store.autoreply_set(auto.TEAM, True)
        for text, body in (("# 结论\n- 能上", "@示例同事乙\n# 结论\n- 能上"), ("**能上**。", "@示例同事乙 **能上**。")):
            msg = auto.at_me(h)
            run = running(h, msg)
            self.assertIn(LAYOUT_WORDS, h.http.starts()[-1]["body"]["prompt"])
            self.assertNotIn("纯文字", h.http.starts()[-1]["body"]["prompt"])
            h.tool("agent_reply", request=run["id"], text=text)
            sent = h.sent()[-1]
            self.assertTrue(sent["text"].startswith(body), sent["text"])
            self.assertEqual((sent["rich"], sent["mentions"]), (True, [("user_example_b", "示例同事乙", 0)]))


if __name__ == "__main__":
    unittest.main()
