"""Persona's tone cards on Feishu (tone.py): /agent and 自动代答 resolve the place they answer at once per prompt
(style.resolve), end the prompt with the card's block, and say in each reply's sent-as-user row that a model wrote it
and with which card. Without a card, with a hub that has no style.resolve, or when the call fails or is late, the
prompt is what it was. WeChat asks nothing and records as before."""

try:  # first: every temporary directory of this run in one, removed at its end
    import _runtmp  # noqa: F401
except ImportError:  # (started by its path from elsewhere: its directory is not on the path)
    pass
import json
import os
import time
import unittest
from datetime import datetime

from harness import ROOT, Harness, HubSideError, wait_until
from openmate_core import tone
from openmate_core.backend import Chat
from test_agent import SUFFIX, agent, ask, running, started
from test_agent_bindings import MID, SID, bind
from test_wechat_platform import openmate_wechat

TEAM, DM, BIG = "chat_example_team", "chat_example_dm_a", "chat_example_chatter"
NEW_DM, NEW_GROUP = "chat_example_dm_new", "chat_example_group_new"
BLOCK = "<tone-card>\n写得随意一点，像跟熟人说话。\n</tone-card>"
CARD = {"id": "card_casual", "version": 3, "name": "随意"}
TONED = "按最后的语气卡"
SHORT_WORDS = ("简短", "像我平时")


def resolution(card=True, **over):
    res = {"revision": 4, "surface": "channel_reply", "speaker": "owner", "level": "setting" if card else "none",
           "setting": "familiar"}
    if card:
        res.update(card=dict(card if isinstance(card, dict) else CARD), block=BLOCK)
    res.update(over)
    return res


def toned(test, answer=None, reach="internal", caps=("style_cards",), **cfg):
    """A Feishu program against a hub with tone cards; answer: params → the resolution (a card by default)."""
    h = agent(test, hub_capabilities=list(caps), **cfg)
    h.hub.style = answer or (lambda params: resolution())
    for chat in h.world.chats.values():
        chat.reach = reach
    return h


def prompt_of(h, n=1):
    return started(h, n)["body"]["prompt"]


def plain_prompt(test, text, chat=TEAM, **cfg):
    """The same request's prompt from a program whose hub has no tone cards, ids replaced."""
    h = agent(test, **cfg)
    msg = ask(h, text, chat=chat)
    return _neutral(prompt_of(h), running(h, msg), msg)


def _neutral(prompt, run, msg):
    import re
    prompt = prompt.replace(run["id"], "RUN").replace(msg.id, "MSG")
    return re.sub(r"时间 \d\d-\d\d \d\d:\d\d", "时间 T", re.sub(r"\[\d\d-\d\d \d\d:\d\d\]|\d\d-\d\d \d\d:\d\d", "T", prompt))


class PlaceTest(unittest.TestCase):
    def test_a_group_and_a_direct_chat(self):
        group = tone.place("lark", {"kind": "group", "members": 5}, "c1", "u1", "internal")
        self.assertEqual(group, {"surface": "channel_reply", "channel": "lark", "audience": "group", "conversation": "lark:c1",
                                 "signals": {"chat": "group", "members": 5, "reach": "internal"}})
        self.assertEqual(tone.place("lark", {"kind": "group", "topic": True, "members": 0}, "c1")["signals"], {"chat": "topic"})
        dm = tone.place("lark", {"kind": "dm"}, "c2", "u1", "external")
        self.assertEqual(dm, {"surface": "channel_reply", "channel": "lark", "audience": "contact", "conversation": "lark:c2",
                              "contact": "lark:u1", "signals": {"chat": "direct", "reach": "external"}})
        self.assertNotIn("contact", tone.place("lark", {"kind": "dm"}, "c2", ""), "the chat with oneself: nobody")
        self.assertNotIn("reach", tone.place("lark", {"kind": "dm"}, "c2", "u1", "")["signals"], "not read: not said")
        self.assertEqual(tone.place("lark", None, "c3"), {"surface": "channel_reply", "channel": "lark", "audience": "group",
                                                          "conversation": "lark:c3"})

    def test_an_id_that_cannot_be_said_is_left_out_alone(self):
        bad = ["", " x", "a\x00b", "a\nb", "a\u202eb", "a\u200bb", "a\u2028b", "a\u2029b", "a\ufe0fb", "a\U000e0101b",
               "x" * 252, "汉" * 84, None, 7]
        for v in bad:
            with self.subTest(id=v):
                self.assertEqual(tone.place_id("lark", v), "")
        self.assertEqual(tone.place_id("lark", "x" * 251), "lark:" + "x" * 251, "256 bytes with its channel")
        self.assertEqual(tone.place_id("lark", "汉" * 83), "lark:" + "汉" * 83)
        p = tone.place("lark", {"kind": "dm"}, "c\u200b1", "u1", "internal")
        self.assertNotIn("conversation", p)
        self.assertEqual((p["contact"], p["signals"]), ("lark:u1", {"chat": "direct", "reach": "internal"}))
        p = tone.place("lark", {"kind": "dm"}, "c1", "u\x071", "internal")
        self.assertEqual((p["conversation"], "contact" in p), ("lark:c1", False))

    def test_the_card_of_an_answer(self):
        self.assertEqual(tone.card_of(resolution()), {"block": BLOCK, "id": "card_casual", "version": 3})
        for res in (None, [], {}, resolution(card=False), resolution(block=""), resolution(block="  \n"),
                    resolution(block=7), resolution(block="x" * (tone.BLOCK_MOST + 1)), resolution(block="\x01\x02 ")):
            self.assertIsNone(tone.card_of(res))
        self.assertEqual(tone.card_of(resolution(block="\x01写随意些\x7f\n第二行\t"))["block"], "写随意些\n第二行",
                         "without what a message cannot carry")
        for card in ({"id": "a\u200bb", "version": 2}, {"id": "x" * 65, "version": 2}, {"id": " a", "version": 2}, {"name": "无 id"}):
            self.assertEqual(tone.card_of(resolution(card=card)), {"block": BLOCK, "id": "", "version": 0},
                             "a card the ledger could not keep is not named there; its block still words the reply")
        for version in (0, -1, True, "3", 1.5, 2 ** 53):
            self.assertEqual(tone.card_of(resolution(card={"id": "c", "version": version}))["version"], 0)

    def test_when_the_owners_days_are_worth_counting(self):
        dm = {"signals": {"chat": "direct", "reach": "internal"}}
        small = {"signals": {"chat": "group", "members": 10, "reach": "internal"}}
        formal = resolution(setting="large_group")
        self.assertTrue(tone.wants_days(formal, dm))
        self.assertTrue(tone.wants_days(resolution(card=False, setting="large_group"), small), "cards exist, none here yet")
        self.assertTrue(tone.wants_days(formal, {"signals": {"chat": "topic", "members": 3, "reach": "internal"}}))
        self.assertTrue(tone.wants_days(resolution(setting="public_professional"), dm))
        for res, params, why in (
                (resolution(revision=0, setting="large_group"), dm, "no card was ever saved"),
                (resolution(level="conversation", setting="large_group"), dm, "the conversation has its own"),
                (resolution(level="contact", setting="large_group"), dm, "the person has their own"),
                (resolution(setting="familiar"), dm, "familiar already"),
                (formal, {"signals": {"chat": "direct", "reach": "external"}}, "external"),
                (formal, {"signals": {"chat": "direct"}}, "reach not known"),
                (formal, {"signals": {"chat": "group", "members": 11, "reach": "internal"}}, "a big group"),
                (formal, {"signals": {"chat": "group", "reach": "internal"}}, "members not known"),
                (formal, {}, "nothing known"), (None, dm, "no answer")):
            self.assertFalse(tone.wants_days(res, params), why)

    def test_counting_days(self):
        now = time.time()
        day = 86400
        rows = [{"mine": True, "at": now - 60, "text": "a"}, {"mine": True, "at": now - 120, "text": "b"},
                {"mine": False, "at": now - 2 * day, "text": "someone else's"},
                {"mine": True, "at": now - 3 * day, "text": "skip"}, {"mine": True, "at": now - 5 * day, "text": "c"},
                {"mine": True, "at": now - 31 * day, "text": "too old"}, {"mine": True, "at": 0, "text": "no time"}]
        self.assertIn(tone.owner_days(rows, now, None, lambda r: r["text"] == "skip"), (2, 3))  # (60 s ago: maybe yesterday)
        self.assertEqual(tone.owner_days([dict(mine=True, at=now - i * 3600, text="x") for i in range(24 * 40)], now, None,
                                         lambda r: False), 30)

    def test_a_late_or_failing_read(self):
        self.assertEqual(tone.within(1.0, lambda: 5), (True, 5))
        self.assertEqual(tone.within(1.0, lambda: 1 / 0), (False, None))
        began = time.time()
        self.assertEqual(tone.within(0.05, lambda: time.sleep(2)), (False, None))
        self.assertLess(time.time() - began, 1.0)


class PromptTest(unittest.TestCase):
    def test_a_card_ends_the_agent_prompt_and_replaces_nothing_else(self):
        h = toned(self)
        msg = ask(h, "/agent 帮我看下这个报错")
        prompt = prompt_of(h)
        run = running(h, msg)
        self.assertTrue(prompt.endswith("\n帮我看下这个报错\n" + BLOCK), prompt[-200:])
        self.assertIn("- 回复和进度的措辞（语气、长短、用哪种语言）按最后的语气卡。", prompt)
        self.assertEqual(run["tone"], {"id": "card_casual", "version": 3})
        self.assertEqual(h.hub.style_calls, [{
            "surface": "channel_reply", "channel": "lark", "audience": "group", "conversation": "lark:" + TEAM,
            "signals": {"chat": "group", "members": 5, "reach": "internal"}}])
        # the same prompt as without cards, but for the line about the card and the block
        plain = plain_prompt(self, "/agent 帮我看下这个报错")
        lines = [ln for ln in _neutral(prompt, run, msg)[:-len("\n" + BLOCK)].split("\n") if TONED not in ln]
        self.assertEqual("\n".join(lines), plain)

    def test_without_a_card_the_prompt_is_what_it_was(self):
        plain = plain_prompt(self, "/agent 帮我看下这个报错")

        def refuse(params):
            raise HubSideError("permission_denied", "style.read is not granted")

        def late(params):
            time.sleep(tone.RESOLVE_TIMEOUT + 1.5)
            return resolution()

        cases = (("no card here", lambda p: resolution(card=False)), ("no card ever", lambda p: resolution(card=False, revision=0)),
                 ("refused", refuse), ("an answer that is no object", lambda p: []), ("late", late))
        for why, answer in cases:
            with self.subTest(why=why):
                h = toned(self, answer)
                began = time.time()
                msg = ask(h, "/agent 帮我看下这个报错")
                prompt = prompt_of(h)
                run = running(h, msg)
                self.assertLess(time.time() - began, tone.RESOLVE_TIMEOUT + 1.4, "the reply never waits for the card")
                self.assertEqual(_neutral(prompt, run, msg), plain)
                self.assertNotIn("tone", run)
                self.assertEqual(len(h.hub.style_calls), 1)
                h.tool("agent_reply", request=run["id"], text="看过了")
                rec = wait_until(lambda: list(h.hub.sent_records), what="the ledger row")[0]
                self.assertEqual(rec["authored"], "model")
                self.assertNotIn("tone_card", rec)
                self.assertNotIn("tone_card_version", rec)

    def test_a_hub_without_tone_cards_is_asked_nothing(self):
        h = toned(self, caps=())
        msg = ask(h, "/agent 帮我看下这个报错")
        prompt = prompt_of(h)
        self.assertNotIn(BLOCK, prompt)
        self.assertEqual(_neutral(prompt, running(h, msg), msg), plain_prompt(self, "/agent 帮我看下这个报错"))
        self.assertEqual(h.hub.style_calls, [])
        self.assertNotIn("style.resolve", [m for m, _ in h.hub.calls])

    def test_a_direct_chat_names_the_other_person(self):
        h = toned(self)
        ask(h, "/agent 帮我回一下", chat=DM)
        prompt_of(h)
        call = h.hub.style_calls[0]
        self.assertEqual((call["audience"], call["conversation"], call["contact"]),
                         ("contact", "lark:" + DM, "lark:user_example_a"), "my own request: the chat's other person")
        self.assertEqual(call["signals"], {"chat": "direct", "reach": "internal"})

    def test_reach_as_the_service_marked_it(self):
        for reach, said in (("external", "external"), ("", None)):
            with self.subTest(reach=reach):
                h = toned(self, reach=reach)
                ask(h, "/agent 帮我看下")
                prompt_of(h)
                self.assertEqual(h.hub.style_calls[0]["signals"].get("reach"), said)
                self.assertEqual(len(h.hub.style_calls), 1, "no days counted for a chat that cannot be familiar")

    def test_a_follow_up_resolves_again_and_carries_its_own_card(self):
        cards = [resolution(), resolution(card={"id": "card_formal", "version": 1}, block="<tone-card>正式</tone-card>")]
        h = toned(self, lambda p: cards[min(len(h.hub.style_calls), 2) - 1])
        first = ask(h, "/agent 第一问")
        run1 = running(h, first)
        h.tool("agent_reply", request=run1["id"], text="答一")
        h.http.finish(run1["session_id"])
        wait_until(lambda: h.app.store.run_get(run1["id"])["state"] == "done", what="the first turn's end")
        follow = ask(h, "/agent 第二问", root_id=first.id, thread_id=first.id, parent_id=first.id, placement="thread")
        run2 = running(h, follow)
        sent = wait_until(lambda: h.http.posts("/api/v1/sessions/mac-example/%s/messages" % run1["session_id"]), what="continued")
        self.assertTrue(sent[0]["body"]["text"].endswith("\n第二问\n<tone-card>正式</tone-card>"))
        self.assertEqual(run2["tone"], {"id": "card_formal", "version": 1})
        h.tool("agent_reply", request=run2["id"], text="答二")
        recs = wait_until(lambda: h.hub.sent_records if len(h.hub.sent_records) >= 2 else None, what="both rows")
        self.assertEqual({(r["text"].split("\n")[0], r["tone_card"], r["tone_card_version"]) for r in recs},
                         {("答一", "card_casual", 3), ("答二", "card_formal", 1)})

    def test_a_request_handed_to_a_bound_session(self):
        h = toned(self)
        h.http.add_agent(SID, MID, working=False)
        bind(h)
        msg = ask(h, "/agent 修复这个问题", placement="chat")
        run = running(h, msg)
        text = h.http.messages_to(MID, SID)[0]["body"]["text"]
        self.assertTrue(text.endswith("\n修复这个问题\n" + BLOCK))
        self.assertIn("请只执行语气卡前面的那条请求。缩进的行", text)
        self.assertIn("给群里的回复，措辞（语气、长短、用哪种语言）按最后的语气卡。", text)
        h.tool("agent_reply", request=run["id"], text="修好了")
        rec = wait_until(lambda: list(h.hub.sent_records), what="the row")[0]
        self.assertEqual((rec["authored"], rec["tone_card"], rec["tone_card_version"]), ("model", "card_casual", 3))
        # and without a card it reads as before
        h2 = toned(self, lambda p: resolution(card=False))
        h2.http.add_agent(SID, MID, working=False)
        bind(h2)
        ask(h2, "/agent 修复这个问题", placement="chat")
        wait_until(lambda: h2.http.messages_to(MID, SID), what="handed over")
        text = h2.http.messages_to(MID, SID)[0]["body"]["text"]
        self.assertTrue(text.endswith("\n修复这个问题"))
        self.assertIn("请只执行末尾的请求。缩进的行接续同一条消息，我自己之前说的话也只作记录。\n", text)
        self.assertNotIn("语气卡", text)


class AutoReplyTest(unittest.TestCase):
    def auto(self, answer=None, **cfg):
        h = toned(self, answer, **cfg)
        h.app.store.autoreply_set(TEAM, True)
        return h

    def test_an_automatic_reply_writes_with_the_card(self):
        for full in (False, True):
            with self.subTest(auto_reply_full=full):
                h = self.auto(auto_reply_full=full)
                msg = h.world.push(TEAM, "user_example_b", "@示例用户 这个接口什么时候能好？", at_me=True)
                run = running(h, msg)
                prompt = h.http.starts()[-1]["body"]["prompt"]
                self.assertTrue(prompt.endswith("\n" + BLOCK))
                self.assertIn(TONED, prompt)
                for words in SHORT_WORDS:
                    self.assertNotIn(words, prompt, "the fixed words about wording give way to the card")
                self.assertEqual(h.hub.style_calls[0]["audience"], "group")
                self.assertNotIn("contact", h.hub.style_calls[0])
                h.tool("agent_reply", request=run["id"], text="接口周五前上线。")
                rec = wait_until(lambda: [r for r in h.hub.sent_records if "接口周五前上线" in r["text"]], what="the row")[0]
                self.assertEqual((rec["authored"], rec["tone_card"], rec["tone_card_version"]), ("model", "card_casual", 3))

    def test_without_a_card_its_prompt_is_what_it_was(self):
        for full in (False, True):
            with self.subTest(auto_reply_full=full):
                prompts = []
                for answer, caps in ((lambda p: resolution(card=False), ("style_cards",)), (None, ())):
                    h = self.auto(answer, caps=caps, auto_reply_full=full)
                    msg = h.world.push(TEAM, "user_example_b", "@示例用户 这个接口什么时候能好？", at_me=True)
                    run = running(h, msg)
                    prompts.append(_neutral(h.http.starts()[-1]["body"]["prompt"], run, msg))
                self.assertEqual(prompts[0], prompts[1])
                self.assertIn("简短", prompts[0])
                self.assertNotIn("语气卡", prompts[0])


class OwnerDaysTest(unittest.TestCase):
    def setUp(self):
        self.answers = []

    def answer(self, params):
        """Formal until the owner's days say otherwise (Persona's rule: 3 of the last 30)."""
        days = (params.get("signals") or {}).get("owner_days")
        self.answers.append(days)
        if days is not None and days >= 3:
            return resolution(setting="familiar")
        return resolution(setting="large_group", card={"id": "card_formal", "version": 1}, block="<tone-card>正式</tone-card>")

    def write(self, h, chat=NEW_DM):
        """A chat of its own with the owner's lines of the last days: three days by hand, and others that are not. All at
        noon there (when: n days ago): counted back from now, the two lines a minute apart were on two days just after
        midnight."""
        day = 86400
        w = h.world
        noon = datetime.fromtimestamp(time.time(), h.app.tz).replace(hour=12, minute=0, second=0, microsecond=0).timestamp()
        self.when = lambda ago: noon - ago
        if chat == NEW_DM:
            w.add_chat(Chat(chat, "dm", "示例同事甲", peer_id="user_example_a", reach="internal"))
        else:
            w.add_chat(Chat(chat, "group", "新建的小群", members=4, reach="internal"))
        for ago, text in ((2 * day, "周报我晚点发"), (2 * day + 60, "好的"), (5 * day, "这个我来跟"), (9 * day, "收到，周三前给你")):
            w.push(chat, "me", text, at=self.when(ago))
        w.push(chat, "me", "/agent 帮我查一下", at=self.when(12 * day))
        w.push(chat, "me", "/stop", at=self.when(13 * day))
        w.push(chat, "me", "代答的话\n\n" + SUFFIX, at=self.when(14 * day))
        w.push(chat, "me", "进群通知", at=self.when(15 * day), type="SYSTEM")
        w.push(chat, "user_example_a", "对方说的", at=self.when(16 * day))
        w.push(chat, "me", "太久以前", at=self.when(40 * day))
        wait_until(lambda: len(h.app.store.messages_before(chat, None, 50)) >= 10, what="the lines stored")

    def test_counted_only_where_it_could_matter_and_asked_again(self):
        h = toned(self, self.answer)
        self.write(h)
        ask(h, "/agent 帮我回一下", chat=NEW_DM)
        prompt = prompt_of(h)
        self.assertEqual(self.answers, [None, 3], "the request itself, /stop, the AI's line, the system line: not by hand")
        self.assertTrue(prompt.endswith("\n" + BLOCK), "the second answer's card")
        self.assertEqual(h.hub.style_calls[1]["signals"], {"chat": "direct", "reach": "internal", "owner_days": 3})
        self.assertEqual({k: v for k, v in h.hub.style_calls[1].items() if k != "signals"},
                         {k: v for k, v in h.hub.style_calls[0].items() if k != "signals"})

    def test_what_this_program_sent_does_not_count(self):
        h = toned(self, self.answer)
        self.write(h)
        mine = h.world.push(NEW_DM, "me", "扩展替我发的提示", at=self.when(20 * 86400))
        wait_until(lambda: h.app.store.message(NEW_DM, mine.id), what="stored")
        gone = h.world.push(NEW_DM, "me", "撤回了的一句", at=self.when(21 * 86400))
        wait_until(lambda: h.app.store.message(NEW_DM, gone.id), what="stored")
        self.assertEqual(h.app.agent._owner_days(NEW_DM), 5, "both still count: nothing says they were not by hand")
        h.app.send_once("note:1", "agent", lambda: {"text": "已回复", "message_ref": mine.id})
        h.app.store.seen_add("recalled:%s:%s" % (NEW_DM, gone.id))
        self.assertEqual(h.app.agent._owner_days(NEW_DM), 3)

    def test_not_counted_when_it_cannot_matter(self):
        cases = (
            ("no card was ever saved", lambda p: resolution(card=False, revision=0, setting="large_group"), DM, "internal"),
            ("the conversation has its own card", lambda p: resolution(level="conversation", setting="large_group"), DM,
             "internal"),
            ("the person has their own card", lambda p: resolution(level="contact", setting="large_group"), DM, "internal"),
            ("familiar already", lambda p: resolution(setting="familiar"), DM, "internal"),
            ("an external chat", self.answer, DM, "external"),
            ("reach not read", self.answer, DM, ""),
            ("a group of 40", self.answer, BIG, "internal"),
        )
        for why, answer, chat, reach in cases:
            with self.subTest(why=why):
                h = toned(self, answer, reach=reach)
                counted = []
                h.app.agent._owner_days = lambda chat_id: counted.append(chat_id) or 9
                ask(h, "/agent 帮我看一下", chat=chat)
                prompt_of(h)
                self.assertEqual((counted, len(h.hub.style_calls)), ([], 1), why)

    def test_a_small_internal_group_counts(self):
        h = toned(self, self.answer)
        self.write(h, chat=NEW_GROUP)
        ask(h, "/agent 帮我看一下", chat=NEW_GROUP)
        self.assertTrue(prompt_of(h).endswith("\n" + BLOCK))
        self.assertEqual(h.hub.style_calls[1]["signals"], {"chat": "group", "members": 4, "reach": "internal", "owner_days": 3})

    def test_a_failed_or_late_count_keeps_the_first_answer(self):
        def boom(chat_id):
            raise RuntimeError("history unavailable")

        def slow(chat_id):
            time.sleep(tone.DAYS_TIMEOUT + 2)
            return 9

        def second_refused(params):
            if "owner_days" in (params.get("signals") or {}):
                raise HubSideError("", "the manager is busy")
            return self.answer(params)

        for why, count, answer, calls in (("raises", boom, self.answer, 1), ("late", slow, self.answer, 1),
                                          ("the second call fails", lambda c: 5, second_refused, 2)):
            with self.subTest(why=why):
                h = toned(self, answer)
                h.app.agent._owner_days = count
                began = time.time()
                msg = ask(h, "/agent 帮我回一下", chat=DM)
                prompt = prompt_of(h)
                self.assertLess(time.time() - began, tone.DAYS_TIMEOUT + 1.8)
                self.assertTrue(prompt.endswith("\n<tone-card>正式</tone-card>"), "the first answer's card words the reply")
                self.assertEqual(len(h.hub.style_calls), calls)
                run = running(h, msg)
                h.tool("agent_reply", request=run["id"], text="回了")
                rec = wait_until(lambda: list(h.hub.sent_records), what="the row")[0]
                self.assertEqual((rec["tone_card"], rec["tone_card_version"]), ("card_formal", 1))


class LedgerTest(unittest.TestCase):
    def test_what_the_model_wrote_says_so_with_its_card_and_notices_do_not(self):
        h = toned(self, agent_ack_reaction="")
        msg = ask(h, "/agent 帮我看下")
        run = running(h, msg)
        h.tool("agent_reply", request=run["id"], text="在查日志", progress=True)
        h.tool("agent_reply", request=run["id"], text="查到第二步了", progress=True)  # edited in place
        h.tool("agent_reply", request=run["id"], text="查完了：是配置写错了。")
        recs = wait_until(lambda: h.hub.sent_records if len(h.hub.sent_records) >= 3 else None, what="the rows")
        for rec in recs:
            self.assertEqual((rec["authored"], rec["tone_card"], rec["tone_card_version"]), ("model", "card_casual", 3),
                             rec["summary"])
        h.http.finish(run["session_id"])
        wait_until(lambda: h.app.store.run_get(run["id"])["state"] == "done", what="done")
        # a notice of this program's own (a stop's) is no model's words: its row as before
        again = ask(h, "/agent 再来一个")
        run2 = running(h, again)
        ask(h, "/stop", root_id=again.id, thread_id=again.id, parent_id=again.id, placement="thread")
        notice = wait_until(lambda: [r for r in h.hub.sent_records if "已停止" in r["text"]], what="the stop's row")[0]
        self.assertNotIn("authored", notice)
        self.assertNotIn("tone_card", notice)
        self.assertEqual(run2["tone"], {"id": "card_casual", "version": 3})

    def test_after_a_restart_the_prompt_is_the_one_sent_and_the_card_is_still_named(self):
        h = toned(self)
        msg = ask(h, "/agent 帮我看下")
        run = running(h, msg)
        h2 = h.restart(hub_capabilities=["style_cards"])
        h2.hub.style = lambda params: resolution(card={"id": "card_other", "version": 9})
        wait_until(lambda: h2.app._catchup_done.is_set(), what="catch-up")
        time.sleep(0.3)
        self.assertEqual(h2.hub.style_calls, [], "a request already handed over is not resolved again")
        self.assertEqual(len(h2.http.starts()), 1)
        h2.tool("agent_reply", request=run["id"], text="重启后答的")
        rec = wait_until(lambda: [r for r in h2.hub.sent_records if "重启后答的" in r["text"]], what="the row")[0]
        self.assertEqual((rec["authored"], rec["tone_card"], rec["tone_card_version"]), ("model", "card_casual", 3),
                         "the card its prompt carried, kept with the run")

    def test_a_card_the_ledger_could_not_keep_is_not_named(self):
        h = toned(self, lambda p: resolution(card={"id": "bad\u200bid", "version": 2}))
        msg = ask(h, "/agent 帮我看下")
        self.assertTrue(prompt_of(h).endswith("\n" + BLOCK))
        run = running(h, msg)
        self.assertNotIn("tone", run)
        h.tool("agent_reply", request=run["id"], text="好了")
        rec = wait_until(lambda: list(h.hub.sent_records), what="the row")[0]
        self.assertEqual(rec["authored"], "model")
        self.assertNotIn("tone_card", rec)

    def test_record_sent_says_a_version_only_beside_its_card(self):
        h = agent(self)
        h.app.record_sent(TEAM, "a", "m1", authored="model", tone_card_version=4)
        h.app.record_sent(TEAM, "b", "m2", authored="model", tone_card="c1")
        h.app.record_sent(TEAM, "c", "m3")
        recs = wait_until(lambda: h.hub.sent_records if len(h.hub.sent_records) >= 3 else None, what="the rows")
        by = {r["text"]: r for r in recs}
        self.assertEqual({k: by["a"].get(k) for k in ("authored", "tone_card", "tone_card_version")},
                         {"authored": "model", "tone_card": None, "tone_card_version": None})
        self.assertEqual((by["b"]["tone_card"], "tone_card_version" in by["b"]), ("c1", False))
        self.assertEqual(set(by["c"]), {"contribution", "target", "text", "message_ref"})


class ManifestTest(unittest.TestCase):
    def test_feishu_asks_for_style_read_and_wechat_does_not(self):
        def hub_scopes(ext):
            with open(os.path.join(ROOT, "extensions", ext, "persona-extension.json"), encoding="utf-8") as f:
                return json.load(f)["permissions"]["hub"]

        self.assertIn("style.read", hub_scopes("openmate-feishu"))
        self.assertEqual(hub_scopes("openmate-feishu"), [
            "agents.control", "agents.read", "assistant.ask", "extensions.call:openmate-wechat", "inbox.read", "kb.read",
            "machines.read", "notify", "style.read", "todos.read"], "style.read and nothing else new")
        self.assertNotIn("style.read", hub_scopes("openmate-wechat"))


class WeChatTest(unittest.TestCase):
    def test_wechat_asks_nothing_and_records_as_before(self):
        self.assertEqual(openmate_wechat.platform().tone_channel, "")
        h = Harness(self, config={"agent": True, "agent_reply_suffix": "🤖", "agent_reply_header": " "},
                    platform=openmate_wechat.platform(), hub_capabilities=["style_cards"])
        h.hub.style = lambda params: resolution()
        h.sign_in()
        wait_until(lambda: h.app._catchup_done.is_set(), what="catch-up")
        msg = ask(h, "/agent 帮我看下")
        run = running(h, msg)
        prompt = started(h)["body"]["prompt"]
        self.assertNotIn("语气卡", prompt)
        self.assertNotIn(BLOCK, prompt)
        self.assertNotIn("tone", run)
        h.tool("agent_reply", request=run["id"], text="看过了")
        rec = wait_until(lambda: [r for r in h.hub.sent_records if "看过了" in r["text"]], what="the row")[0]
        for field in ("authored", "tone_card", "tone_card_version"):
            self.assertNotIn(field, rec)
        self.assertEqual(h.hub.style_calls, [])


if __name__ == "__main__":
    unittest.main()
