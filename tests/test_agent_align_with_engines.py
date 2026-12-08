"""Where the larkx alignment (agent_routes, agent_trusted_senders / _chats, agent_reply_in_thread) meets the /cdx and
/agy engines and the groups bound to a Persona session: a route is /agent's with its own launcher and computer, never
an engine's prefix nor the bound session; someone trusted asks /agent (or a route), never an engine nor the bound
session; a bound request is told where its answer goes as _where sends it."""

try:  # first: every temporary directory of this run in one, removed at its end
    import _runtmp  # noqa: F401
except ImportError:  # (started by its path from elsewhere: its directory is not on the path)
    pass
import time
import unittest

from harness import wait_until
from test_agent import agent, ask, run_of, running, started
from test_agent_bindings import MID, SID, bind, bound, state
from test_agent_engines import engines
from test_channel import channel, say

TEAM = "chat_example_team"


class RoutesAndEnginesTest(unittest.TestCase):
    def test_a_route_never_takes_an_engine_s_prefix(self):
        h = engines(self, agent_routes=["/cdx launcher=example-coder", "/c launcher=example-coder"])
        self.assertEqual([r["prefix"] for r in h.app.agent.routes], ["/c"])
        m = ask(h, "/cdx 用引擎")
        self.assertEqual(running(h, m)["engine"], "cdx")
        self.assertNotIn("route", run_of(h, m))

    def test_a_route_is_agent_s_with_its_own_launcher(self):
        h = engines(self, agent_routes=["/c launcher=example-coder"])
        m = ask(h, "/c 修一下")
        body = started(h)["body"]
        self.assertEqual(body["launcher"], "example-coder")
        run = run_of(h, m)
        self.assertEqual((run["engine"], run["route"]), ("agent", "/c"))

    def test_someone_trusted_never_uses_an_engine(self):
        h = engines(self, agent_trusted_senders=["user_example_a"])
        h.world.push(TEAM, "user_example_a", "/cdx 帮我跑一下")
        time.sleep(0.3)
        self.assertEqual(h.http.starts(), [])
        m = h.world.push(TEAM, "user_example_a", "/agent 帮我查一下")
        started(h)
        run = run_of(h, m)
        self.assertEqual((run["engine"], run["asker"]["id"]), ("agent", "user_example_a"))


class BoundGroupTest(unittest.TestCase):
    def test_a_route_in_a_bound_group_starts_its_own_conversation(self):
        h = bound(self, agent_routes=["/c launcher=example-coder"])
        m = ask(h, "/c 修一下")
        self.assertEqual(started(h)["body"]["launcher"], "example-coder")
        run = run_of(h, m)
        self.assertNotIn("binding", run)
        self.assertEqual(h.http.messages_to(MID, SID), [], "nothing went to the bound session")

    def test_someone_trusted_in_a_bound_group_starts_its_own_conversation(self):
        h = bound(self, agent_trusted_senders=["user_example_a"])
        m = h.world.push(TEAM, "user_example_a", "/agent 帮我查一下")
        started(h)
        self.assertNotIn("binding", run_of(h, m))
        self.assertEqual(h.http.messages_to(MID, SID), [])

    def test_a_bound_request_in_the_main_stream_is_told_its_thread(self):
        h = bound(self, agent_reply_in_thread=True)
        m = ask(h, "/agent 看一下", placement="chat")
        running(h, m)
        prompt = h.http.messages_to(MID, SID)[0]["body"]["text"]
        self.assertIn("在这条请求下开一个话题发出去", prompt)
        self.assertNotIn("引用这条请求发到群里", prompt)

    def test_a_bound_request_in_the_main_stream_as_before_when_off(self):
        h = bound(self)
        m = ask(h, "/agent 看一下", placement="chat")
        running(h, m)
        self.assertIn("引用这条请求发到群里", h.http.messages_to(MID, SID)[0]["body"]["text"])

    def test_a_colon_route_is_not_agent_s(self):
        h = bound(self, agent_routes=["/agent:ci launcher=example-coder"])
        m = ask(h, "/agent:ci 检查")
        self.assertEqual(started(h)["body"]["launcher"], "example-coder")
        self.assertEqual(run_of(h, m)["request_text"], "检查")
        self.assertEqual(h.http.messages_to(MID, SID), [], "not /agent's \"ci 检查\" to the bound session")

    def test_someone_trusted_never_goes_on_with_the_session_bound_since(self):
        h = agent(self, agent_trusted_senders=["user_example_a"])
        first = ask(h, "/agent 先问")
        run = running(h, first)
        h.tool("agent_reply", request=run["id"], text="答")
        bind(h, sid=run["session_id"])  # the group bound to that very session afterwards
        h.world.push(TEAM, "user_example_a", "/agent 接着做", root_id=first.id, thread_id=first.id)
        started(h, 2)  # a conversation of its own, not a follow-up past the bound session's queue and cap

    def test_a_bound_request_s_stop_note_goes_where_reply_in_thread_says(self):
        h = bound(self, agent_reply_in_thread=True)
        m = ask(h, "/agent 看一下", placement="chat")
        running(h, m)
        stop = ask(h, "/stop", parent_id=m.id, placement="chat")
        state(h, m, "stopped")
        note = wait_until(lambda: next((x for x in h.sent() if "不再发回群里" in x["text"]), None), what="stop note")
        self.assertEqual((note["reply_to"], note["root"]), (stop.id, stop.id), "a thread on the /stop, as unbound")


class ChannelTest(unittest.TestCase):
    def test_a_route_in_the_channel_chat_starts_its_route(self):
        h = channel(self, agent_routes=["/c launcher=example-coder"])
        say(h, "/c 检查")
        self.assertEqual(started(h)["body"]["launcher"], "example-coder")
        time.sleep(0.3)
        self.assertEqual(h.hub.received, [], "not handed to the channel")


if __name__ == "__main__":
    unittest.main()
