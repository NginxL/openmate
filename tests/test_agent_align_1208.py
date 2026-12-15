"""The 2026-12-08 alignment of /agent on Feishu: where a quoted main-stream request is answered
(agent_quoted_reply_target, larkx #1644), requests inside a direct chat's or a topic group's topic always back under
its root (larkx #1719), a prefix without its "/" and its aliases (agent_prefix, agent_prefix_aliases) and a model
picked by its alias (agent_models). Every new one is off, or as before, unless set; WeChat as before, but for the
prefix rule and its aliases, the same there since 2026-12-15 (test_agent_bang)."""

try:  # first: every temporary directory of this run in one, removed at its end
    import _runtmp  # noqa: F401
except ImportError:  # (started by its path from elsewhere: its directory is not on the path)
    pass
import json
import time
import unittest

from harness import openmate_feishu, wait_until
from openmate_core.agent import AgentRunner
from openmate_core.app import ConnectorApp
from test_agent import agent, ask, run_of, running, started
from test_wechat_platform import openmate_wechat

TEAM, DM = "chat_example_team", "chat_example_dm_a"


def where(sent):
    return sent["reply_to"], sent["root"]


def answer(h, msg, text="好的"):
    run = running(h, msg)
    h.tool("agent_reply", request=run["id"], text=text)
    return run, h.sent()[-1]


def quoted_request(h):
    """Someone's line in the team group's main stream, and the user's request quoting it there."""
    said = h.world.push(TEAM, "user_example_a", "这个报错怎么回事")
    msg = ask(h, "/agent 帮我看下", parent_id=said.id, placement="chat")
    return said, msg


class QuotedTargetTest(unittest.TestCase):
    def test_by_default_under_the_request_as_before(self):
        for in_thread in (False, True):
            with self.subTest(agent_reply_in_thread=in_thread):
                h = agent(self, agent_reply_in_thread=in_thread)
                said, msg = quoted_request(h)
                _, sent = answer(h, msg)
                self.assertEqual(where(sent), (msg.id, msg.id if in_thread else None))

    def test_quoted_without_threads_quotes_the_quoted_message(self):
        h = agent(self, agent_quoted_reply_target="quoted")
        said, msg = quoted_request(h)
        self.assertIn("引用它引用的那条消息发到群里", started(h)["body"]["prompt"])
        run, sent = answer(h, msg)
        self.assertEqual(where(sent), (said.id, None), "in the main stream, quoting the message the request quoted")
        self.assertEqual(run["quoted_target"], said.id)
        plain = ask(h, "/agent 没有引用", placement="chat")
        _, sent = answer(h, plain)
        self.assertEqual(where(sent), (plain.id, None), "a request that quotes nothing: under itself")

    def test_quoted_with_threads_opens_the_thread_on_it_and_goes_on_there(self):
        h = agent(self, agent_quoted_reply_target="quoted", agent_reply_in_thread=True)
        said, msg = quoted_request(h)
        self.assertIn("在它引用的那条消息下开一个话题发出去", started(h)["body"]["prompt"])
        run1, sent = answer(h, msg)
        self.assertEqual(where(sent), (said.id, said.id), "a thread opened on the quoted message")
        follow = ask(h, "/agent 接着问", root_id=said.id, thread_id=said.id, parent_id=said.id, placement="thread")
        sid = run1["session_id"]
        wait_until(lambda: h.http.posts("/api/v1/sessions/mac-example/%s/messages" % sid), what="continued")
        self.assertEqual(len(h.http.starts()), 1, "a follow-up in that thread goes on with the same conversation")
        _, sent = answer(h, follow)
        self.assertEqual(where(sent), (follow.id, said.id))

    def test_a_recalled_quoted_message_falls_back_to_the_request(self):
        h = agent(self, agent_quoted_reply_target="quoted")
        said, msg = quoted_request(h)
        run = running(h, msg)
        h.app.store.seen_add("recalled:%s:%s" % (TEAM, said.id))
        h.tool("agent_reply", request=run["id"], text="好的")
        self.assertEqual(where(h.sent()[-1]), (msg.id, None))

    def test_a_request_in_a_topic_goes_back_to_its_root_whatever_the_settings(self):
        # larkx #1719: a topic of a direct chat or of a topic group (the backend reads its root: Message.root_id),
        # never a topic opened on the request itself, under every reply setting
        for in_thread in (False, True):
            for target in ("request", "quoted"):
                with self.subTest(agent_reply_in_thread=in_thread, agent_quoted_reply_target=target):
                    h = agent(self, agent_reply_in_thread=in_thread, agent_quoted_reply_target=target)
                    root = h.world.push(DM, "user_example_a", "私聊里开的话题")
                    msg = ask(h, "/agent 话题里问", chat=DM, root_id=root.id, thread_id=root.id, parent_id=root.id)
                    _, sent = answer(h, msg)
                    self.assertEqual(where(sent), (msg.id, root.id), "a direct chat's topic")
                    top = h.world.push(TEAM, "user_example_b", "话题群的话题")
                    msg = ask(h, "/agent 话题群里问", root_id=top.id, thread_id=top.id, parent_id=top.id,
                              placement="thread")
                    _, sent = answer(h, msg)
                    self.assertEqual(where(sent), (msg.id, top.id), "a topic's request")

    def test_wechat_has_the_prefix_rule_but_no_quoted_target_or_models(self):
        app = ConnectorApp(openmate_wechat.platform(), env={})
        app._initialize({"protocol": 1, "config": {"agent": True, "agent_quoted_reply_target": "quoted",
                                                   "agent_prefix": "助手", "agent_prefix_aliases": ["/a"],
                                                   "agent_models": ["opus=claude-opus-5-5"]}})
        runner = AgentRunner(app)
        self.assertEqual((runner.quoted_target, runner.prefix, runner.aliases, runner.models),
                         (False, "助手", ["/a"], {}), "WeChat: Feishu's prefix rule and aliases (2026-12-15), no models")


class PrefixTest(unittest.TestCase):
    def test_a_prefix_without_its_slash(self):
        h = agent(self, agent_prefix="助手")
        msg = ask(h, "助手 帮我看看")
        self.assertEqual(running(h, msg)["request_text"], "帮我看看")
        ask(h, "助手帮我看看")
        ask(h, "/agent 原来的前缀")
        time.sleep(0.2)
        self.assertEqual(len(h.http.starts()), 1, "a prefix is a word of its own; /agent is not the prefix now")

    def test_aliases_ask_like_the_prefix(self):
        h = agent(self, agent_prefix_aliases=["/a", "AI", "/agent", "/cdx", " ", "@me"], agent_cdx=True)
        self.assertEqual(h.app.agent.aliases, ["/a", "AI"], "never the prefix, an engine's, an @ or nothing")
        for text, req in (("/a 第一个", "第一个"), ("ai: 第二个", "第二个"), ("/agent 第三个", "第三个")):
            self.assertEqual(running(h, ask(h, text))["request_text"], req)
        cdx = ask(h, "/cdx 还是 cdx")
        self.assertEqual(running(h, cdx)["engine"], "cdx")
        mention = ask(h, "@示例用户 /a 提及后用别名", at_me=True, edited=False, text_after_mentions="/a 提及后用别名")
        self.assertEqual(running(h, mention)["request_text"], "提及后用别名")

    def test_an_outbound_send_starting_with_an_alias_is_refused(self):
        h = agent(self, agent_prefix_aliases=["/a"])
        from openmate_core.outbound import Refused

        with self.assertRaises(Refused):
            h.app.outbound._text("/a 帮我发")
        self.assertEqual(h.app.outbound._text("/ab 不是别名"), "/ab 不是别名")


class ModelAliasTest(unittest.TestCase):
    MODELS = ["opus=claude-opus-5-5 high", "sol=gpt-6.2-sol ultra launcher=codex", "bad line"]

    def test_an_alias_starts_its_conversation_on_that_model(self):
        h = agent(self, agent_models=self.MODELS)
        run = running(h, ask(h, "/agent OPUS 帮我看看"))
        body = started(h)["body"]
        self.assertEqual((body.get("model"), body.get("effort"), body.get("launcher")), ("claude-opus-5-5", "high", None))
        self.assertEqual(run["request_text"], "帮我看看", "the alias is not the request's")
        running(h, ask(h, "/agent sol 另一件"))
        body = started(h, 2)["body"]
        self.assertEqual((body["model"], body["effort"], body["launcher"]), ("gpt-6.2-sol", "ultra", "codex"))

    def test_without_an_alias_the_start_is_as_before(self):
        h = agent(self, agent_models=self.MODELS)
        run = running(h, ask(h, "/agent opusx 不是简称"))
        start = started(h)
        self.assertEqual(start["raw_body"], json.dumps(
            {"prompt": start["body"]["prompt"], "purpose": "lark.agent", "report_tasks": True},
            ensure_ascii=False).encode())
        self.assertEqual(run["request_text"], "opusx 不是简称")

    def test_a_follow_up_goes_on_and_another_alias_starts_anew(self):
        h = agent(self, agent_models=self.MODELS)
        first = ask(h, "/agent opus 第一个")
        run1 = running(h, first)
        sid = run1["session_id"]
        h.http.add(sid, "assistant", "text", "第一个回答")
        h.http.end_turn(sid)
        wait_until(lambda: run_of(h, first)["state"] == "done", what="done")
        ask(h, "/agent 接着问", root_id=first.id)
        wait_until(lambda: h.http.posts("/api/v1/sessions/mac-example/%s/messages" % sid), what="continued")
        self.assertEqual(len(h.http.starts()), 1, "no alias: it goes on in the conversation, on its model")
        again = ask(h, "/agent sol 换个模型", root_id=first.id)
        running(h, again)
        self.assertEqual(started(h, 2)["body"]["model"], "gpt-6.2-sol", "another alias: a conversation of its own")


class ConfigTest(unittest.TestCase):
    def test_off_unless_set(self):
        app = ConnectorApp(openmate_feishu.platform(), env={})
        app._initialize({"protocol": 1, "config": {"agent": True}})
        runner = AgentRunner(app)
        self.assertEqual((runner.quoted_target, runner.prefix, runner.aliases, runner.models),
                         (False, "/agent", [], {}))


if __name__ == "__main__":
    unittest.main()
