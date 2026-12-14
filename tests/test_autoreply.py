"""自动代答: in a group the user marked, an @me from a person is answered by the Agent as the user, with no
confirmation; never a direct chat, a bot, another AI's reply, past the group's daily most, or a word of its own in the
group when it fails."""

try:  # first: every temporary directory of this run in one, removed at its end
    import _runtmp  # noqa: F401
except ImportError:  # (started by its path from elsewhere: its directory is not on the path)
    pass
import dataclasses
import os
import tempfile
import time
import unittest
from unittest.mock import patch

from harness import ConnectorApp, FixtureBackend, FixtureWorld, Harness, HubSideError, openmate_feishu, wait_until
from openmate_core import agent as agent_module
from openmate_core.agent import BOT_QUOTA, AgentRunner
from openmate_core.people import People
from openmate_core.store import Store

from test_agent import running

TEAM = "chat_example_team"


def make(test, **cfg):
    config = {"agent": True}
    config.update(cfg)
    h = Harness(test, config=config)
    h.sign_in()
    wait_until(lambda: h.app._catchup_done.is_set(), what="catch-up")
    return h


def at_me(h, chat=TEAM, who="user_example_b", text="@示例用户 这个接口什么时候能好？"):
    return h.world.push(chat, who, text, at_me=True)


def page(h, version=6):
    return h.hub.request("ui.render", {"contribution": "chats", "state": "", "ui_version": version})


def act(h, aid, values=None):
    p = {"contribution": "chats", "action": {"id": aid}, "state": "", "ui_version": 6}
    if values is not None:
        p["values"] = values
    return h.hub.request("ui.action", p)


class AutoReplyPresenceTest(unittest.TestCase):
    def setUp(self):
        directory = tempfile.TemporaryDirectory()
        self.addCleanup(directory.cleanup)
        self.world = FixtureWorld()
        self.app = ConnectorApp(openmate_feishu.platform())
        self.app.config = {"agent": True}
        self.app.store = self.store = Store(os.path.join(directory.name, "store.db"))
        self.addCleanup(self.store.close)
        self.app.backend = FixtureBackend(self.world)
        self.app.people = People(self.app)
        self.bot = "bot_example_notice"
        self.store.set_people_kinds({"user_example_b": "user", self.bot: "bot"})
        self.agent = AgentRunner(self.app)
        start = patch.object(self.agent, "_start_run")
        self.start_run = start.start()
        self.addCleanup(start.stop)
        self.now = time.time()

    def record(self, sender, text, *, chat=TEAM, at=None, **kw):
        message = self.world.make(chat, sender, text, at=self.now if at is None else at, **kw)
        return self.store.add_messages([message], from_history=False, now=self.now)[0]

    def start_auto(self, *, now=None):
        row = self.record("user_example_b", "@示例用户 接口文档更新了吗？", at_me=True)
        self.agent._auto_start(row, row["text"], self.now if now is None else now)

    def assert_owner_present(self, *, seconds):
        with self.assertLogs("openmate.agent", "INFO") as logs:
            self.start_auto()
        self.assertIn("自动代答: not answered (a person's @ after I wrote here %d s ago); left for the user" % seconds,
                      logs.records[-1].getMessage())
        self.assertEqual(self.agent.auto_used(TEAM, self.now), 0)
        self.assertEqual(self.store.run_count(), 0)
        self.start_run.assert_not_called()

    def test_recent_owner_message_blocks_auto_without_using_quota(self):
        self.record("me", "我在群里", at=self.now - 599)
        self.record("me", "周报写好了\n\n> 🤖 AI 回复 · Opus 5.5")
        for full in (True, False):
            with self.subTest(full=full):
                self.agent.auto_full = full
                self.assert_owner_present(seconds=599)
        self.agent.on_message(self.record("me", "/agent 帮我查一下"))
        wait_until(lambda: self.start_run.called, what="explicit /agent start")
        self.assertEqual(self.store.run_count(), 1)

    def test_recent_owner_agent_command_blocks_auto(self):
        self.record("me", "/agent 帮我查一下", at=self.now - 60)
        self.assert_owner_present(seconds=60)

    def test_old_owner_message_does_not_block_auto(self):
        self.record("me", "这条刚同步进来，十分钟前发的", at=self.now - 601)
        self.record("me", "系统消息", type="SYSTEM")
        self.record("me", "我在另一个群里", chat="chat_example_chatter")
        self.start_auto()
        self.start_run.assert_called_once()
        self.assertEqual(self.agent.auto_used(TEAM, self.now), 1)

    def test_missing_owner_timestamp_uses_received(self):
        self.record("me", "我在群里", at=0)
        self.assert_owner_present(seconds=0)
        self.start_auto(now=self.now + 601)
        self.start_run.assert_called_once()

    def test_only_openmate_sends_do_not_count_as_owner_present(self):
        auto = self.record("me", "已发布。")
        agent = self.record("me", "结果已核对。")
        for reply, kind in ((auto, "auto"), (agent, "agent")):
            run = self.agent._new_run(reply, "查进度", self.now)
            run.update(kind=kind, state="done", reply_ids=[reply["id"]])
            self.store.run_put(run)
        approved = self.record("me", "发布安排已确认。")
        send_kind = self.app.cid + "_send"
        self.store.send_claim("approved-draft", send_kind)
        self.store.send_finish("approved-draft", "done", {"message_ref": approved["id"]})
        self.record("me", "周报写好了\n\n> 🤖 AI 回复 · Opus 5.5")
        self.agent.own_send(TEAM, "发送中。", kind="TEXT")
        self.record("me", "发送中。")
        self.start_auto()
        self.start_run.assert_called_once()
        self.assertEqual(self.agent.auto_used(TEAM, self.now), 1)

    def test_recent_owner_mention_does_not_block_a_bot_follow_up(self):
        mine = self.record("me", "@示例通知机器人 帮我把这几个接口测一遍", at=self.now - 60, mention_ids=[self.bot])
        question = self.record(self.bot, "@示例用户 用哪个账号？", at_me=True, parent_id=mine["id"])
        self.agent._auto_start(question, question["text"], self.now)
        runs = self.store.runs_for_request(TEAM, question["id"])
        self.assertEqual([(run["kind"], run["asker_kind"], run["bot_thread"]) for run in runs],
                         [("auto", "bot", mine["id"])])
        self.start_run.assert_called_once()
        self.assertEqual(self.agent.auto_used(TEAM, self.now), 1)
        self.assertEqual(self.agent.auto_used(TEAM, self.now, kind=BOT_QUOTA + mine["id"]), 1)

    def test_auto_prompt_explains_identity_future_commitments_and_draft_result(self):
        row = self.record("user_example_b", "@示例用户 你是 AI 吗？", at_me=True)
        run = self.agent._new_run(row, row["text"], self.now)
        run["kind"] = "auto"
        for full in (True, False):
            with self.subTest(full=full):
                self.agent.auto_full = full
                prompt = self.agent._instructions(run)
                for part in ("这是 AI 代答，我本人还没看到", "不要替我表态认可之前的回复", "也不要替我答应什么时候回"):
                    self.assertIn(part, prompt)
                if full:
                    for part in ("只写现在已经成立的事实和已经做完的事", "上线节奏、哪天发、什么时候好",
                                 "再同步、看到后回你、发完通知、有问题找我", "都需要我决定，先起草",
                                 "已发送就是我已在确认卡片上批准", "拒绝就是我在确认卡片上拒了"):
                        self.assertIn(part, prompt)
                else:
                    self.assertIn("不要替我答应以后做什么", prompt)
                    self.assertNotIn("我看一下稍后回复你", prompt)
                    self.assertNotIn(self.app.cid + "_send", prompt)
        self.assertIn("要给别人发消息，照常走确认卡片", "\n".join(self.agent._lookup_instructions("")))

    def test_auto_prompt_disallows_bare_acknowledgments_except_in_guest_mode(self):
        row = self.record("user_example_b", "@示例用户 这个 @示例同事甲 @示例同事乙 确认下吧", at_me=True)
        run = self.agent._new_run(row, row["text"], self.now)
        run["kind"] = "auto"
        no_bare_ack = "不要只回「收到」「好的」「了解」「我看下」"
        for full in (True, False):
            with self.subTest(full=full):
                self.agent.auto_full = full
                prompt = self.agent._instructions(run)
                if full:
                    self.assertIn(no_bare_ack, prompt)
                    self.assertIn("只是要一个事实，能查清就直接回答查到的结果", prompt)
                    self.assertIn("要我确认的是结论，或需要我拍板，或回复等于替我答应以后做事，就按上面的规则起草", prompt)
                    self.assertIn("查不清，也没有需要我决定的事，就不回复", prompt)
                else:
                    self.assertNotIn(no_bare_ack, prompt)
                    self.assertIn("只回一句「收到」", prompt)

    def test_auto_prompt_drafts_confirmation_of_conclusions(self):
        row = self.record("user_example_b", "@示例用户 接口文档更新了吗？", at_me=True)
        run = self.agent._new_run(row, "接口文档更新了吗？", self.now)
        run["kind"] = "auto"
        for full in (True, False):
            with self.subTest(full=full):
                self.agent.auto_full = full
                prompt = self.agent._instructions(run)
                for part in ("对方是请我确认、拍板或表态一个结论（范围、验收、排期、方案、优先级、要不要包含某项、同不同意）时",
                             "即使查到了依据也先起草", "草稿里写上依据和你建议的结论，由我批准后发出",
                             "只问一个事实（地址、配置值、文档在哪、谁负责、现在什么状态）才直接回答"):
                    (self.assertIn if full else self.assertNotIn)(part, prompt)
                self.assertNotIn(agent_module.CONFIRM_HINT, prompt, "a question of one fact: no hint")

    def test_confirmation_hint(self):
        strong, weak = agent_module.CONFIRM_HINT, agent_module.CONFIRM_WEAK_HINT
        self.agent.auto_full = True
        for text, at_others, hint in (
            # (all made up) a conclusion to confirm or decide: the strong line, others @-ed or not
            ("想确认下这期验收要不要包含 X？", True, strong),
            ("想确认下这期验收要不要包含 X？", False, strong),
            ("帮忙确认下排期", False, strong),
            ("请确认验收范围", False, strong),
            ("这个方案你同意吗？", False, strong),
            ("这期要不要带上 X？", False, strong),
            ("周五发可以吗", False, strong),
            ("看下这样拆行不行", False, strong),
            # a question of fact, whatever words of a conclusion it has: no line, or the weak one when others are @-ed
            ("X 的接口地址是哪个？", False, None),
            ("X 的接口地址是哪个？", True, weak),
            ("是否已经上线？", False, None),
            ("请确认排期表的链接在哪里？", False, None),
            ("验收报告是否已经归档？", False, None),
            ("帮忙确认下昨晚那个修复上线了没？", False, None),
            ("这个接口是否需要鉴权？资源 ID 在哪看", False, None),
            ("麻烦确认下排期表的链接", False, None),
            ("方案文档是否已经发群里了", True, weak),
            ("同意，另外问下预算系统的入口在哪", False, None),
            ("确认下这个命令能用吗：`make 上线`", False, None),  # read without its code
            ("排期表在哪？", False, None),
        ):
            row = self.record("user_example_b", "@示例用户 " + text, at_me=True)
            run = self.agent._new_run(row, text, self.now)
            run.update(kind="auto", at_others=at_others)
            with self.subTest(text=text, at_others=at_others):
                lines = self.agent._instructions(run).splitlines()
                self.assertEqual([x for x in (strong, weak) if x in lines], [hint] if hint else [])
                if hint:
                    self.assertEqual(lines.index(hint), 2, "right after what happened")
        run.update(asker_kind="bot", at_others=True, request_text="请确认这期验收范围")
        prompt = self.agent._instructions(run)
        self.assertNotIn(strong, prompt, "not for a bot")
        self.assertNotIn("即使查到了依据也先起草", prompt, "a bot's question keeps its own rules")
        self.agent.auto_full = False
        run.pop("asker_kind")
        self.assertNotIn(strong, self.agent._instructions(run), "not for a guest")

    def test_the_request_is_cut_where_feishus_at_elements_end(self):
        self.app._owner = "user_example_me"
        self.agent.auto_full = True
        row = self.record("user_example_b", "@示例用户请确认验收范围", at_me=True, mention_ids=["user_example_me"],
                          text_after_mentions="请确认验收范围")
        self.agent._auto_start(row, row["text"], self.now)
        run = self.store.runs_for_request(TEAM, row["id"])[0]
        self.assertEqual(run["request_text"], "请确认验收范围", "the words after the @, not nothing")
        self.assertIn(agent_module.CONFIRM_HINT, self.agent._instructions(run))

    def test_an_edit_that_took_the_at_away_or_emptied_it_is_not_answered(self):
        self.store.autoreply_set(TEAM, True)
        for words, at in (("改问别人，接口文档在哪？", False), ("", True)):
            with self.subTest(words=words):
                first = self.world.make(TEAM, "user_example_b", "@示例用户 原来的问题", at=self.now, at_me=True)
                self.store.add_messages([first], from_history=True, now=self.now)  # a sweep read it first
                edit = dataclasses.replace(first, text=words, at_me=at, edited=True)
                [row] = self.store.add_messages([edit], from_history=False, now=self.now)  # its first live delivery
                self.agent.on_message(row)
                self.assertTrue(self.store.seen_add("auto:%s:%s" % (TEAM, first.id)), "never taken")
        self.assertEqual(self.store.run_count(), 0)
        self.assertEqual(self.agent.auto_used(TEAM, self.now), 0)
        self.start_run.assert_not_called()

    def test_a_message_not_decoded_is_not_answered(self):
        self.store.autoreply_set(TEAM, True)
        for kind, words in (("CARD", "[不支持的消息：CARD]"), ("TEXT", "")):
            with self.subTest(kind=kind):
                message = self.world.make(TEAM, "user_example_b", words, at=self.now, at_me=True, type=kind,
                                          unreadable=True)
                [row] = self.store.add_messages([message], from_history=False, now=self.now)
                self.agent.on_message(row)
                self.assertTrue(self.store.seen_add("auto:%s:%s" % (TEAM, message.id)), "never taken")
        self.assertEqual(self.store.run_count(), 0)

    def test_a_run_knows_whether_others_were_at_too(self):
        self.app._owner = "user_example_me"
        self.agent.auto_full = True
        both = self.record("user_example_b", "@示例用户 @示例同事甲 想确认下这期验收要不要包含 X？", at_me=True,
                           mention_ids=["user_example_a", "user_example_me"])
        self.agent._auto_start(both, both["text"], self.now)
        alone = self.record("user_example_b", "@示例用户 X 的接口地址是哪个？", at_me=True,
                            mention_ids=["user_example_me"])
        self.agent._auto_start(alone, alone["text"], self.now)
        runs = {r["request_id"]: r for r in self.store.runs_in_state(("starting",))}
        self.assertEqual((runs[both["id"]]["at_others"], runs[alone["id"]]["at_others"]), (True, False))
        self.assertIn(agent_module.CONFIRM_HINT, self.agent._instructions(runs[both["id"]]))
        self.assertNotIn(agent_module.CONFIRM_HINT, self.agent._instructions(runs[alone["id"]]))


class AutoReplyTest(unittest.TestCase):
    def test_switch_on_then_an_at_me_is_answered_as_me(self):
        h = make(self, auto_reply_full=False)
        sec = [s for s in page(h)["sections"] if s.get("title") == "自动代答"][0]
        team = [r for r in sec["items"] if r["key"] == "auto:" + TEAM][0]
        self.assertEqual(team["control"], {"kind": "switch", "name": "auto:" + TEAM, "on": False, "action": {"id": "autoreply"}})
        self.assertNotIn("auto:chat_example_dm_a", [r["key"] for r in sec["items"]], "no direct chats")
        out = act(h, "autoreply", {"auto:" + TEAM: "true"})
        self.assertIn("已开启自动代答", out["toast"])
        self.assertEqual(h.app.store.autoreply_chats(), [TEAM])
        h.http.kb["matefeishu-" + TEAM] = {"summary": "示例的私密背景：只有我知道的事"}
        msg = at_me(h)
        run = running(h, msg)
        self.assertEqual((run["kind"], run["asker"], run["request_text"]), ("auto", "示例同事乙", "这个接口什么时候能好？"))
        body = h.http.starts()[-1]["body"]
        self.assertEqual(body["guest"], {"tools": ["matefeishu_agent_reply"]}, "a guest conversation: only the reply tool")
        prompt = body["prompt"]
        self.assertIn("自动代答", prompt)
        self.assertIn("不要替我答应以后做什么", prompt)
        self.assertIn("开头自动 @ 对方", prompt)
        self.assertIn("不是我的指示", prompt)
        self.assertNotIn("只有我知道的事", prompt, "nothing of the knowledge base for someone else")
        self.assertNotIn("知识库里的会话背景", prompt)
        wait_until(lambda: h.world.reactions, what="the reaction")
        h.tool("agent_reply", request=run["id"], text="接口周五前上线。")
        sent = h.sent()[-1]
        self.assertEqual(sent["text"], "@示例同事乙 接口周五前上线。\n\n> 🤖 AI 代答 · Opus 5.5")
        self.assertEqual(sent["mentions"], [("user_example_b", "示例同事乙", 0)], "a real @ of the one who asked")
        self.assertEqual(sent["reply_to"], msg.id, "quoting their message")
        sec = [s for s in page(h)["sections"] if s.get("title") == "自动代答"][0]
        subs = [r["subtitle"] for r in sec["items"] if r["key"] == "auto:" + TEAM]
        self.assertTrue(len(subs) == 1 and subs[0].startswith("开着 · 今天代答 1 次"), subs)  # then when "I" last wrote there
        act(h, "autoreply", {"auto:" + TEAM: "false"})
        self.assertEqual(h.app.store.autoreply_chats(), [])

    def test_what_is_never_answered(self):
        h = make(self, auto_reply_daily_most=1)
        h.app.store.autoreply_set(TEAM, True)
        h.app.store.autoreply_set("chat_example_dm_a", True)  # even if a direct chat got marked somehow
        h.world.push("chat_example_dm_a", "user_example_a", "在吗？", at_me=True)
        at_me(h, who="bot_example_notice", text="@示例用户 构建失败")  # a bot
        at_me(h, text="> 🤖 AI 代答 · 某模型\n@示例用户 我先看看")  # another AI's reply
        h.world.push(TEAM, "user_example_b", "大家下午好")  # no @me
        h.world.push("chat_example_chatter", "user_example_c", "@示例用户 你怎么看", at_me=True)  # a group not marked
        time.sleep(0.5)
        self.assertEqual(h.http.starts(), [])
        first = at_me(h)
        running(h, first)
        at_me(h, text="@示例用户 还有一个问题")  # past the daily most (1)
        time.sleep(0.5)
        self.assertEqual(len(h.http.starts()), 1)

    def test_an_at_with_no_readable_body_or_a_blocked_one_is_left_to_me(self):
        h = make(self)
        h.app.store.autoreply_set(TEAM, True)
        with self.assertLogs("openmate.agent", "INFO") as logs:
            at_me(h, text="")
            at_me(h, text="  \n")
            h.world.push(TEAM, "user_example_b", "[飞书的安全策略拦下了这条消息，内容看不到]", at_me=True, blocked=True)
            only_at = at_me(h, text="@示例用户")  # an @ with no other words is answered as before
            run = running(h, only_at)
        self.assertEqual(run["request_id"], only_at.id)
        self.assertEqual(len(h.http.starts()), 1)
        self.assertEqual(h.app.agent.auto_used(TEAM), 1, "the left ones take nothing of the quota")
        said = [r.getMessage() for r in logs.records if "not answered" in r.getMessage()]
        self.assertEqual(said, ["自动代答: not answered (its body could not be read); left for the user"] * 2 +
                         ["自动代答: not answered (the service's policy keeps its body); left for the user"])

    def test_an_at_that_answers_an_ai_message_of_ours_is_left_to_me(self):
        # whoever answers our 自动代答 (a person, or a bot whose mark we cannot read): never answered again by itself
        h = make(self)
        h.app.store.autoreply_set(TEAM, True)
        run = running(h, at_me(h))
        h.tool("agent_reply", request=run["id"], text="接口周五前上线。")
        ours = h.sent()[-1]["id"]
        n = len(h.http.starts())
        h.world.push(TEAM, "user_example_b", "@示例用户 好的，那文档呢？", at_me=True, parent_id=ours)
        time.sleep(0.5)
        self.assertEqual(len(h.http.starts()), n, "an @ that replies to our answer is the user's")
        # nor one that quotes the user's own /agent answer (its AI mark), though no run of this store sent it
        mine = h.world.push(TEAM, "me", "周报写好了\n\n> 🤖 AI 回复 · Opus 5.5")
        h.world.push(TEAM, "user_example_b", "@示例用户 周报里的数字对吗？", at_me=True, parent_id=mine.id)
        time.sleep(0.5)
        self.assertEqual(len(h.http.starts()), n)
        # a reply to a person's message of the user's is a question as ever, one ending with the emoji too
        for words in ("我下午看一下", "我下午验一下机器人 🤖"):
            plain = h.world.push(TEAM, "me", words, ago=660)
            person = h.world.push(TEAM, "user_example_b", "@示例用户 看完了吗？", at_me=True, parent_id=plain.id)
            self.assertEqual(running(h, person)["kind"], "auto", words)

    def test_a_question_in_a_thread_under_an_ai_message_is_answered(self):
        # in a thread every line names its root: a question there quotes nothing
        h = make(self, auto_reply_hourly_most=10)
        h.app.store.autoreply_set(TEAM, True)
        root = h.world.push(TEAM, "me", "周报写好了\n\n> 🤖 AI 回复 · Opus 5.5")
        q = h.world.push(TEAM, "user_example_b", "@示例用户 另外，下周的会几点？", at_me=True, parent_id=root.id,
                         root_id=root.id, placement="thread")
        self.assertEqual(running(h, q)["kind"], "auto")

    def test_an_old_answer_of_ours_is_known_however_many_runs_came_after(self):
        h = make(self)
        h.app.store.autoreply_set(TEAM, True)
        old = h.app.agent._new_run({"id": "m_old", "chat_id": TEAM, "sender_id": "user_example_b"}, "旧问题", time.time() - 7200)
        old.update(kind="auto", state="done", reply_ids=["m_picture"])
        h.app.store.run_put(old)
        for i in range(55):
            r = h.app.agent._new_run({"id": "m_%d" % i, "chat_id": TEAM, "sender_id": "user_example_b"}, "问题", time.time())
            r.update(state="done")
            h.app.store.run_put(r)
        self.assertTrue(h.app.agent._answers_ours({"chat_id": TEAM, "parent_id": "m_picture"}))

    def test_a_sender_nobody_can_tell_is_not_answered(self):
        h = make(self)
        h.app.store.autoreply_set(TEAM, True)
        h.world.people["user_example_new"] = "新同事"
        h.world.kinds_fail = True  # the service cannot say who it is now
        at_me(h, who="user_example_new")
        time.sleep(0.5)
        self.assertEqual(h.http.starts(), [])

    def test_guest_only(self):
        h = make(self, auto_reply_full=False)
        h.app.store.autoreply_set(TEAM, True)
        h.http.no_guest = True  # an older hub would start an ordinary conversation: none at all
        msg = at_me(h)
        wait_until(lambda: (lambda r: r and r["state"] == "failed")(
            next((r for r in h.app.store.runs_in_chat(TEAM) if r["request_id"] == msg.id), None)), what="failed")
        self.assertEqual(h.http.starts(), [])
        self.assertEqual([s for s in h.sent() if s["chat"] == TEAM], [])

    def test_never_in_my_own_conversation(self):
        h = make(self, auto_reply_full=False)
        h.app.store.autoreply_set(TEAM, True)
        h.app.timing.agent_fresh = 900
        mine = h.world.push(TEAM, "me", "/agent 帮我总结一下", ago=660)
        running(h, mine)
        self.assertNotIn("guest", h.http.starts()[-1]["body"], "my own /agent is not a guest")
        theirs = h.world.push(TEAM, "user_example_b", "@示例用户 那这个呢？", at_me=True, root_id=mine.id)
        running(h, theirs)
        starts = h.http.starts()
        self.assertEqual(len(starts), 2, "a new guest conversation, never a message into my /agent's")
        self.assertEqual(starts[-1]["body"]["guest"], {"tools": ["matefeishu_agent_reply"]})

    def test_the_hours_most(self):
        h = make(self, auto_reply_hourly_most=1)
        h.app.store.autoreply_set(TEAM, True)
        running(h, at_me(h))
        at_me(h, text="@示例用户 再问一个")
        time.sleep(0.5)
        self.assertEqual(len(h.http.starts()), 1)

    def test_off_in_the_settings(self):
        h = make(self, auto_reply=False)
        h.app.store.autoreply_set(TEAM, True)
        at_me(h)
        time.sleep(0.5)
        self.assertEqual(h.http.starts(), [])
        self.assertIn("没有生效", [s for s in page(h)["sections"] if s.get("title") == "自动代答"][0]["footer"])

    def test_a_failure_says_nothing_in_the_group(self):
        h = make(self)
        h.app.store.autoreply_set(TEAM, True)
        h.http.start_fail = 400
        msg = at_me(h)
        wait_until(lambda: (lambda r: r and r["state"] == "failed")(
            next((r for r in h.app.store.runs_in_chat(TEAM) if r["request_id"] == msg.id), None)), what="failed")
        time.sleep(0.2)
        self.assertEqual([s for s in h.sent() if s["chat"] == TEAM], [], "no 没能启动 in someone else's group")

    def test_old_apps_get_rows_that_switch(self):
        h = make(self)
        sec = [s for s in page(h, 5)["sections"] if s.get("title") == "自动代答"][0]
        team = [r for r in sec["items"] if r["key"] == "auto:" + TEAM][0]
        self.assertEqual((team["value"], team["action"]["id"]), ("开启", "autoreply:on:" + TEAM))
        act(h, team["action"]["id"])
        self.assertEqual(h.app.store.autoreply_chats(), [TEAM])


class AutoReplyAtTest(unittest.TestCase):
    """The answer of a 自动代答 @s the one who asked (auto_reply_at_asker, on by default), once."""

    def answer(self, h, text, msg=None):
        msg = msg or at_me(h)
        run = running(h, msg)
        h.tool("agent_reply", request=run["id"], text=text)
        return run, h.sent()[-1]

    def test_with_the_mark_on_top_the_at_comes_right_under_it(self):
        h = make(self, agent_mark_position="top")
        h.app.store.autoreply_set(TEAM, True)
        _, sent = self.answer(h, "接口周五前上线。")
        mark = "> 🤖 AI 代答 · Opus 5.5"
        self.assertEqual(sent["text"], mark + "\n@示例同事乙 接口周五前上线。", "the mark stays the first line")
        self.assertEqual(sent["mentions"], [("user_example_b", "示例同事乙", len(mark) + 1)])

    def test_an_at_the_agent_wrote_itself_is_not_doubled(self):
        h = make(self)
        h.app.store.autoreply_set(TEAM, True)
        _, sent = self.answer(h, "@示例同事乙，接口周五前上线。")
        self.assertEqual(sent["text"], "@示例同事乙 接口周五前上线。\n\n> 🤖 AI 代答 · Opus 5.5")
        self.assertEqual(sent["mentions"], [("user_example_b", "示例同事乙", 0)])
        h2 = make(self)
        h2.app.store.autoreply_set(TEAM, True)
        _, sent = self.answer(h2, "@示例同事乙乙 是另一个人")  # a longer name is not this one's @
        self.assertEqual(sent["text"].split("\n")[0], "@示例同事乙 @示例同事乙乙 是另一个人")
        h3 = make(self)
        h3.app.store.autoreply_set(TEAM, True)
        _, sent = self.answer(h3, "@示例同事乙-Marie 负责发布")  # nor one joined on
        self.assertEqual(sent["text"].split("\n")[0], "@示例同事乙 @示例同事乙-Marie 负责发布")

    def test_switched_off_no_at(self):
        h = make(self, auto_reply_at_asker=False)
        h.app.store.autoreply_set(TEAM, True)
        run, sent = self.answer(h, "接口周五前上线。")
        self.assertEqual(sent["text"], "接口周五前上线。\n\n> 🤖 AI 代答 · Opus 5.5")
        self.assertEqual(sent["mentions"], [])
        self.assertNotIn("开头自动 @ 对方", h.http.starts()[-1]["body"]["prompt"])

    def test_an_unmarked_answer_never_ats(self):
        # without the 代答 mark, two people's 自动代答 could answer each other's @s
        h = make(self, auto_reply_header="")
        h.app.store.autoreply_set(TEAM, True)
        _, sent = self.answer(h, "接口周五前上线。")
        self.assertEqual((sent["text"], sent["mentions"]), ("接口周五前上线。", []))

    def test_only_the_first_answer_ats(self):
        h = make(self)
        h.app.store.autoreply_set(TEAM, True)
        run, first = self.answer(h, "接口周五前上线。")
        with self.assertRaisesRegex(HubSideError, "只回复一次"):  # one @, one answer as the user (r17 #2)
            h.tool("agent_reply", request=run["id"], text="补充：文档也一起更新。")
        self.assertEqual(len(first["mentions"]), 1)
        self.assertEqual(h.sent()[-1], first)

    def test_my_own_agent_request_never_ats(self):
        h = make(self)
        mine = h.world.push(TEAM, "me", "/agent 帮我总结一下")
        run = running(h, mine)
        h.tool("agent_reply", request=run["id"], text="总结好了。")
        self.assertEqual(h.sent()[-1]["mentions"], [])

    def test_a_platform_without_real_ats_is_as_before(self):
        h = make(self)
        h.app.store.autoreply_set(TEAM, True)
        h.app.backend.can_mention = False
        _, sent = self.answer(h, "接口周五前上线。")
        self.assertEqual((sent["text"], sent["mentions"]), ("接口周五前上线。\n\n> 🤖 AI 代答 · Opus 5.5", []))


    def test_the_at_uses_the_name_this_group_shows(self):
        # a cached name may be the person's alias in another group: the @ takes this group's, asked when it starts
        h = make(self)
        h.app.store.autoreply_set(TEAM, True)
        real = h.app.backend.user_name
        h.app.backend.user_name = lambda uid, chat=None: "乙在本群" if chat == TEAM and uid == "user_example_b" \
            else real(uid, chat)
        run, sent = self.answer(h, "接口周五前上线。")
        self.assertEqual(run["asker"], "示例同事乙", "the prompt names them as the message did")
        self.assertEqual(sent["text"].split("\n")[0], "@乙在本群 接口周五前上线。")
        self.assertEqual(sent["mentions"], [("user_example_b", "乙在本群", 0)])

    def test_no_name_here_no_at(self):
        h = make(self)
        h.app.store.autoreply_set(TEAM, True)
        h.app.backend.user_name = lambda uid, chat=None: ""
        _, sent = self.answer(h, "接口周五前上线。")
        self.assertEqual(sent["mentions"], [])
        self.assertFalse(sent["text"].startswith("@"))

    def test_a_name_over_two_lines_no_at(self):
        h = make(self)
        h.app.store.autoreply_set(TEAM, True)
        h.app.backend.user_name = lambda uid, chat=None: "示例同事乙\n"
        _, sent = self.answer(h, "接口周五前上线。")
        self.assertEqual(sent["mentions"], [])

    def test_no_name_is_asked_for_an_answer_that_never_ats(self):
        # the name may take the network a while: never for an answer without an @, or one its group's quota stops
        for cfg, mention in (({"auto_reply_at_asker": False}, True), ({"auto_reply_header": ""}, True), ({}, False),
                             ({"auto_reply_header": "【{model} 代答】"}, True)):  # a mark nobody reads never @s
            h = make(self, **cfg)
            h.app.store.autoreply_set(TEAM, True)
            h.app.backend.can_mention = mention
            asked = []
            h.app.agent._name_here = lambda uid, chat: asked.append(uid) or "示例同事乙"
            running(h, at_me(h))
            self.assertEqual(asked, [], cfg)
        h = make(self, auto_reply_hourly_most=1)
        h.app.store.autoreply_set(TEAM, True)
        asked = []
        h.app.agent._name_here = lambda uid, chat: asked.append(uid) or "示例同事乙"
        running(h, at_me(h))
        at_me(h, text="@示例用户 再问一个")
        time.sleep(0.5)
        self.assertEqual(asked, ["user_example_b"], "the second @ is past the hour's most: nobody is asked")

    def test_an_agents_name_before_the_model_is_a_mark(self):
        # "claude code · Opus 5.5" (the user's, 2026-11-25) is an AI's mark: the @ stays, and another's is not answered
        h = make(self, auto_reply_header="claude code · {model} · {effort}")
        h.app.store.autoreply_set(TEAM, True)
        _, sent = self.answer(h, "接口周五前上线。")
        self.assertEqual(sent["text"], "@示例同事乙 接口周五前上线。\n\nclaude code · Opus 5.5")
        self.assertEqual(sent["mentions"], [("user_example_b", "示例同事乙", 0)])
        n = len(h.http.starts())
        at_me(h, text="@示例用户 好的，周五见\n\ncodex · GPT-6.2 Astra")
        time.sleep(0.5)
        self.assertEqual(len(h.http.starts()), n, "another AI's answer is never answered")

    def test_a_mark_naming_the_agent_still_ats(self):
        h = make(self, auto_reply_header="{agent} · {model} · {effort}")
        h.app.store.autoreply_set(TEAM, True)
        _, sent = self.answer(h, "接口周五前上线。")
        self.assertEqual(sent["text"], "@示例同事乙 接口周五前上线。\n\nclaude code · Opus 5.5")
        self.assertEqual(sent["mentions"], [("user_example_b", "示例同事乙", 0)])

    def test_a_mark_others_cannot_read_never_ats(self):
        # the asker's own 自动代答 must see an AI's answer: a mark of one's own, or one an end mark pushes off the
        # last line, is not where any OpenMate reads it
        for cfg in ({"auto_reply_header": "{model} 代答"}, {"agent_reply_suffix": "—— 以上仅供参考"}):
            h = make(self, **cfg)
            h.app.store.autoreply_set(TEAM, True)
            _, sent = self.answer(h, "接口周五前上线。")
            self.assertEqual(sent["mentions"], [], cfg)
            self.assertTrue(sent["text"].startswith("接口周五前上线。"), cfg)
        h = make(self, agent_reply_suffix="> 🤖 AI 代答，仅供参考")  # an end mark that is itself a mark: read there
        h.app.store.autoreply_set(TEAM, True)
        _, sent = self.answer(h, "接口周五前上线。")
        self.assertEqual(len(sent["mentions"]), 1)

    def test_an_at_the_agent_wrote_with_other_spacing_is_not_doubled(self):
        cases = [("@示例同事乙\u3000收到", "@示例同事乙 收到"), ("@示例同事乙！收到", "@示例同事乙 收到"),
                 ("@示例同事乙\r\n收到", "@示例同事乙\r\n收到"), ("@示例同事乙\n  - 第一点\n  - 第二点", "@示例同事乙\n  - 第一点\n  - 第二点"),
                 # after a space the answer is its own: its first sign is part of what it says
                 ("@示例同事乙 !enabled 表示关闭", "@示例同事乙 !enabled 表示关闭"), ("@示例同事乙 ~50 分钟", "@示例同事乙 ~50 分钟"),
                 ("@示例同事乙？", "@示例同事乙？"), ("@示例同事乙（产品）你看下", "@示例同事乙（产品）你看下")]
        for written, want in cases:
            h = make(self)
            h.app.store.autoreply_set(TEAM, True)
            _, sent = self.answer(h, written)
            self.assertEqual(sent["text"].rsplit("\n\n", 1)[0], want, repr(written))
            self.assertEqual(sent["mentions"], [("user_example_b", "示例同事乙", 0)])

    def test_a_refused_first_answer_leaves_the_at_to_the_next(self):
        h = make(self)
        h.app.store.autoreply_set(TEAM, True)
        run = running(h, at_me(h))
        h.world.send_fail = "rejected"
        with self.assertRaises(Exception):
            h.tool("agent_reply", request=run["id"], text="接口周五前上线。")
        h.tool("agent_reply", request=run["id"], text="接口周五前上线，文档同步更新。")
        self.assertEqual(h.sent()[-1]["mentions"], [("user_example_b", "示例同事乙", 0)])

    def test_a_guest_answer_sends_no_progress_after_it(self):
        h = make(self, auto_reply_full=False)
        h.app.store.autoreply_set(TEAM, True)
        msg = at_me(h)
        run = running(h, msg)
        h.tool("agent_reply", request=run["id"], text="接口周五前上线。")
        said = h.tool("agent_reply", request=run["id"], text="接口周五前上线。", progress=True)
        self.assertIn("自动代答不发进度", said)
        self.assertEqual(len([x for x in h.sent() if x["chat"] == TEAM and x["reply_to"] == msg.id]), 1)

    def test_an_answer_that_may_have_gone_keeps_the_at_its_own(self):
        h = make(self)
        h.app.store.autoreply_set(TEAM, True)
        run = running(h, at_me(h))
        h.world.send_fail = "uncertain"
        with self.assertRaises(Exception):
            h.tool("agent_reply", request=run["id"], text="接口周五前上线。")
        before = len(h.sent())
        with self.assertRaisesRegex(HubSideError, "结果还不确定"):  # the first may have gone: never a second
            h.tool("agent_reply", request=run["id"], text="补充：文档也一起更新。")
        self.assertEqual(len(h.sent()), before)

    def test_a_restart_before_the_send_still_ats(self):
        # the answer's place was held (reply_inflight) and the extension stopped before its journal entry was taken
        h = make(self)
        h.app.store.autoreply_set(TEAM, True)
        run = running(h, at_me(h))
        with h.app.agent._lock(run["id"]):
            cur = h.app.store.run_get(run["id"])
            cur["reply_inflight"], cur["at_key"] = 1, "agent:%s:%s" % (run["id"], "0" * 32)
            h.app.store.run_put(cur)
        h.tool("agent_reply", request=run["id"], text="接口周五前上线。")
        self.assertEqual(h.sent()[-1]["mentions"], [("user_example_b", "示例同事乙", 0)])

    def test_two_answers_at_once_one_at(self):
        import threading
        h = make(self)
        h.app.store.autoreply_set(TEAM, True)
        run = running(h, at_me(h))
        errors = []

        def reply(text):
            try:
                h.tool("agent_reply", request=run["id"], text=text)
            except Exception as e:  # noqa: BLE001
                errors.append(e)

        ts = [threading.Thread(target=reply, args=("接口周五前上线。",)) for _ in range(2)]
        for t in ts:
            t.start()
        for t in ts:
            t.join(10)
        sent = [x for x in h.sent() if x["chat"] == TEAM and x["text"].endswith("Opus 5.5")]
        self.assertEqual(len(sent), 1, (sent, errors))
        self.assertEqual(sent[0]["mentions"], [("user_example_b", "示例同事乙", 0)])
        # two different answers at once: one goes (one @ gets one answer as the user), the other is refused
        h = make(self)
        h.app.store.autoreply_set(TEAM, True)
        run = running(h, at_me(h))
        errors = []
        ts = [threading.Thread(target=reply, args=(t,)) for t in ("接口周五前上线。", "文档也一起更新。")]
        for t in ts:
            t.start()
        for t in ts:
            t.join(10)
        sent = [x for x in h.sent() if x["chat"] == TEAM and x["text"].endswith("Opus 5.5")]
        self.assertEqual((len(sent), len(errors)), (1, 1), (sent, errors))
        self.assertIn("只回复一次", str(errors[0]))
        self.assertEqual(len(sent[0]["mentions"]), 1)

    def test_an_old_run_or_the_account_itself_is_never_at(self):
        h = make(self)
        h.app.store.autoreply_set(TEAM, True)
        run = running(h, at_me(h))
        cur = h.app.store.run_get(run["id"])
        self.assertEqual(h.app.agent._asker_at(dict(cur, asker_id=h.world.me.id)), None, "never the account itself")
        with h.app.agent._lock(run["id"]):  # as the runner writes it: its poll never puts back a copy read before
            cur = h.app.store.run_get(run["id"])
            for k in ("asker_id", "asker_at"):
                cur.pop(k, None)
            h.app.store.run_put(cur)  # a run started before this version
        h.tool("agent_reply", request=run["id"], text="接口周五前上线。")
        self.assertEqual(h.sent()[-1]["mentions"], [])


if __name__ == "__main__":
    unittest.main()
