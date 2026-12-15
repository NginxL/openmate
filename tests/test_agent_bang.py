"""「！」 in front of a message of the user's own is /agent (the user, 2026-12-15: a group's bot took "/agent …" for its
own command and answered it in the group): one full-width 「！」 or half-width "!", then the request, with or without a
space. Only at the start, only one mark, never a mark alone; the user's own messages only; whatever agent_prefix and
its aliases are. /agent still works as it did. Feishu and WeChat the same: every case runs on both (PLATFORMS), and
WeChat has Feishu's prefix rule and aliases now too."""

try:  # first: every temporary directory of this run in one, removed at its end
    import _runtmp  # noqa: F401
except ImportError:  # (started by its path from elsewhere: its directory is not on the path)
    pass
import json
import os
import time
import unittest

from harness import ROOT, wait_until
from openmate_core.agent import match_bang
from test_agent import agent, ask, running, started
from test_agent_bindings import MID, SID, bind
from test_channel import channel, received, say
from test_wechat_platform import openmate_wechat, wechat

TEAM, DM_B = "chat_example_team", "chat_example_dm_b"
PLATFORMS = (("飞书", agent), ("微信", wechat))

# (what the user sends, the request it makes)
TRIGGERS = (
    ("！看下这个报错怎么回事", "看下这个报错怎么回事"),  # full width, no space, Chinese right after it
    ("!看下这个报错怎么回事", "看下这个报错怎么回事"),  # half width
    ("！ 看下", "看下"),
    ("! 看下", "看下"),
    ("！　看下", "看下"),  # a full-width space
    ("!\n第一行\n第二行", "第一行\n第二行"),
    ("！看下！", "看下！"),  # a mark later on is the request's own
    ("！help", "help"),
)
# what is never a request (the user's own)
NOT_TRIGGERS = ("！", "!", "!!!", "！！", "！！看下", "!!! 紧急", "！!看下", "! !", "！ ！", "！ \n ", "看下！",
                "看下 ! 这个", "a!b", "¡看下", "！！！大家注意")


def requests(h, chat=TEAM):
    return [r for r in h.app.store.runs_in_chat(chat, 200) if r.get("kind") != "auto"]


class MatchBangTest(unittest.TestCase):
    def test_the_rule(self):
        for text, req in TRIGGERS:
            self.assertEqual(match_bang(text), req, text)
        for text in NOT_TRIGGERS:
            self.assertIsNone(match_bang(text), text)
        self.assertEqual(match_bang("  ！看下"), "看下", "leading spaces (the caller strips them anyway)")

    def test_an_at_me_cut_keeps_its_code(self):
        self.assertEqual(match_bang("！\n    ::f();\n    g();", preserve_indent=True), "    ::f();\n    g();")
        self.assertEqual(match_bang("！ \r\n  x", preserve_indent=True), "  x")
        self.assertEqual(match_bang("！  看下", preserve_indent=True), "看下")
        self.assertIsNone(match_bang("！\n  ", preserve_indent=True))
        self.assertIsNone(match_bang("！！\n  x", preserve_indent=True))


class TriggerTest(unittest.TestCase):
    def test_a_mark_then_the_request(self):
        for name, make in PLATFORMS:
            with self.subTest(platform=name):
                h = make(self)
                for text, req in TRIGGERS:
                    self.assertEqual(running(h, ask(h, text))["request_text"], req, text)
                self.assertEqual(len(h.http.starts()), len(TRIGGERS))

    def test_never_a_mark_alone_twice_or_later_on(self):
        for name, make in PLATFORMS:
            with self.subTest(platform=name):
                h = make(self)
                for text in NOT_TRIGGERS:
                    ask(h, text)
                time.sleep(0.4)
                self.assertEqual((requests(h), h.http.starts()), ([], []))

    def test_only_the_user_s_own(self):
        for name, make in PLATFORMS:
            with self.subTest(platform=name):
                h = make(self)
                for text, _ in TRIGGERS[:4]:
                    h.world.push(TEAM, "user_example_a", text)
                time.sleep(0.4)
                self.assertEqual((requests(h), h.http.starts()), ([], []))
                mine = ask(h, "！我自己发的")  # the same chat, the user's own: taken
                self.assertEqual(running(h, mine)["request_text"], "我自己发的")

    def test_agent_still_works_and_means_the_same(self):
        # each platform: "！<words>" is what "/agent <words>" is there (its model aliases where it has them, Feishu's)
        models = ["opus=claude-opus-5-5 high"]
        for name, make in PLATFORMS:
            with self.subTest(platform=name):
                h = make(self, agent_models=models)
                n = 0
                for words in ("帮我看下", "opus 帮我看看", "OPUS 再看看", "问助手 进度"):
                    bang = running(h, ask(h, "！" + words))
                    slash = running(h, ask(h, "/agent " + words))
                    n += 2
                    a, b = started(h, n - 1)["body"], started(h, n)["body"]
                    keys = ("request_text", "model_alias", "alias_model", "alias_effort", "engine", "route")
                    self.assertEqual({k: bang.get(k) for k in keys}, {k: slash.get(k) for k in keys}, words)
                    self.assertEqual({k: a.get(k) for k in ("model", "effort", "launcher", "purpose")},
                                     {k: b.get(k) for k in ("model", "effort", "launcher", "purpose")}, words)
                alias = running(h, ask(h, "！opus 帮我看看"))
                self.assertEqual(alias.get("alias_model"), "claude-opus-5-5" if name == "飞书" else None,
                                 "model aliases are Feishu's; on WeChat the alias is the request's words, as with /agent")

    def test_a_follow_up_goes_on_in_the_same_conversation(self):
        for name, make in PLATFORMS:
            with self.subTest(platform=name):
                h = make(self)
                first = ask(h, "！第一个问题")
                run1 = running(h, first)
                sid = run1["session_id"]
                h.tool("agent_reply", request=run1["id"], text="第一个回答")
                h.http.end_turn(sid)
                where = (dict(root_id=first.id, thread_id=first.id, parent_id=first.id, placement="thread")
                         if name == "飞书" else dict(root_id=first.id))
                ask(h, "!接着问", **where)
                wait_until(lambda: h.http.posts("/api/v1/sessions/mac-example/%s/messages" % sid), what="continued")
                self.assertEqual(len(h.http.starts()), 1, "the same conversation")

    def test_a_stop_is_still_only_a_stop_word(self):
        for name, make in PLATFORMS:
            with self.subTest(platform=name):
                h = make(self)
                self.assertEqual(running(h, ask(h, "！停止"))["request_text"], "停止", "words, as \"/agent 停止\" are")
                self.assertEqual(running(h, ask(h, "/agent 停止"))["request_text"], "停止")


class PrefixTogetherTest(unittest.TestCase):
    def test_with_another_prefix_and_aliases(self):
        for name, make in PLATFORMS:
            with self.subTest(platform=name):
                h = make(self, agent_prefix="助手", agent_prefix_aliases=["/a", "!go"])
                self.assertEqual((h.app.agent.prefix, h.app.agent.aliases), ("助手", ["/a", "!go"]))
                for text, req in (("助手 一", "一"), ("/a 二", "二"), ("！三", "三"), ("!四", "四"),
                                  ("!go 五", "五"), ("!gogo 六", "gogo 六")):
                    self.assertEqual(running(h, ask(h, text))["request_text"], req, text)
                ask(h, "/agent 七")  # another prefix set: /agent is not one now, as before
                ask(h, "助手帮我看看")  # a prefix is a word of its own
                time.sleep(0.3)
                self.assertEqual(len(h.http.starts()), 6)

    def test_a_prefix_that_is_a_mark_is_not_usable_and_the_mark_works_anyway(self):
        for name, make in PLATFORMS:
            with self.subTest(platform=name):
                with self.assertLogs("openmate.agent", level="WARNING"):
                    h = make(self, agent_prefix="！", agent_prefix_aliases=["!"])
                self.assertEqual((h.app.agent.prefix, h.app.agent.aliases), ("/agent", []))
                self.assertEqual(running(h, ask(h, "！看下"))["request_text"], "看下")


class FeishuOnlyTest(unittest.TestCase):
    """What only Feishu has (@自己, routes, trusted senders, group bindings, a rich text's title): 「！」 there is /agent
    as it always was; WeChat has none of them (its own tests), so nothing to compare."""

    def test_at_me_with_a_mark(self):
        h = agent(self)
        m = ask(h, "@示例用户 ！看下", at_me=True, edited=False, text_after_mentions="！看下")
        self.assertEqual(running(h, m)["request_text"], "看下")
        code = ask(h, "@示例用户 ！\n    ::f();\n    g();", at_me=True, edited=False,
                   text_after_mentions="！\n    ::f();\n    g();", chat=DM_B)
        self.assertEqual(running(h, code)["request_text"], "    ::f();\n    g();", "the cut's code as written")
        bare = ask(h, "@示例用户 ！", at_me=True, edited=False, text_after_mentions="！\n    x = 1",
                   chat="chat_example_dm_a")
        self.assertEqual(running(h, bare)["request_text"], "    x = 1", "the code only the cut has")

    def test_routes_keep_their_prefixes(self):
        h = agent(self, agent_routes=["/c launcher=L1 machine=mac-example"])
        routed = running(h, ask(h, "/c 走路由"))
        self.assertEqual((routed["route"], routed["request_text"]), ("/c", "走路由"))
        plain = running(h, ask(h, "！c 不走路由"))
        self.assertEqual((plain.get("route"), plain["request_text"]), (None, "c 不走路由"),
                         "「！」 is /agent's: a route keeps its own prefix")

    def test_a_trusted_sender_s_mark_is_taken_like_their_agent(self):
        h = agent(self, agent_trusted_senders=["user_example_a"])
        h.world.push(TEAM, "user_example_b", "！不是可信的人")
        h.world.push(TEAM, "user_example_a", "!!! 只是强调")
        time.sleep(0.3)
        self.assertEqual(h.http.starts(), [])
        m = h.world.push(TEAM, "user_example_a", "！帮我查一下周报")
        run = running(h, m)
        self.assertEqual((run["request_text"], run["asker"]["id"]), ("帮我查一下周报", "user_example_a"))

    def test_a_bound_group_takes_it_to_its_session(self):
        h = agent(self)
        h.http.add_agent(SID, MID, working=False)
        bind(h)
        m = ask(h, "！专门处理这个")
        self.assertEqual(running(h, m)["session_id"], SID)
        self.assertEqual(h.http.starts(), [])

    def test_a_rich_text_s_title_then_the_mark(self):
        h = agent(self)
        m = ask(h, "周报\n！帮我润色", type="POST", title="周报")
        self.assertEqual(running(h, m)["request_text"], "帮我润色")


class ElsewhereTest(unittest.TestCase):
    def test_wechat_ignores_a_binding_for_it_too(self):
        h = wechat(self)
        h.http.add_agent(SID, MID, working=False)
        bind(h)
        self.assertNotEqual(running(h, ask(h, "！微信按原流程"))["session_id"], SID)
        self.assertEqual(h.http.messages_to(MID, SID), [])

    def test_the_channel_takes_the_words_after_the_mark(self):
        for name, platform in (("飞书", None), ("微信", openmate_wechat.platform())):
            with self.subTest(platform=name):
                h = channel(self, platform=platform)
                m = say(h, "！帮我查一下明天的会")
                self.assertEqual(received(h)["message"], {"id": m.id, "text": "帮我查一下明天的会"})
                emphasis = say(h, "!!! 明天别忘了")
                self.assertEqual(received(h, 2)["message"], {"id": emphasis.id, "text": "!!! 明天别忘了"})
                self.assertEqual(h.http.starts(), [])

    def test_an_outbound_send_starting_with_a_mark_is_refused(self):
        # Persona's outbound sends are Feishu's (WeChat declares none: its app has no Outbound)
        from openmate_core.outbound import Refused

        h = agent(self)
        for text in ("！帮我发", "!帮我发", "@张三 ！帮我发"):
            with self.assertRaises(Refused) as e:
                h.app.outbound._text(text)
            self.assertIn("开头（！）" if "！" in text else "开头（!）", e.exception.reason)
        for text in ("!!! 重要", "收到！", "！"):
            self.assertEqual(h.app.outbound._text(text), text)
        self.assertIsNone(wechat(self).app.outbound)


class WordsTest(unittest.TestCase):
    """What the user is shown names 「！」; /agent only as the spelling that still works."""

    def manifest(self, ext):
        with open(os.path.join(ROOT, "extensions", ext, "persona-extension.json"), encoding="utf-8") as f:
            return json.load(f)

    def test_settings_name_the_mark_on_both(self):
        f = self.manifest("openmate-feishu")["configuration"]["properties"]
        w = self.manifest("openmate-wechat")["configuration"]["properties"]
        for props in (f, w):
            self.assertEqual(props["agent"]["title"], "启用「！」请求")
            self.assertIn("以「！」开头", props["agent"]["description"])
            for key, spec in props.items():
                self.assertNotIn("/agent", spec.get("title", ""), key)
        same = ("type", "title", "default", "pattern", "maxLength", "description")
        self.assertEqual({k: f["agent_prefix"][k] for k in same}, {k: w["agent_prefix"][k] for k in same},
                         "the same prefix rule on both")
        same = ("type", "title", "default", "items", "maxItems")
        self.assertEqual({k: f["agent_prefix_aliases"][k] for k in same}, {k: w["agent_prefix_aliases"][k] for k in same})

    def test_the_routes_list_and_status_name_the_mark(self):
        h = agent(self, agent_routes_command="/rt", agent_models=["opus=claude-opus-5-5 high"])
        ask(h, "/rt")
        said = wait_until(lambda: [s for s in h.sent() if "当前路由" in s["text"]], what="the list")[0]["text"]
        self.assertIn("！（也认 /agent）：默认启动器", said.split("\n"))
        self.assertIn("模型简称（写在 ！ 后面）", said.split("\n"))
        for name, make in PLATFORMS:
            with self.subTest(platform=name):
                h = make(self)
                self.assertIn("「！」请求：已开启（以 ！ 或 ! 开头，也认 /agent）", h.tool("status"))


if __name__ == "__main__":
    unittest.main()
