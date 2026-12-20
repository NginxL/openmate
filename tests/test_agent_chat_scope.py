"""Which chats /agent and the routes' commands are taken in, apart for private chats and groups (agent_chat_filters,
larkx #2066), and the conversation a route with conv=scoped goes on in (larkx #2067): the chat with oneself one going
on, every other private chat one of its own, a group one per topic. Both are Feishu's settings, off (not written)
by default: every chat and every conversation as before."""

try:  # first: every temporary directory of this run in one, removed at its end
    import _runtmp  # noqa: F401
except ImportError:  # (started by its path from elsewhere: its directory is not on the path)
    pass
import time
import unittest

from harness import wait_until
from openmate_core import routing
from openmate_core.agent import DENY_ALL, parse_chat_filters, parse_routes
from openmate_core.backend import Chat
from test_agent import agent, ask, run_of, running

TEAM, CHATTER, DM, DM_B = "chat_example_team", "chat_example_chatter", "chat_example_dm_a", "chat_example_dm_b"
SELF = "chat_example_self"


def nothing_taken(test, h, msg):
    """No run, no reaction, no start: as if the line were not a request at all."""
    time.sleep(0.4)
    test.assertIsNone(next((r for r in h.app.store.runs_in_chat(msg.chat_id) if r["request_id"] == msg.id), None))
    test.assertEqual([x for x in h.world.reactions if x[1] == msg.id], [])


class ParseFiltersTest(unittest.TestCase):
    def test_lines(self):
        got = parse_chat_filters(["群聊 agent allow oc_a, oc_b", "私聊 routes deny oc_c", "dm agent 允许",
                                  "group routes denylist"])
        self.assertEqual(got[("group", "agent")], ("allow", frozenset({"oc_a", "oc_b"})))
        self.assertEqual(got[("dm", "routes")], ("deny", frozenset({"oc_c"})))
        self.assertEqual(got[("dm", "agent")], ("allow", frozenset()), "an allow that lists none takes none")
        self.assertEqual(got[("group", "routes")], ("deny", frozenset()), "a deny that lists none takes all")
        self.assertEqual(parse_chat_filters(None), {})
        self.assertEqual(parse_chat_filters([]), {})

    def test_a_wrong_line_closes_only_its_own_kind_and_never_names_a_chat(self):
        with self.assertLogs("openmate.agent", "WARNING") as logs:
            got = parse_chat_filters(["群聊 agent maybe oc_secret", "私聊 agent deny oc_x", "私聊 agent allow oc_y",
                                      "频道 agent allow oc_z", "群聊"])
        self.assertEqual(got, {("group", "agent"): DENY_ALL, ("dm", "agent"): DENY_ALL})
        self.assertNotIn(("group", "routes"), got, "the other kinds stay as before")
        self.assertFalse(any("oc_" in line for line in logs.output), logs.output)


class FiltersTest(unittest.TestCase):
    def test_not_written_every_chat_as_before(self):
        h = agent(self, agent_routes=["/w launcher=L1"])
        self.assertEqual(h.app.agent.chat_filters, {})
        running(h, ask(h, "/agent 群里"))
        running(h, ask(h, "/agent 私聊里", chat=DM))
        running(h, ask(h, "/w 路由", chat=DM))

    def test_a_group_allowlist_for_agent(self):
        h = agent(self, agent_ack_reaction="THINKING", agent_chat_filters=["群聊 agent allow " + CHATTER])
        nothing_taken(self, h, ask(h, "/agent 不在名单里的群"))
        nothing_taken(self, h, ask(h, "！不在名单里的群"))
        running(h, ask(h, "/agent 名单里的群", chat=CHATTER))
        running(h, ask(h, "/agent 私聊不受群聊的名单管", chat=DM))
        self.assertEqual(len(h.http.starts()), 2)

    def test_a_private_denylist_for_routes_leaves_agent_alone(self):
        h = agent(self, agent_ack_reaction="THINKING", agent_routes=["/w launcher=L1"],
                  agent_chat_filters=["私聊 routes deny " + DM])
        nothing_taken(self, h, ask(h, "/w 路由命令", chat=DM))
        running(h, ask(h, "/agent 主命令照接", chat=DM))
        running(h, ask(h, "/w 别的私聊照接", chat=DM_B))
        running(h, ask(h, "/w 群里照接"))

    def test_a_self_mention_counts_as_agent(self):
        h = agent(self, agent_chat_filters=["群聊 agent deny " + TEAM])
        me = h.world.me
        nothing_taken(self, h, ask(h, "@%s 帮我看下" % me.name, at_me=True, edited=False,
                                   text_after_mentions="帮我看下"))

    def test_a_wrong_line_closes_its_kind_only(self):
        h = agent(self, agent_chat_filters=["群聊 agent whatever " + TEAM])
        nothing_taken(self, h, ask(h, "/agent 群里不接了"))
        nothing_taken(self, h, ask(h, "/agent 别的群也不接", chat=CHATTER))
        running(h, ask(h, "/agent 私聊照接", chat=DM))

    def test_a_trusted_chat_s_request_is_filtered_too(self):
        h = agent(self, agent_trusted_chats=[TEAM], agent_chat_filters=["群聊 agent deny " + TEAM])
        m = h.world.push(TEAM, "user_example_a", "/agent 帮忙查一下")
        nothing_taken(self, h, m)

    def test_a_chat_of_a_kind_not_known_must_pass_each_kind_s_rule(self):
        row = {"chat_id": "chat_example_not_known", "id": "m1"}
        for lines, taken in ((["私聊 agent deny chat_example_not_known"], False),
                             (["群聊 agent allow chat_example_not_known"], True),
                             (["群聊 agent allow chat_example_not_known", "私聊 agent allow " + DM], False),
                             (["群聊 routes deny chat_example_not_known"], True)):
            with self.subTest(lines=lines):
                h = agent(self, agent_chat_filters=lines)
                self.assertIsNone(h.app.store.get_chat(row["chat_id"]))
                self.assertIs(h.app.agent._chat_admits(row, None), taken)

    def test_a_chat_stored_before_its_details_were_read_is_of_a_kind_not_known(self):
        unseen = "chat_example_unseen"  # the service says nothing of it: the store keeps a nameless "group"
        h = agent(self, agent_ack_reaction="THINKING", agent_chat_filters=["私聊 agent deny " + unseen])
        nothing_taken(self, h, ask(h, "/agent 详情没读到的会话", chat=unseen))
        self.assertEqual(h.app.store.get_chat(unseen)["kind"], "group", "what the store says: not sure")
        h2 = agent(self, agent_chat_filters=["群聊 agent allow " + unseen])
        running(h2, ask(h2, "/agent 两类规则都放行就接", chat=unseen))

    def test_wechat_has_no_such_setting(self):
        from test_wechat_platform import wechat

        h = wechat(self, agent_chat_filters=["群聊 agent allow nowhere"])
        self.assertEqual(h.app.agent.chat_filters, {})
        running(h, ask(h, "/agent 照接"))


class ScopedTest(unittest.TestCase):
    def setUp(self):
        self.h = agent(self, agent_routes=["/w conv=scoped"])
        me = self.h.world.me
        self.h.world.add_chat(Chat(SELF, "dm", me.name, peer_id=me.id))

    def answer(self, m, text="答"):
        run = running(self.h, m)
        self.h.tool("agent_reply", request=run["id"], text=text)
        return run

    def test_parsed(self):
        self.assertEqual(parse_routes(["/w conv=scoped"])[0]["conv"], "scoped")
        self.assertEqual(parse_routes(["/w conv=scoped ttl=3"]), [], "ttl is conv=chat's only")
        self.assertIn("scoped", routing.CONV_WORDS)

    def test_the_chat_with_oneself_goes_on_and_other_private_chats_keep_their_own(self):
        h = self.h
        first = self.answer(ask(h, "/w 自己的第一件", chat=SELF))
        self.assertEqual(first["conv_key"], "s:/w:self")
        self.assertEqual(running(h, ask(h, "/w 自己的第二件", chat=SELF))["session_id"], first["session_id"])
        other = self.answer(ask(h, "/w 和甲", chat=DM))
        self.assertNotEqual(other["session_id"], first["session_id"])
        self.assertEqual(running(h, ask(h, "/w 和甲又一件", chat=DM))["session_id"], other["session_id"])
        third = running(h, ask(h, "/w 和乙", chat=DM_B))
        self.assertNotIn(third["session_id"], (first["session_id"], other["session_id"]))
        self.assertEqual(len(h.http.starts()), 3)

    def test_a_group_has_one_per_topic(self):
        h = self.h
        a = ask(h, "/w 群里第一件")
        run_a = self.answer(a)
        self.assertEqual(run_a["conv_key"], "s:/w:topic:%s:%s" % (TEAM, a.id))
        in_topic = running(h, ask(h, "/w 话题里追问", root_id=a.id))
        self.assertEqual(in_topic["session_id"], run_a["session_id"])
        h.tool("agent_reply", request=in_topic["id"], text="答")
        b = running(h, ask(h, "/w 群里另一件"))
        self.assertNotEqual(b["session_id"], run_a["session_id"])
        elsewhere = running(h, ask(h, "/w 别的群", chat=CHATTER))
        self.assertNotIn(elsewhere["session_id"], (run_a["session_id"], b["session_id"]))

    def test_a_topic_opened_on_the_quoted_message_is_one(self):
        h = agent(self, agent_routes=["/w conv=scoped"], agent_quoted_reply_target="quoted",
                  agent_reply_in_thread=True)
        said = h.world.push(TEAM, "user_example_a", "方案在这里")
        wait_until(lambda: h.app.store.message(TEAM, said.id), what="kept")
        first = running(h, ask(h, "/w 看下这个", parent_id=said.id, placement="chat"))
        self.assertEqual((first["thread_key"], first["conv_key"]), (said.id, "s:/w:topic:%s:%s" % (TEAM, said.id)))
        h.tool("agent_reply", request=first["id"], text="答")
        again = running(h, ask(h, "/w 接着问", root_id=said.id, placement="thread"))
        self.assertEqual(again["conv_key"], first["conv_key"])
        self.assertEqual(again["session_id"], first["session_id"])
        self.assertEqual(len(h.http.starts()), 1)

    def test_a_chat_of_a_kind_not_known_is_one_outside_topics(self):
        h = self.h
        unseen = "chat_example_unseen"
        first = running(h, ask(h, "/w 第一件", chat=unseen))
        self.assertEqual(first["conv_key"], "s:/w:dm:" + unseen, "as a private chat's: it goes on once known")
        second = running(h, ask(h, "/w 第二件", chat=unseen))  # (nothing can be posted there: no answer waited for)
        self.assertEqual((second["conv_key"], second["session_id"]), (first["conv_key"], first["session_id"]))
        row = {"chat_id": unseen, "id": "m9", "root_id": "m1"}
        self.assertEqual(h.app.agent._scoped_key("/w", row), "s:/w:topic:%s:m1" % unseen, "in a topic: the topic's")
        root = {"chat_id": unseen, "id": "m1", "root_id": "", "thread_id": "m1"}  # a thread-first group's root
        self.assertEqual(h.app.agent._scoped_key("/w", root, "m1"), "s:/w:topic:%s:m1" % unseen, "its replies' one")

    def test_without_the_account_each_private_chat_keeps_its_own(self):
        h = self.h
        hello = h.world.push(SELF, "me", "记一下")
        wait_until(lambda: h.app.store.message(SELF, hello.id), what="the chat with oneself known")
        row = {"chat_id": SELF, "id": "m1"}
        self.assertEqual(h.app.agent._scoped_key("/w", row), "s:/w:self")
        account = h.app.account
        try:
            h.app.account = None
            self.assertEqual(h.app.agent._scoped_key("/w", row), "s:/w:dm:" + SELF)
        finally:
            h.app.account = account
        wait_until(lambda: h.app.account is not None, what="account")


if __name__ == "__main__":
    unittest.main()
