"""/agent requests of people the user trusts (agent_trusted_senders, agent_trusted_chats) and prefixes routed to their
own launcher and computer (agent_routes). All three are Feishu's, empty by default: nothing changes until set; WeChat's
manifest has none of them."""

try:  # first: every temporary directory of this run in one, removed at its end
    import _runtmp  # noqa: F401
except ImportError:  # (started by its path from elsewhere: its directory is not on the path)
    pass
import time
import unittest

from harness import Harness
from openmate_core.agent import parse_routes
from test_agent import SUFFIX, agent, ask, run_of, running, started

TEAM = "chat_example_team"


def other(h, text, sender="user_example_a", chat=TEAM, **kw):
    return h.world.push(chat, sender, text, **kw)


class TrustedTest(unittest.TestCase):
    def test_nobody_else_by_default(self):
        h = agent(self)
        other(h, "/agent 帮我查一下")
        time.sleep(0.3)
        self.assertEqual(h.http.starts(), [])

    def test_a_trusted_sender_s_prefixed_request_is_taken(self):
        h = agent(self, agent_trusted_senders=["user_example_a"])
        other(h, "/agent 你好", sender="user_example_b")  # not listed
        other(h, "帮我查一下周报")  # listed, no prefix: as before (no request)
        other(h, "/agent 这是一条代答\n\n" + SUFFIX)  # an AI-marked line
        other(h, "/agent 很久以前的", ago=11 * 60)  # too old
        time.sleep(0.3)
        self.assertEqual(h.http.starts(), [])
        m = other(h, "/agent 帮我查一下周报")
        prompt = started(h)["body"]["prompt"]
        self.assertTrue(prompt.endswith("\n帮我查一下周报"))
        self.assertIn("不是我本人", prompt, "the Agent is told the asker is not the user")
        run = running(h, m)
        self.assertEqual(run["asker"]["id"], "user_example_a")
        h.tool("agent_reply", request=run["id"], text="周报在这里")
        self.assertEqual(h.sent()[-1]["reply_to"], m.id, "the answer quotes the request, as the user's own")

    def test_any_prefixed_request_in_a_trusted_chat(self):
        h = agent(self, agent_trusted_chats=[TEAM])
        other(h, "/agent 别的群", chat="chat_example_chatter", sender="user_example_c")
        time.sleep(0.3)
        self.assertEqual(h.http.starts(), [])
        m = other(h, "/agent 帮我看看", sender="user_example_c")
        started(h)
        self.assertEqual(run_of(h, m)["asker"]["id"], "user_example_c")

    def test_a_trusted_sender_s_follow_up_is_never_forwarded_as_mine(self):
        h = agent(self, agent_trusted_senders=["user_example_a"])
        prev = {"session_id": "s1"}
        a = h.app.agent
        self.assertFalse(a._may_forward({"asker": {"id": "user_example_a"}, "request_text": "接着做"}, prev))

    def test_off_when_agent_is_off(self):
        h = Harness(self, config={"agent": False, "agent_trusted_senders": ["user_example_a"]})
        h.sign_in()
        other(h, "/agent 你好")
        time.sleep(0.3)
        self.assertEqual(h.http.starts(), [])

    def test_wechat_has_no_such_setting(self):
        import test_wechat_platform  # noqa: F401  (puts openmate-wechat on the path)
        import openmate_wechat

        h = Harness(self, config={"agent": True, "agent_trusted_senders": ["x"], "agent_trusted_chats": ["y"],
                                  "agent_routes": ["/c machine=m"]}, platform=openmate_wechat.platform())
        a = h.app.agent
        self.assertEqual((a.trusted_senders, a.trusted_chats, a.routes), (frozenset(), frozenset(), []))


class RoutesTest(unittest.TestCase):
    def test_parse(self):
        routes = parse_routes(["/c launcher=L1", "/code machine=M2 launcher=L2", "/agent machine=M", "c machine=M",
                               "/stop machine=M", "/d", "/e machine=", "/f color=red", "/C machine=dup", ""])
        self.assertEqual(routes, [{"prefix": "/code", "launcher": "L2", "machine": "M2"},
                                  {"prefix": "/c", "launcher": "L1", "machine": ""}])
        self.assertEqual(parse_routes(None), [])
        self.assertEqual(parse_routes("/c machine=M"), [], "an array only")

    def test_a_routed_prefix_starts_with_its_launcher_and_computer(self):
        h = agent(self, agent_routes=["/c launcher=example-coder machine=mac-2"])
        m = ask(h, "/c 修一下这个 bug")
        body = started(h)["body"]
        self.assertEqual(body["machine_id"], "mac-2")
        self.assertEqual(body["launcher"], "example-coder")
        self.assertTrue(body["prompt"].endswith("\n修一下这个 bug"))
        self.assertEqual(run_of(h, m)["route"], "/c")

    def test_a_route_after_an_at_of_myself(self):
        h = agent(self, agent_routes=["/c launcher=example-coder"])
        m = ask(h, "@Jane Doe /c 修一下", at_me=True, text_after_mentions="/c 修一下")
        self.assertEqual(started(h)["body"]["launcher"], "example-coder")
        self.assertEqual(run_of(h, m)["request_text"], "修一下")

    def test_the_main_prefix_is_as_before(self):
        h = agent(self, agent_launcher="example-launcher", agent_routes=["/c launcher=example-coder"])
        ask(h, "/agent 普通请求")
        self.assertEqual(started(h)["body"]["launcher"], "example-launcher")
        ask(h, "/cc 不是路由前缀")
        time.sleep(0.3)
        self.assertEqual(len(h.http.starts()), 1)

    def test_a_route_s_request_in_a_thread_does_not_go_on_with_another_s_conversation(self):
        h = agent(self, agent_routes=["/c launcher=example-coder"])
        first = ask(h, "/agent 先问")
        run = running(h, first)
        h.tool("agent_reply", request=run["id"], text="答")
        ask(h, "/c 换个 Agent 接着做", root_id=first.id, thread_id=first.id)
        second = started(h, 2)
        self.assertEqual(second["body"]["launcher"], "example-coder", "a new conversation, not the /agent one's")


if __name__ == "__main__":
    unittest.main()
