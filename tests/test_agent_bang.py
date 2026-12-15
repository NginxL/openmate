"""「！」 in front of a message of the user's own is /agent (the user, 2026-12-15: a group's bot took "/agent …" for its
own command and answered it in the group): one full-width 「！」 or half-width "!", then words that ask something (they
start with a letter, a digit or a character of a script). Only at the start of what the user wrote there (not a rich
text's title, a card, a quote block), only one mark; the user's own messages only, never someone else's (trusted or
not); whatever agent_prefix and its aliases are. /agent still works as it did, and "！停" stops as /stop does. A send
of a tool's read back is never one. Feishu and WeChat the same: every case runs on both (PLATFORMS), and WeChat has
Feishu's prefix rule and aliases now too."""

try:  # first: every temporary directory of this run in one, removed at its end
    import _runtmp  # noqa: F401
except ImportError:  # (started by its path from elsewhere: its directory is not on the path)
    pass
import json
import os
import time
import unittest

from harness import CID, ROOT, wait_until
from openmate_core.agent import is_stop, match_bang
from test_agent import agent, ask, running, started
from test_agent_bindings import MID, SID, bind
from test_agent_engines import engines
from test_channel import SOLO, channel, received, say
from test_outbound import DM_A_OC, TEAM_OC, prepare, send, signed
from test_wechat_platform import openmate_wechat, wechat

TEAM, CHATTER = "chat_example_team", "chat_example_chatter"
DM_A, DM_B = "chat_example_dm_a", "chat_example_dm_b"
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
    ("！3 点的会改到几点", "3 点的会改到几点"),  # a digit first
    ("！@张三 帮我回他", "@张三 帮我回他"),  # an @ or a # first
    ("！#123 看下", "#123 看下"),
    # punctuation, a bracket, a quote or an emoji that is not ASCII first, with words in it
    ("！《周报》总结一下", "《周报》总结一下"),
    ("！“报告”在哪", "“报告”在哪"),
    ("！「重要」先看这个", "「重要」先看这个"),
    ("！（补充）看下", "（补充）看下"),
    ("！😂 看下", "😂 看下"),
    ("！：看下", "看下"),  # a full-width colon goes, as after /agent
    ("！ ：看下", "看下"),
    ("！：::f();", "::f();"),  # that one colon only
    ("！？看下", "？看下"),  # a full-width "？" is punctuation that is not ASCII: words after it ask (agreed, round 2)
    # emoji by fixed blocks, the same on every Python: one 3.9 does not know (U+1FAE0), one no Python has yet
    ("！\U0001fae0看下", "\U0001fae0看下"),
    ("！\U0001faff 看下", "\U0001faff 看下"),
    ("！1\ufe0f\u20e3 号会议室改到几点", "1\ufe0f\u20e3 号会议室改到几点"),  # a keycap is an emoji, words after it ask
)
# what is never a request (the user's own)
NOT_TRIGGERS = (
    "！", "!", "!!!", "！！", "！！看下", "!!! 紧急", "！!看下", "！！！大家注意",  # a mark alone, or two and more
    "! !", "! ! !", "！ ！", "！ ！看下", "！ \n ",  # nothing but marks after the mark
    "看下！", "看下 ! 这个", "a!b",  # not at the start
    "¡看下", "﹗看下", "︕看下", "❗看下", "‼看下", "ǃ看下",  # look-alikes are not the mark
    # ASCII punctuation or a symbol first (other than "@" and "#"), another exclamation mark first, or an invisible
    # character first
    "!= 和 !== 有什么区别", "![图](https://example.com/a.png) 这张图", "!?", "!? 看下", "!:看下", "！:看下", "!(看下)",
    "!.看下", "!,看下", "!;看下", "!'看下'", '!"看下"', "!<看下>", "!{看下}", "!|看下", "!\\看下", "!/看下", "!~看下",
    "!^看下", "!&看下", "!*看下", "!+1 同意", "!-看下", "!_看下", "!$看下", "!%看下", "！[捂脸]看下", "！[捂脸]",
    "！❗重要", "!‼注意", "! \u200b", "!\u200b看下",
    # another exclamation mark right after the mark, each of the six look-alikes: emphasis (agreed, round 2)
    "！❗看下", "！‼看下", "！⁉看下", "！﹗看下", "！︕看下", "！❕看下",
    # blanks that read as letters or are not seen (Hangul fillers, the braille blank), on every Python
    "！\u3164", "！\u3164看下", "！\u115f看下", "！\u1160看下", "！\uffa0看下", "！\u2800看下",
    # a keycap alone, a newer emoji alone (on every Python)
    "！1\ufe0f\u20e3", "！#\ufe0f\u20e3", "！\U0001fae0", "！\U0001faff",
    # no letter, digit or character of a script in the words, [表情] placeholders left out
    "！？", "！。。。", "！…", "！～", "！：", "！😂", "！😂😂", "！😂[捂脸]", "！《[捂脸]》", "！@", "！#", "！“”",
)
# a stop, as /stop is: the stop words after one mark, with their "/" or without
STOPS = ("！停", "!stop", "！STOP", "!停止", "！ 停", "！/stop", "!/停")


def requests(h, chat=TEAM):
    return [r for r in h.app.store.runs_in_chat(chat, 200) if r.get("kind") != "auto"]


def in_thread(name, first):
    """Where a follow-up to the request first goes on each platform: Feishu, its thread; WeChat, a quote of it (the
    message it quotes only: WeChatBackend._message sets parent_id, never a root_id)."""
    if name == "飞书":
        return dict(root_id=first.id, thread_id=first.id, parent_id=first.id, placement="thread")
    return dict(parent_id=first.id)


class MatchBangTest(unittest.TestCase):
    def test_the_rule(self):
        for text, req in TRIGGERS:
            self.assertEqual(match_bang(text), req, text)
        for text in NOT_TRIGGERS:
            self.assertIsNone(match_bang(text), text)
        self.assertEqual(match_bang("  ！看下"), "看下", "leading spaces (the caller strips them anyway)")

    def test_an_at_me_cut_keeps_its_code(self):
        self.assertEqual(match_bang("！\n    print(1)\n    g()", preserve_indent=True), "    print(1)\n    g()")
        self.assertEqual(match_bang("！ \r\n  x", preserve_indent=True), "  x")
        self.assertEqual(match_bang("！  看下", preserve_indent=True), "看下")
        self.assertIsNone(match_bang("！\n  ", preserve_indent=True))
        self.assertIsNone(match_bang("！！\n  x", preserve_indent=True))
        self.assertIsNone(match_bang("！\n    ::f();", preserve_indent=True), "a symbol first asks nothing, code or not")
        self.assertEqual(match_bang("！：\n    print(1)", preserve_indent=True), "    print(1)", "one colon goes")
        self.assertEqual(match_bang("！ ： 看下", preserve_indent=True), "看下")
        self.assertEqual(match_bang("！：::f();", preserve_indent=True), "::f();", "one colon, the code's stay")

    def test_a_stop_in_its_mark_spelling(self):
        for text in STOPS + ("/stop", "/停止", "/停", "/STOP"):
            self.assertTrue(is_stop(text), text)
        for text in ("！停一下", "！！停", "！ ！停", "!stopwatch", "停", "stop", "！", "!/", "看下 /stop", "/agent 停"):
            self.assertFalse(is_stop(text), text)


class TriggerTest(unittest.TestCase):
    def test_a_mark_then_the_request(self):
        for name, make in PLATFORMS:
            with self.subTest(platform=name):
                h = make(self)
                for text, req in TRIGGERS:
                    self.assertEqual(running(h, ask(h, text))["request_text"], req, text)
                self.assertEqual(len(h.http.starts()), len(TRIGGERS))

    def test_never_a_mark_alone_twice_later_on_or_asking_nothing(self):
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

    def test_a_follow_up_as_each_platform_reads_one(self):
        # Feishu: a reply in the request's thread goes on in its conversation. WeChat has no threads: a quote of the
        # request (parent_id only, as its backend reads one) is a request of its own in a new conversation, the same
        # for 「！」 as for /agent
        for name, make in PLATFORMS:
            for follow in ("!接着问", "/agent 接着问"):
                with self.subTest(platform=name, follow=follow):
                    h = make(self)
                    first = ask(h, "！第一个问题")
                    run1 = running(h, first)
                    sid = run1["session_id"]
                    h.tool("agent_reply", request=run1["id"], text="第一个回答")
                    h.http.end_turn(sid)
                    asked = ask(h, follow, **in_thread(name, first))
                    posts = "/api/v1/sessions/mac-example/%s/messages" % sid
                    if name == "飞书":
                        wait_until(lambda: h.http.posts(posts), what="continued")
                        self.assertEqual(len(h.http.starts()), 1, "the same conversation")
                    else:
                        self.assertEqual(running(h, asked)["request_text"], "接着问")
                        self.assertEqual(len(h.http.starts()), 2, "a conversation of its own")
                        self.assertEqual(h.http.posts(posts), [], "nothing handed to the first one")

    def test_a_stop_in_its_mark_spelling_stops_and_asks_nothing(self):
        for name, make in PLATFORMS:
            with self.subTest(platform=name):
                h = make(self)
                for word in STOPS:
                    first = ask(h, "！跑一个长任务")
                    run = running(h, first)
                    ask(h, word, **in_thread(name, first))
                    wait_until(lambda: h.app.store.run_get(run["id"])["state"] == "stopped", what="stopped: " + word)
                    self.assertEqual(h.http.posts("/api/v1/sessions/mac-example/%s/messages" % run["session_id"]), [],
                                     "not a follow-up either: " + word)
                time.sleep(0.3)
                self.assertEqual(len(requests(h)), len(STOPS), "no stop made a request of its own")
                self.assertEqual(len(h.http.starts()), len(STOPS))
                self.assertEqual(running(h, ask(h, "/agent 停止"))["request_text"], "停止", "a request, as always")
                self.assertEqual(running(h, ask(h, "！停一下再说"))["request_text"], "停一下再说")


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


class TrustedTest(unittest.TestCase):
    """agent_trusted_senders / agent_trusted_chats (Feishu) keep what they allowed before 「！」 came (the prefix, its
    aliases, the routes'); a 「！」 is only ever the user's own."""

    def test_others_never_ask_with_a_mark_trusted_or_not(self):
        h = agent(self, agent_trusted_senders=["user_example_a"], agent_trusted_chats=[CHATTER],
                  agent_prefix_aliases=["!go"], agent_routes=["/c launcher=L1 machine=mac-example"])
        h.world.push(TEAM, "user_example_a", "！帮我查一下周报")  # a trusted sender
        h.world.push(CHATTER, "user_example_c", "！帮我查一下周报")  # anyone in a trusted chat
        h.world.push(TEAM, "user_example_b", "！帮我查一下周报")  # a member who is neither
        time.sleep(0.4)
        self.assertEqual((requests(h), requests(h, CHATTER), h.http.starts()), ([], [], []))
        for chat, who, text, req, route in ((TEAM, "user_example_a", "/agent 查周报", "查周报", None),
                                            (CHATTER, "user_example_c", "/agent 查周报", "查周报", None),
                                            (TEAM, "user_example_a", "!go 查周报", "查周报", None),
                                            (TEAM, "user_example_a", "/c 走路由", "走路由", "/c")):
            run = running(h, h.world.push(chat, who, text))
            self.assertEqual((run["request_text"], run["asker"]["id"], run.get("route")), (req, who, route), text)
        self.assertEqual(running(h, ask(h, "！我自己发的"))["request_text"], "我自己发的")


class EchoTest(unittest.TestCase):
    """A tool's send read back (a confirmed matefeishu_send or _send_dm in plain text) is never the user's request:
    before its id is known (by its words, in that chat only) nor after (by its id). The user's own same words, in
    another chat meanwhile or with an id of their own afterwards, are theirs."""

    WORDS = "！今晚要改时间"

    def do(self, h, name, args, key):
        return h.c("actions.do", name=CID + name, args=args, request_id=key)

    def test_a_send_s_echo_before_and_after_its_id(self):
        h = agent(self)
        self.do(h, "_send", {"chat": TEAM, "text": self.WORDS}, "before")  # (the fixture's echo: before the answer)
        echoes = [h.sent()[-1]["id"]]
        held = []

        def hold(chat, sender, text, **kw):  # the push comes only once the send answered with the id
            m = h.world.make(chat, sender, text, **kw)
            held.append(m)
            return m

        h.world.push = hold
        try:
            self.do(h, "_send", {"chat": TEAM, "text": self.WORDS}, "after")
        finally:
            del h.world.push
        h.world.listener(held[0])
        echoes.append(held[0].id)
        for mid in echoes:
            wait_until(lambda: h.app.store.message(TEAM, mid), what="the echo kept")
        time.sleep(0.4)
        self.assertEqual((requests(h), h.http.starts()), ([], []))
        mine = ask(h, self.WORDS)  # the user's own, its id its own
        self.assertEqual(running(h, mine)["request_text"], "今晚要改时间")

    def test_a_direct_message_s_echo(self):
        h = agent(self)
        self.do(h, "_send_dm", {"user": "user_example_b", "text": "！周五评审的材料我发你了"}, "dm")
        sent = h.sent()[-1]
        self.assertEqual(sent["chat"], DM_B)
        wait_until(lambda: h.app.store.message(DM_B, sent["id"]), what="the echo kept")
        time.sleep(0.4)
        self.assertEqual((requests(h, DM_B), h.http.starts()), ([], []))

    def test_the_same_words_elsewhere_or_later_are_the_user_s(self):
        h = agent(self)
        gen = h.app.agent.own_send(TEAM, self.WORDS, kind="TEXT")  # a send of them on its way in the team group
        echo = ask(h, self.WORDS)
        elsewhere = ask(h, self.WORDS, chat=DM_A)
        self.assertEqual(running(h, elsewhere)["request_text"], "今晚要改时间", "another chat's line is the user's")
        h.app.agent.own_send(TEAM, self.WORDS, "id-of-that-send", gen=gen, kind="TEXT")
        later = ask(h, self.WORDS)
        self.assertEqual(running(h, later)["request_text"], "今晚要改时间", "the send has its id: these words are theirs")
        self.assertEqual([r["request_id"] for r in requests(h)], [later.id], "the echo itself: none")
        self.assertNotEqual(echo.id, later.id)

    def test_an_agent_reply_goes_out_and_asks_nothing(self):
        h = agent(self, agent_reply_suffix=" ")  # no AI mark at all
        run = running(h, ask(h, "！帮我回一下"))
        h.tool("agent_reply", request=run["id"], text="！注意：这个操作不可逆")
        sent = h.sent()[-1]
        self.assertIn("！注意：这个操作不可逆", sent["text"])
        wait_until(lambda: h.app.store.message(TEAM, sent["id"]), what="the echo kept")
        time.sleep(0.4)
        self.assertEqual((len(requests(h)), len(h.http.starts())), (1, 1))

    def test_the_routes_command_sent_by_a_tool_lists_nothing(self):
        h = agent(self, agent_routes_command="/rt")
        self.do(h, "_send", {"chat": TEAM, "text": "/rt"}, "rt")
        wait_until(lambda: h.app.store.message(TEAM, h.sent()[-1]["id"]), what="the echo kept")
        time.sleep(0.4)
        self.assertEqual([s for s in h.sent() if "当前路由" in s["text"]], [])
        ask(h, "/rt")
        wait_until(lambda: [s for s in h.sent() if "当前路由" in s["text"]], what="the user's own list")


class RichAndCardTest(unittest.TestCase):
    """Only the start of what the user wrote there: a rich text's title is not its start, a rich text without one
    reads with its code blocks in place, and a card's, a file's or a quote block's words are no 「！」 of the user's."""

    def test_a_title_s_prefixes_as_before_and_no_mark(self):
        h = engines(self, agent_routes=["/c launcher=L1 machine=mac-example"], agent_prefix_aliases=["!go"])
        cases = (("/cdx 检查", "cdx", None), ("/agy 检查", "agy", None), ("/c 检查", "agent", "/c"),
                 ("!go 检查", "agent", None), ("/agent 检查", "agent", None))
        for body, engine, route in cases:  # after a title "！提醒": the body's prefix, as on main
            run = running(h, ask(h, "！提醒\n" + body, type="POST", title="！提醒"))
            self.assertEqual((run["engine"], run.get("route"), run["request_text"]), (engine, route, "检查"), body)
        # a 「！」 in a rich text with a title is never one: in the title or after it (round 4)
        ask(h, "！提醒\n！检查", type="POST", title="！提醒")
        ask(h, "周报\n！帮我润色", type="POST", title="周报")
        ask(h, "！提醒\n今晚十点发版", type="POST", title="！提醒")
        ask(h, "！提醒", type="POST", title="！提醒")
        time.sleep(0.4)
        self.assertEqual(len(requests(h)), len(cases))
        # @自己 there, as Feishu's backend reads it (with a title text_after_mentions is the title and the body uncut,
        # the body's @ in it): as on main, the whole of it when no prefix starts the body; the prefix's request when one
        # does
        for chat, body, req in ((DM_A, "@示例用户 /agent 看下", "！提醒\n@示例用户 /agent 看下"),
                                (DM_B, "@示例用户 /cdx 看下", "！提醒\n@示例用户 /cdx 看下"),
                                (CHATTER, "/agent 看下 @示例用户", "看下 @示例用户")):
            text = "！提醒\n" + body
            run = running(h, ask(h, text, type="POST", title="！提醒", at_me=True, edited=False, text_after_mentions=text,
                                 chat=chat))
            self.assertEqual((run["engine"], run["request_text"]), ("agent", req), body)

    def test_a_rich_text_without_a_title_reads_as_it_shows(self):
        h = agent(self)
        # the text leaves a code block out; the backend's reading with it (text_after_mentions) has it in place
        alone = ask(h, "！", type="POST", text_after_mentions="！\n    print(1)\n    g()")
        self.assertEqual(running(h, alone)["request_text"], "    print(1)\n    g()", "「！」, then only code")
        kept = ask(h, "！检查代码", type="POST", text_after_mentions="！检查代码\n    def f():\n        pass", chat=DM_A)
        self.assertEqual(running(h, kept)["request_text"], "检查代码\n    def f():\n        pass", "its code kept")
        ask(h, "！提醒", type="POST", text_after_mentions="x = 1\n！提醒", starts_code=True, chat=DM_B)  # code first
        time.sleep(0.4)
        self.assertEqual(requests(h, DM_B), [])

    def test_a_code_block_first_holds_no_command(self):
        # its first words in a code block (starts_code): no 「！」 there; the prefixes are read in the text, which leaves
        # the code out (as on main)
        h = engines(self)
        for code in ("!ls -la", "/cdx 检查", "/agent 检查", "！看下", "/stop"):
            ask(h, "这是一个例子", type="POST", text_after_mentions=code + "\n这是一个例子", starts_code=True)
        time.sleep(0.4)
        self.assertEqual((requests(h), h.http.starts()), ([], []))
        kept = ask(h, "！检查", type="POST", text_after_mentions="！检查\n/cdx 检查")  # code after the line: its own
        self.assertEqual(running(h, kept)["request_text"], "检查\n/cdx 检查")

    def test_cards_files_and_quote_blocks_are_no_mark_of_the_user_s(self):
        for name, make in PLATFORMS:
            with self.subTest(platform=name):
                h = make(self)
                ask(h, "！告警\n要下雨", type="CARD")
                ask(h, "！转述", type="FILE")
                ask(h, "！转述一下\n我的看法", type="POST", starts_quoted=True)
                ask(h, "周报\n！转述一下", type="POST", title="周报", starts_quoted=True)
                time.sleep(0.4)
                self.assertEqual((requests(h), h.http.starts()), ([], []))
                self.assertEqual(running(h, ask(h, "！看下", type="POST"))["request_text"], "看下", "the user's own POST")


class CarefulMarkTest(unittest.TestCase):
    """「！」 is read only in a plain text (TEXT), or in a rich text without a title whose first words are the user's
    own typing (round 4); never in one with a title, one that starts with a typed @, a quote block or a code block, a
    card or a file."""

    def test_where_a_mark_is_read(self):
        h = agent(self)
        taken = (dict(text="！看下"),  # a plain text
                 dict(text="！看下", type="POST", text_after_mentions="！看下"),  # a rich text, its first words
                 dict(text="@同事 ！看下", type="POST", text_after_mentions="！看下"),  # after a real @ of someone
                 dict(text="@示例用户 ！看下", at_me=True, edited=False, text_after_mentions="！看下"),  # a real @ of me
                 dict(text="@示例用户 ！看下", type="POST", at_me=True, edited=False, text_after_mentions="！看下"))
        for n, kw in enumerate(taken):
            m = ask(h, chat=(TEAM, DM_A, DM_B, CHATTER, TEAM)[n], **kw)
            self.assertEqual(running(h, m)["request_text"], "看下", kw)
        before = len(h.http.starts())
        for kw in (dict(text="周报\n！看下", type="POST", title="周报"),  # a title
                   dict(text="！看下", type="POST", title="！看下"),
                   dict(text="@旧称 ！看下", type="POST", text_after_mentions="@旧称 ！看下"),  # a typed @ first
                   dict(text="@旧称 ！看下", text_after_mentions="@旧称 ！看下"),  # (a TEXT the backend cut)
                   dict(text="@旧称 ！看下"),  # (a TEXT not cut: an @ first, real or typed, not known)
                   dict(text="！看下", type="POST", starts_quoted=True),  # a quote block first
                   dict(text="看下", type="POST", text_after_mentions="！看下\n看下", starts_code=True),  # code first
                   dict(text="！看下", type="CARD"), dict(text="！看下", type="FILE")):
            ask(h, **kw)
        time.sleep(0.4)
        self.assertEqual(len(h.http.starts()), before)

    def test_wechat_a_typed_at_first_takes_no_mark(self):
        h = wechat(self)
        ask(h, "@旧称 ！看下")  # no real @ there (mark_view keeps a typed "@x")
        time.sleep(0.4)
        self.assertEqual(h.http.starts(), [])
        self.assertEqual(running(h, ask(h, "！看下"))["request_text"], "看下")


class MarkAfterPrefixesTest(unittest.TestCase):
    def test_an_alias_set_comes_before_a_mark_stop(self):
        h = agent(self, agent_prefix_aliases=["!停"])  # "!停" an alias: a request of its own, as on main
        first = ask(h, "！跑一个长任务")
        run = running(h, first)
        ask(h, "!停", **in_thread("飞书", first))
        time.sleep(0.5)
        self.assertNotEqual(h.app.store.run_get(run["id"])["state"], "stopped")

    def test_a_stop_after_someone_else_s_name_with_a_space(self):
        # a real @ of someone else ("@Jane Doe", not the user): /stop after it reads as main read it (no stop)
        h = agent(self)
        first = ask(h, "！跑一个长任务")
        run = running(h, first)
        ask(h, "@Jane Doe /stop", type="POST", text_after_mentions="/stop", **in_thread("飞书", first))
        time.sleep(0.5)
        self.assertNotEqual(h.app.store.run_get(run["id"])["state"], "stopped")


class RoundFiveTest(unittest.TestCase):
    """astra's four tables of round 4, line by line."""

    def taken(self, h, m):
        return h.app.store.seen_has("agent:%s:%s" % (m.chat_id, m.id))

    def test_an_alias_after_a_real_at_of_myself(self):
        # table 1: aliases "!停" and "!go"; each @ a real one of the user's, cut where the backend cut it. As on main:
        # the alias's request, read in the cut, before any 「！」
        h = agent(self, agent_prefix_aliases=["!停", "!go"])
        for text, kw in (("@示例用户!停", {}), ("@示例用户!停", dict(type="POST")), ("@Jane Doe !停", {}),
                         ("@示例用户 !停", {})):
            first = ask(h, "/agent 跑一个长任务")
            run = running(h, first)
            m = ask(h, text, at_me=True, edited=False, text_after_mentions="!停", **dict(kw, **in_thread("飞书", first)))
            wait_until(lambda: self.taken(h, m), what="taken: %r" % text)
            time.sleep(0.3)
            self.assertNotEqual(h.app.store.run_get(run["id"])["state"], "stopped", text)
        go = ask(h, "@示例用户!go 查单", at_me=True, edited=False, text_after_mentions="!go 查单", chat=DM_A)
        self.assertEqual(running(h, go)["request_text"], "查单")

    def test_an_alias_after_a_real_at_of_myself_in_the_channel(self):
        # the same five lines in the channel's chat (round 5's review): as on main, the line as said, never a 「！」 read
        # over the alias; with a request from before running, without one, and with a /cdx one running there
        rows = (("@示例用户!停", "!停", {}, ["@示例用户!停"]), ("@示例用户!停", "!停", dict(type="POST"), ["@示例用户!停"]),
                ("@Jane Doe !停", "!停", {}, ["@Jane Doe !停"]), ("@示例用户 !停", "!停", {}, []),
                ("@示例用户!go 查单", "!go 查单", {}, ["@示例用户!go 查单"]))
        for text, cut, kw, handed in rows:
            with self.subTest(text=text, kw=kw):
                c = channel(self, agent_prefix_aliases=["!停", "!go"])
                old, where = self.old_request(c)
                say(c, text, at_me=True, edited=False, text_after_mentions=cut, **dict(kw, **where))
                time.sleep(0.5)
                self.assertEqual(c.app.store.run_get(old["id"])["state"], "running")
                self.assertEqual([r["message"].get("text") for r in c.hub.received], handed)
                c2 = channel(self, agent_prefix_aliases=["!停", "!go"])  # no request from before: no /stop either
                say(c2, text, at_me=True, edited=False, text_after_mentions=cut, **kw)
                time.sleep(0.4)
                self.assertNotIn("/stop", [r["message"].get("text") for r in c2.hub.received])
        c = channel(self, agent_prefix_aliases=["!停", "!go"], agent_cdx=True)  # a /cdx request running there
        first = say(c, "/cdx 查订单")
        run = running(c, first)
        say(c, "@示例用户!停", at_me=True, edited=False, text_after_mentions="!停", root_id=first.id,
            thread_id=first.id, parent_id=first.id, placement="thread")
        time.sleep(0.5)
        self.assertEqual(c.app.store.run_get(run["id"])["state"], "running")

    def test_an_empty_code_block_and_a_stop(self):
        # table 4: "！停" with a code block of spaces or a line break: its words read "！停", the block is there
        h = agent(self)
        for code in (" ", "\n"):
            first = ask(h, "/agent 跑一个长任务")
            run = running(h, first)
            ask(h, "！停", type="POST", text_after_mentions="！停", has_code=True, **in_thread("飞书", first))
            time.sleep(0.4)
            self.assertEqual(h.app.store.run_get(run["id"])["state"], "running", repr(code))
        c = channel(self)
        old = self.old_request(c)
        say(c, "！停", type="POST", text_after_mentions="！停", has_code=True, **old[1])
        time.sleep(0.5)
        self.assertEqual(c.app.store.run_get(old[0]["id"])["state"], "running")
        self.assertNotIn("/stop", [r["message"].get("text") for r in c.hub.received])

    def old_request(self, c):
        """A request asked in a thread of the channel's chat before it was one (test_channel's way): (run, where)."""
        root = c.world.push(SOLO, "user_example_a", "这周的事")
        old = c.app.agent._new_run({"chat_id": SOLO, "id": root.id}, "以前的请求", time.time())
        old["state"] = "running"
        c.app.store.run_put(old)
        return old, dict(root_id=root.id, parent_id=root.id, placement="thread")

    def test_a_stop_word_after_a_full_width_colon(self):
        # table 2: "！：" then a code block "/stop" or "/停", and a plain "！：/stop": no stop, and no "/stop" handed on
        for name, platform in (("飞书", None), ("微信", openmate_wechat.platform())):
            for text, kw in (("！：", dict(type="POST", text_after_mentions="！：\n/stop")),
                             ("！：", dict(type="POST", text_after_mentions="！：\n/停")), ("！：/stop", {})):
                if name == "微信" and kw:
                    continue  # (no rich text on WeChat)
                with self.subTest(platform=name, text=text, kw=kw):
                    c = channel(self, platform=platform)
                    old, where = self.old_request(c)
                    say(c, text, **dict(kw, **where))
                    time.sleep(0.5)
                    self.assertEqual(c.app.store.run_get(old["id"])["state"], "running")
                    self.assertNotIn("/stop", [r["message"].get("text") for r in c.hub.received])
                    self.assertNotIn("/停", [r["message"].get("text") for r in c.hub.received])
        h = agent(self)  # in a chat of its own too: no stop, and no request "/stop"
        first = ask(h, "/agent 跑一个长任务")
        run = running(h, first)
        ask(h, "！：/stop", **in_thread("飞书", first))
        time.sleep(0.5)
        self.assertEqual(h.app.store.run_get(run["id"])["state"], "running")
        self.assertEqual([r for r in requests(h) if r["request_text"].strip() == "/stop"], [])

    def test_sends_of_ours_when_a_restart_makes_their_chat_the_channel_s(self):
        # table 3: sent as the user before a restart that made their chat the channel's (no channel record of them):
        # by their ids in the send journal they are ours, never a line of the user's, a request or a stop
        h = agent(self)
        first = ask(h, "/agent 跑一个长任务")
        run = running(h, first)
        held = []

        def hold(chat, sender, text, **kw):
            m = h.world.make(chat, sender, text, **kw)
            held.append(m)
            return m

        h.world.push = hold
        try:
            h.c("actions.do", name=CID + "_send", args={"chat": TEAM, "text": "！周会改时间"}, request_id="r-plain")
            h.c("actions.do", name=CID + "_send", args={"chat": TEAM, "text": "！停", "reply_to": first.id},
                request_id="r-stop")
        finally:
            del h.world.push
        h2 = h.restart(config=dict(h.config, channel_chat=TEAM))
        h2.wait_ok()
        self.assertEqual(h2.app.channel.chat(), TEAM)
        for m in held:
            h2.world.listener(m)
        for m in held:
            wait_until(lambda: h2.app.store.message(TEAM, m.id), what="the echo kept")
        time.sleep(0.5)
        self.assertEqual(h2.app.store.run_get(run["id"])["state"], "running")
        self.assertEqual(h2.hub.received, [])


class AsOnMainTest(unittest.TestCase):
    """The prefixes and /stop read as 4e837ec read them, line by line (astra's four tables, round 3): a 「！」 reads its
    own careful way and changes none of them. Each line as Feishu's backend reads it: a rich text's text leaves its
    code blocks out (a quote block's words in), text_after_mentions has them in place (with a title: the title and the
    body uncut; without one: cut after the real @ elements)."""

    def running_one(self, h):
        first = ask(h, "/agent 跑一个长任务", chat=CHATTER)
        return first, running(h, first)

    def in_its_thread(self, first):
        return dict(root_id=first.id, thread_id=first.id, parent_id=first.id, placement="thread", chat=CHATTER)

    def lists(self, h):
        return [s for s in h.sent() if "当前路由" in s["text"]]

    def test_a_title_then_a_typed_at_then_code_or_a_quote(self):
        h = engines(self, agent_routes=["/c launcher=L1 machine=mac-example"], agent_routes_command="/rt")
        for block, quote in (("/agent 检查", True), ("/cdx 检查", False), ("/c 检查", False), ("/rt", True)):
            ask(h, "周报\n@types/node" + ("\n" + block if quote else ""), type="POST", title="周报",
                text_after_mentions="周报\n@types/node\n" + block)
        time.sleep(0.4)
        self.assertEqual((requests(h), h.http.starts(), self.lists(h)), ([], [], []), "no request, no list")
        first, run = self.running_one(h)
        ask(h, "周报\n@types/node", type="POST", title="周报", text_after_mentions="周报\n@types/node\n/stop",
            **self.in_its_thread(first))
        time.sleep(0.5)
        self.assertEqual(h.app.store.run_get(run["id"])["state"], "running", "a code block's /stop: no stop")

    def test_a_stop_word_in_a_code_block_stops_nothing(self):
        h = agent(self)
        first, run = self.running_one(h)
        ask(h, "！", type="POST", text_after_mentions="！\nstop", **self.in_its_thread(first))
        time.sleep(0.5)
        self.assertEqual(h.app.store.run_get(run["id"])["state"], "running")
        self.assertEqual([r["request_id"] for r in requests(h, CHATTER)], [first.id], "and no request: as on main")
        for said, shown, handed in (("/agent", "/agent\n/stop", []), ("！", "！\n停", ["！"])):  # the channel
            c = channel(self)
            root = c.world.push(SOLO, "user_example_a", "这周的事")
            old = c.app.agent._new_run({"chat_id": SOLO, "id": root.id}, "以前的请求", time.time())
            old["state"] = "running"
            c.app.store.run_put(old)
            say(c, said, type="POST", text_after_mentions=shown, root_id=root.id, parent_id=root.id, placement="thread")
            time.sleep(0.5)
            self.assertEqual(c.app.store.run_get(old["id"])["state"], "running", said)
            self.assertEqual([r["message"].get("text") for r in c.hub.received], handed, "as on main: %r" % said)

    def test_a_title_that_is_an_at_word(self):
        h = agent(self)
        for n, (title, body, kw) in enumerate((("@types/node", "/agent 查订单", {}), ("@全员", "/agent 查订单", {}),
                                               ("@全员", "@示例用户 /agent 查订单", dict(at_me=True, edited=False)),
                                               ("@甲 @乙", "/agent 查订单", {}), ("@甲 周报", "/agent 查订单", {}))):
            text = title + "\n" + body
            m = ask(h, text, type="POST", title=title, text_after_mentions=text, chat=(TEAM, DM_A, DM_B, TEAM, DM_A)[n],
                    **kw)
            self.assertEqual(running(h, m)["request_text"], "查订单", title)
        first, run = self.running_one(h)
        ask(h, "@全员\n/stop", type="POST", title="@全员", text_after_mentions="@全员\n/stop", **self.in_its_thread(first))
        wait_until(lambda: h.app.store.run_get(run["id"])["state"] == "stopped", what="stopped")

    def test_a_typed_at_first_in_a_rich_text_without_a_title(self):
        h = engines(self, agent_routes=["/c launcher=L1 machine=mac-example"], agent_routes_command="/rt")
        for n, (text, shown, engine, route, req) in enumerate((
                ("@同事 /agent 查订单", "/agent 查订单", "agent", None, "查订单"),  # a real @ of someone
                ("@同事 @旧称 /agent 查订单", "@旧称 /agent 查订单", "agent", None, "查订单"),  # then a typed one
                ("@旧称 /agent 查订单", "@旧称 /agent 查订单", "agent", None, "查订单"),  # a typed one only
                ("@同事 @旧称 /c 查", "@旧称 /c 查", "agent", "/c", "查"),
                ("@同事 @旧称 /cdx 查", "@旧称 /cdx 查", "cdx", None, "查"))):
            m = ask(h, text, type="POST", text_after_mentions=shown, chat=(TEAM, DM_A, DM_B, TEAM, DM_A)[n])
            run = running(h, m)
            self.assertEqual((run["engine"], run.get("route"), run["request_text"]), (engine, route, req), text)
        ask(h, "@同事 @旧称 /rt", type="POST", text_after_mentions="@旧称 /rt")
        wait_until(lambda: self.lists(h), what="the routes list")
        first, run = self.running_one(h)
        ask(h, "@同事 @旧称 /stop", type="POST", text_after_mentions="@旧称 /stop", **self.in_its_thread(first))
        wait_until(lambda: h.app.store.run_get(run["id"])["state"] == "stopped", what="stopped")


class StopSourceTest(unittest.TestCase):
    """A stop is read where a request is (AgentRunner.lead): never in a card, a quote block, a title or a code block
    a line starts with; a rich text's after its title, and after a real @ of the user where the backend cut it."""

    def test_where_a_stop_is_read(self):
        h = agent(self)
        for text, kw in (("！停", dict(type="CARD")), ("！停", dict(type="POST", starts_quoted=True)),
                         ("！停", dict(type="POST", title="！停")), ("周报\n！停", dict(type="POST", title="周报")),
                         ("！停", dict(type="POST", text_after_mentions="x = 1\n！停", starts_code=True)),
                         ("@旧称 ！停", dict(type="POST", text_after_mentions="@旧称 ！停")),  # a typed @ first
                         ("！停", dict(type="POST", text_after_mentions="！停\nx = 1")),  # a code block after it
                         ("！", dict(type="POST", text_after_mentions="！\nstop")),  # its stop word in a code block
                         ("！", dict(type="POST", text_after_mentions="！\n/stop")),
                         ("！停", dict(type="POST", text_after_mentions="！停", has_code=True))):  # an empty code block
            first = ask(h, "！跑一个长任务")
            run = running(h, first)
            ask(h, text, **dict(kw, **in_thread("飞书", first)))
            time.sleep(0.4)
            self.assertNotEqual(h.app.store.run_get(run["id"])["state"], "stopped", "no stop: %r %r" % (text, kw))
        stops = []
        for text, kw in (("！停", dict(type="POST")), ("！停", dict(type="POST", text_after_mentions="！停")),
                         ("@Jane Doe ！停", dict(type="POST", text_after_mentions="！停", at_me=True, edited=False)),
                         ("@示例用户！停", dict(type="POST", text_after_mentions="！停", at_me=True, edited=False))):
            first = ask(h, "！再跑一个")
            run = running(h, first)
            stops.append(ask(h, text, **dict(kw, **in_thread("飞书", first))).id)
            wait_until(lambda: h.app.store.run_get(run["id"])["state"] == "stopped", what="stopped: %r" % text)
        time.sleep(0.3)
        self.assertEqual([r for r in requests(h) if r["request_id"] in stops], [], "no stop made a request of its own")


class HeldBackTest(unittest.TestCase):
    """A line the service held back (blocked), or a live reading that could not be decoded, is read as no command and
    no stop, whatever an earlier or a later reading of it says: by /agent, by the stop, by the channel."""

    def ingest(self, h, n, first, then, chat=TEAM):
        from openmate_core.backend import Message

        kw = dict(id="m-held-%d" % n, chat_id=chat, position=9100 + n, sender_id=h.world.me.id, mine=True,
                  at=time.time())
        h.app.ingest([Message(**dict(kw, **first))], live=False)  # a catch-up first
        h.app.ingest([Message(**dict(kw, **then))], live=True)  # then its first live reading

    def test_no_stop_in_a_line_held_back(self):
        h = agent(self)
        first = ask(h, "！跑一个长任务")
        run = running(h, first)
        self.ingest(h, 1, dict(text="[消息被拦截]", type="POST", blocked=True),
                    dict(text="！停", type="POST", text_after_mentions="！停", root_id=first.id, thread_id=first.id,
                         parent_id=first.id, placement="thread"))
        time.sleep(0.5)
        self.assertEqual((h.app.store.run_get(run["id"])["state"], len(requests(h))), ("running", 1))

    def test_nothing_in_a_reading_not_decoded(self):
        h = agent(self)
        # an earlier reading kept its words; the live one could not decode it: where its words start is not known
        self.ingest(h, 2, dict(text="！转述一下", type="POST"), dict(text="", type="POST", unreadable=True))
        time.sleep(0.4)
        self.assertEqual((requests(h), h.http.starts()), ([], []))

    def test_no_prefix_and_no_stop_in_a_reading_not_decoded(self):
        # an earlier reading kept "/agent 查一下" (or "/stop"); the live one could not decode it: none is read
        h = agent(self)
        self.ingest(h, 6, dict(text="/agent 查一下"), dict(text="", unreadable=True))
        first = ask(h, "！跑一个长任务")
        run = running(h, first)
        where = dict(root_id=first.id, thread_id=first.id, parent_id=first.id, placement="thread")
        self.ingest(h, 7, dict(text="/stop", **where), dict(text="", unreadable=True, **where))
        time.sleep(0.5)
        self.assertEqual([r["request_id"] for r in requests(h)], [first.id])
        self.assertEqual(h.app.store.run_get(run["id"])["state"], "running")

    def test_no_routes_list_and_no_channel_command_in_a_reading_not_decoded(self):
        h = agent(self, agent_routes_command="/rt")
        self.ingest(h, 4, dict(text="/rt"), dict(text="", unreadable=True))
        time.sleep(0.4)
        self.assertEqual([s for s in h.sent() if "当前路由" in s["text"]], [])
        c = channel(self)
        self.ingest(c, 5, dict(text="/agent 帮我查"), dict(text="", unreadable=True), chat=SOLO)
        self.assertEqual(received(c)["message"]["text"], "/agent 帮我查", "as kept: no prefix read off")

    def test_the_channel_takes_no_command_in_one_held_back(self):
        h = channel(self)
        self.ingest(h, 3, dict(text="[消息被拦截]", type="POST", blocked=True),
                    dict(text="！停", type="POST", text_after_mentions="！停"), chat=SOLO)
        self.assertEqual(received(h)["message"]["text"], "[消息被拦截]", "as kept, never a stop")


class RestartEchoTest(unittest.TestCase):
    """A send of ours read back after a restart (what the agent kept in memory of it is gone): its id is in the send
    journal, so it is no request, no stop and no routes list; the user's own same words after it are theirs."""

    def test_a_send_s_first_echo_after_a_restart_asks_nothing(self):
        h = agent(self, agent_routes_command="/rt")
        held = []

        def hold(chat, sender, text, **kw):  # the pushes come only after the restart
            m = h.world.make(chat, sender, text, **kw)
            held.append(m)
            return m

        h.world.push = hold
        try:
            h.c("actions.do", name=CID + "_send", args={"chat": TEAM, "text": "！今晚要改时间"}, request_id="r-send")
            h.c("actions.do", name=CID + "_send_dm", args={"user": "user_example_b", "text": "！周五评审"},
                request_id="r-dm")
            h.c("inbox.reply", thread=DM_A, text="！回复通知")
            h.c("actions.do", name=CID + "_send", args={"chat": TEAM, "text": "/rt"}, request_id="r-rt")
        finally:
            del h.world.push
        self.assertEqual([m.chat_id for m in held], [TEAM, DM_B, DM_A, TEAM])
        h2 = h.restart()
        h2.wait_ok()
        for m in held:
            h2.world.listener(m)
        for m in held:
            wait_until(lambda: h2.app.store.message(m.chat_id, m.id), what="the echo kept")
        time.sleep(0.4)
        self.assertEqual((h2.http.starts(), [s for s in h2.sent() if "当前路由" in s["text"]]), ([], []))
        for chat in (TEAM, DM_B, DM_A):
            self.assertEqual(requests(h2, chat), [], chat)
        mine = ask(h2, "！今晚要改时间")  # the user's own, its id its own
        self.assertEqual(running(h2, mine)["request_text"], "今晚要改时间")


class FeishuOnlyTest(unittest.TestCase):
    """What only Feishu has (@自己, routes, group bindings, a rich text's title): 「！」 there is /agent as it always
    was; WeChat has none of them (its own tests), so nothing to compare."""

    def test_at_me_with_a_mark(self):
        h = agent(self)
        m = ask(h, "@示例用户 ！看下", at_me=True, edited=False, text_after_mentions="！看下")
        self.assertEqual(running(h, m)["request_text"], "看下")
        code = ask(h, "@示例用户 ！\n    print(1)\n    g()", at_me=True, edited=False,
                   text_after_mentions="！\n    print(1)\n    g()", chat=DM_B)
        self.assertEqual(running(h, code)["request_text"], "    print(1)\n    g()", "the cut's code as written")
        bare = ask(h, "@示例用户 ！", at_me=True, edited=False, text_after_mentions="！\n    x = 1", chat=DM_A)
        self.assertEqual(running(h, bare)["request_text"], "    x = 1", "the code only the cut has")
        symbol = ask(h, "@示例用户 ！\n    ::f();", at_me=True, edited=False, text_after_mentions="！\n    ::f();",
                     chat=CHATTER)
        self.assertEqual(running(h, symbol)["request_text"], "！\n    ::f();",
                         "@自己 asks anyway; a mark that asks nothing of its own stays in its words")

    def test_routes_keep_their_prefixes(self):
        h = agent(self, agent_routes=["/c launcher=L1 machine=mac-example"])
        routed = running(h, ask(h, "/c 走路由"))
        self.assertEqual((routed["route"], routed["request_text"]), ("/c", "走路由"))
        plain = running(h, ask(h, "！c 不走路由"))
        self.assertEqual((plain.get("route"), plain["request_text"]), (None, "c 不走路由"),
                         "「！」 is /agent's: a route keeps its own prefix")

    def test_a_bound_group_takes_it_to_its_session(self):
        h = agent(self)
        h.http.add_agent(SID, MID, working=False)
        bind(h)
        m = ask(h, "！专门处理这个")
        self.assertEqual(running(h, m)["session_id"], SID)
        self.assertEqual(h.http.starts(), [])

    def test_a_rich_text_with_a_title_takes_no_mark(self):
        h = agent(self)
        ask(h, "周报\n！帮我润色", type="POST", title="周报")  # round 4: never a 「！」 in a rich text with a title
        time.sleep(0.4)
        self.assertEqual(h.http.starts(), [])
        m = ask(h, "周报\n/agent 帮我润色", type="POST", title="周报")  # its prefix after the title, as always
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
                h = channel(self, platform=platform, agent_prefix_aliases=["!go"])
                m = say(h, "！帮我查一下明天的会")
                self.assertEqual(received(h)["message"], {"id": m.id, "text": "帮我查一下明天的会"})
                emphasis = say(h, "!!! 明天别忘了")
                self.assertEqual(received(h, 2)["message"], {"id": emphasis.id, "text": "!!! 明天别忘了"})
                alias = say(h, "!go 五")  # an alias set is read before the mark, as in any other chat
                self.assertEqual(received(h, 3)["message"], {"id": alias.id, "text": "五"})
                stop = say(h, "！停")
                self.assertEqual(received(h, 4)["message"], {"id": stop.id, "text": "/stop"}, "a stop, as /stop")
                slash = say(h, "！/stop")
                self.assertEqual(received(h, 5)["message"], {"id": slash.id, "text": "/stop"})
                self.assertEqual(h.http.starts(), [])

    def test_the_channel_reads_a_line_where_agent_does(self):
        h = channel(self)
        say(h, "！转述一下", type="POST", starts_quoted=True)
        self.assertEqual(received(h)["message"]["text"], "！转述一下", "what was quoted: as said")
        say(h, "！提醒\n正文", type="POST", title="！提醒")
        self.assertEqual(received(h, 2)["message"]["text"], "！提醒\n正文", "a title: as said")
        say(h, "！检查代码", type="POST", text_after_mentions="！检查代码\n    x = 1")
        self.assertEqual(received(h, 3)["message"]["text"], "检查代码\n    x = 1", "its code kept")
        say(h, "！", type="POST", text_after_mentions="！\n    x = 1")
        self.assertEqual(received(h, 4)["message"]["text"], "    x = 1")
        say(h, "！停", type="CARD")
        self.assertNotEqual(received(h, 5)["message"].get("text"), "/stop", "a card's words are no stop")


class OutboundTest(unittest.TestCase):
    """Persona's outbound sends (Feishu's; WeChat declares none: its app has no Outbound): a text whose echo OpenMate
    would take as the user's command is refused, a 「！」 one only where it would be taken (/agent switched on, or the
    channel's chat), and only one that asks something by the same rule."""

    def refused(self, h, text, chat=TEAM):
        from openmate_core.outbound import Refused

        try:
            h.app.outbound._text(text, chat)
        except Refused as e:
            return e.reason
        return None

    def test_a_mark_that_asks_is_refused_while_agent_is_on(self):
        h = agent(self, agent_prefix_aliases=["!go"])
        for text in ("！帮我发", "!帮我发", "@张三 ！帮我发", "！停", "！/stop", "!go 帮我发", "！@张三 帮我回他",
                     "！#123 看下", "！《周报》总结一下", "！：看下", "！😂 看下"):
            self.assertIn("命令开头", self.refused(h, text) or "", text)
        self.assertIn("开头（！）", self.refused(h, "！帮我发"))
        self.assertIn("开头（!）", self.refused(h, "!帮我发"))
        self.assertIn("开头（!go）", self.refused(h, "!go 帮我发"), "the alias, read before the mark")
        for text in ("!!! 重要", "收到！", "！", "！？", "!= 和 !== 有什么区别", "![图](https://example.com/a.png)", "！[捂脸]",
                     "!:看下", "！😂", "！ ！看下", "！@"):
            self.assertIsNone(self.refused(h, text), text)
        self.assertIsNone(wechat(self).app.outbound)

    def test_with_agent_off_it_goes_unless_the_chat_is_the_channel_s(self):
        h = agent(self, agent=False)
        for text in ("！今晚要改时间", "！停", "！/stop"):
            self.assertIsNone(self.refused(h, text), text)
        for text in ("/agent 帮我看看", "/stop", "/停"):  # as always
            self.assertIn("命令开头", self.refused(h, text) or "", text)
        c = channel(self, agent=False)
        self.assertIn("命令开头", self.refused(c, "！今晚要改时间", SOLO) or "", "the channel takes it, /agent on or off")
        self.assertIsNone(self.refused(c, "！今晚要改时间", TEAM))

    def test_on_a_member_hub_it_is_refused_too(self):
        h = agent(self)
        h.app.agent.enabled = False  # a member hub: this one's /agent is off, the center's reads the same chat
        self.assertIn("命令开头", self.refused(h, "！今晚要改时间") or "")

    def test_prepare_and_send_with_agent_off(self):
        # through the protocol: the chat each passes on decides it (the channel's: refused; another: it goes)
        h = signed(self, config={"agent": False, "channel_chat": TEAM})
        self.assertTrue(prepare(h, target=TEAM_OC, text="！今晚要改时间")["options"][0].get("disabled"))
        self.assertFalse(prepare(h, target=DM_A_OC, text="！今晚要改时间")["options"][0].get("disabled"))
        self.assertEqual(send(h, target=TEAM_OC, text="！今晚要改时间", request_key="to-channel")["outcome"], "refused")
        self.assertEqual(send(h, target=DM_A_OC, text="！今晚要改时间", request_key="to-dm")["outcome"], "sent")

    def test_the_option_as_the_hub_sees_it(self):
        for on, disabled in ((True, True), (False, False)):
            with self.subTest(agent=on):
                h = signed(self, config={"agent": on})
                opt = prepare(h, target=TEAM_OC, text="！今晚要改时间")["options"][0]
                self.assertEqual(bool(opt.get("disabled")), disabled)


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

    def test_the_trusted_settings_say_the_mark_is_the_user_s_own(self):
        f = self.manifest("openmate-feishu")["configuration"]["properties"]
        for key in ("agent_trusted_senders", "agent_trusted_chats"):
            self.assertNotIn("！", f[key]["title"], key)
            self.assertIn("「！」只认你自己发的", f[key]["description"], key)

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
                h = make(self, agent_prefix_aliases=["/a", "!go"])
                self.assertIn("「！」请求：已开启（以 ！ 或 ! 开头，也认 /agent、/a、!go）", h.tool("status"))


if __name__ == "__main__":
    unittest.main()
