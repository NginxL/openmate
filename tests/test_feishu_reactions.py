"""Emoji in Feishu messages and two writes as the user (openmate_feishu/reactions.py), and the archive's reactions
(archive_reactions.py, nwverse/persona #35858):

- matefeishu_message_emotions: the inline keys and how many put each reaction, never who (larkx #2003);
- matefeishu_react: a reaction put or taken back as the user, each time after a confirm card; checked, once per request
  id, read back; an outcome not known is never tried again by itself (larkx #2006);
- matefeishu_mark_read: a chat marked read as the user up to a known incoming message, each time after a confirm card
  that says the other side may see it; nothing else ever marks read (larkx #2057);
- archive.changes: a message's reactions ({key, count, mine}); the user's own later ones hand it again with
  reactions_updated. WeChat: none of it."""

try:  # first: every temporary directory of this run in one, removed at its end
    import _runtmp  # noqa: F401
except ImportError:  # (started by its path from elsewhere: its directory is not on the path)
    pass
import json
import time
import unittest
from unittest.mock import patch

from harness import HubSideError, wait_until
from openmate_core import archive_reactions
from openmate_core.backend import Message
from test_agent import agent, ask, running

TEAM, DM = "chat_example_team", "chat_example_dm_a"
CID = "matefeishu"


def kept(h, chat, text, sender="user_example_a", **kw):
    m = h.world.push(chat, sender, text, **kw)
    wait_until(lambda: h.app.store.message(chat, m.id), what="kept")
    return m


def emotions(h, chat, ids):
    return json.loads(h.tool("message_emotions", chat=chat, message_ids=ids))


class EmotionsToolTest(unittest.TestCase):
    def test_inline_keys_and_counts_never_who(self):
        h = agent(self, agent=False)
        m = kept(h, TEAM, "好的[表情:THUMBSUP][表情:OK]")
        plain = kept(h, TEAM, "没有表情")
        h.world.others_reacted[m.id] = {"THUMBSUP": 3}
        h.world.others_reacted[plain.id] = {"DONE": 1}
        got = emotions(h, TEAM, [m.id, plain.id, "not_known"])
        self.assertEqual(got, {m.id: {"inline": ["THUMBSUP", "OK"], "reactions": {"THUMBSUP": 3}},
                               plain.id: {"reactions": {"DONE": 1}}})
        self.assertNotIn("user_example", json.dumps(got))

    def test_another_chat_s_message_is_not_known_here(self):
        h = agent(self, agent=False)
        m = kept(h, DM, "[表情:OK]")
        self.assertEqual(emotions(h, TEAM, [m.id]), {})

    def test_an_older_bare_reading_is_read_again_and_taken_only_when_the_rest_reads_the_same(self):
        h = agent(self, agent=False)
        same = kept(h, TEAM, "看[表情]了")
        changed = kept(h, TEAM, "改[表情]过")
        again = {same.id: "看[表情:SMILE]了", changed.id: "后来改了[表情:SMILE]"}
        h.app.backend.quoted_message = lambda chat, mid: Message(mid, chat, 1, text=again[mid]) if mid in again else None
        got = emotions(h, TEAM, [same.id, changed.id])
        self.assertEqual(got, {same.id: {"inline": ["SMILE"]}})

    def test_reactions_not_read_leave_the_inline_keys(self):
        h = agent(self, agent=False)
        m = kept(h, TEAM, "[表情:OK]")
        h.world.counts_fail = True
        self.assertEqual(emotions(h, TEAM, [m.id]), {m.id: {"inline": ["OK"]}})

    def test_one_to_fifty_ids(self):
        h = agent(self, agent=False)
        for ids in ([], ["x"] * 51, [" padded "], "one"):
            with self.subTest(ids=ids), self.assertRaises(HubSideError):
                h.tool("message_emotions", chat=TEAM, message_ids=ids)


class BangWithEmotionsTest(unittest.TestCase):
    def test_a_mark_with_only_keyed_emotions_asks_nothing_on_feishu_only(self):
        from openmate_core.agent import match_bang

        self.assertIsNone(match_bang("！[表情:THUMBSUP]", keyed=True))
        self.assertIsNone(match_bang("！😂[表情:THUMBSUP][捂脸]", keyed=True))
        self.assertEqual(match_bang("！看下这个[表情:OK]", keyed=True), "看下这个[表情:OK]")
        self.assertEqual(match_bang("！😂[表情:THUMBSUP]"), "😂[表情:THUMBSUP]", "elsewhere as before")
        self.assertTrue(agent(self, agent=False).app.agent.keyed_emotions)

    def test_wechat_reads_it_as_before(self):
        from test_wechat_platform import wechat

        self.assertFalse(wechat(self).app.agent.keyed_emotions)


class ReactTest(unittest.TestCase):
    def setUp(self):
        self.h = agent(self, agent=False)
        self.m = kept(self.h, TEAM, "方案我看完了")

    def args(self, **kw):
        return dict({"chat": TEAM, "message_id": self.m.id, "key": "THUMBSUP", "active": True}, **kw)

    def test_listed_and_every_call_is_a_card(self):
        names = [a["name"] for a in self.h.c("actions.list")["tools"]]
        self.assertIn(CID + "_react", names)
        self.assertNotIn(CID + "_react", [t["name"] for t in self.h.c("tools.list")["tools"]], "never a read tool")
        d = self.h.c("actions.describe", name=CID + "_react", args=self.args())
        self.assertIn("以你本人的身份", d["summary"])
        self.assertIn("添加表情回应 THUMBSUP", d["summary"])
        self.assertIn("方案我看完了", d["summary"])
        self.assertEqual(d["action"], {"name": CID + "_react", "visible": "示例项目群"})
        off = self.h.c("actions.describe", name=CID + "_react", args=self.args(active=False))
        self.assertIn("撤掉表情回应 THUMBSUP", off["summary"])
        self.assertEqual(self.h.world.reactions, [], "a card changes nothing")

    def test_put_read_back_once_per_request_and_taken_back(self):
        h = self.h
        res = h.c("actions.do", name=CID + "_react", args=self.args(), request_id="r1")
        self.assertEqual(res["text"], "已添加表情回应 THUMBSUP")
        self.assertEqual(h.world.reactions, [(TEAM, self.m.id, "THUMBSUP")])
        asks = len(h.world.counts_asks)
        again = h.c("actions.do", name=CID + "_react", args=self.args(), request_id="r1")
        self.assertEqual(again, res)
        self.assertEqual(h.world.reactions, [(TEAM, self.m.id, "THUMBSUP")], "the same request id: once")
        self.assertEqual(len(h.world.counts_asks), asks)
        off = h.c("actions.do", name=CID + "_react", args=self.args(active=False), request_id="r2")
        self.assertEqual(off["text"], "已撤掉表情回应 THUMBSUP")
        self.assertEqual(h.world.reactions, [])

    def test_not_confirmed_is_uncertain_and_never_tried_again(self):
        h = self.h
        h.world.react_unapplied = True
        with self.assertRaises(HubSideError) as e:
            h.c("actions.do", name=CID + "_react", args=self.args(), request_id="r1")
        self.assertIn("不确定", e.exception.message)
        h.world.react_unapplied = False
        with self.assertRaises(HubSideError) as e:
            h.c("actions.do", name=CID + "_react", args=self.args(), request_id="r1")
        self.assertIn("不会再发", e.exception.message)
        self.assertEqual(h.world.reactions, [], "not tried again")

    def test_targets_are_checked(self):
        h = self.h
        other = kept(h, DM, "别的会话的")
        system = kept(h, TEAM, "示例同事甲 加入了群聊", type="SYSTEM")
        for args, words in ((self.args(chat=DM), "没有这条消息"), (self.args(message_id=other.id), "没有这条消息"),
                            (self.args(message_id=system.id), "系统消息"), (self.args(key="no good"), "key"),
                            (self.args(key="<b>"), "key"), (self.args(active="yes"), "active"),
                            ({"chat": TEAM, "message_id": self.m.id, "key": "OK"}, "active")):
            for method in ("actions.describe", "actions.do"):
                with self.subTest(args=args, method=method), self.assertRaises(HubSideError) as e:
                    h.c(method, name=CID + "_react", args=args, request_id="r-%s" % method)
                self.assertIn(words, e.exception.message)
        self.assertEqual(h.world.reactions, [])


class MarkReadTest(unittest.TestCase):
    def setUp(self):
        self.h = agent(self, agent=False)
        self.m = kept(self.h, DM, "周五的材料到了吗")

    def args(self, **kw):
        return dict({"chat": DM, "message_id": self.m.id}, **kw)

    def test_every_call_is_a_card_that_says_they_may_see_it(self):
        self.assertIn(CID + "_mark_read", [a["name"] for a in self.h.c("actions.list")["tools"]])
        d = self.h.c("actions.describe", name=CID + "_mark_read", args=self.args())
        self.assertIn("标为已读", d["summary"])
        self.assertIn("对方可能会看到你已读", d["summary"])
        self.assertIn("周五的材料到了吗", d["summary"])
        self.assertEqual(self.h.world.marked_read, [], "a card marks nothing")

    def test_marked_with_its_own_position_once_per_request(self):
        h = self.h
        res = h.c("actions.do", name=CID + "_mark_read", args=self.args(), request_id="m1")
        self.assertEqual(res["text"], "已标为已读")
        self.assertEqual(h.world.marked_read, [(DM, self.m.id, self.m.position)])
        self.assertEqual(h.c("actions.do", name=CID + "_mark_read", args=self.args(), request_id="m1"), res)
        self.assertEqual(len(h.world.marked_read), 1)

    def test_not_confirmed_is_an_error_never_tried_again(self):
        h = self.h
        h.world.mark_read_unconfirmed = True
        with self.assertRaises(HubSideError) as e:
            h.c("actions.do", name=CID + "_mark_read", args=self.args(), request_id="m1")
        self.assertIn("没有确认已读", e.exception.message)
        with self.assertRaises(HubSideError):
            h.c("actions.do", name=CID + "_mark_read", args=self.args(), request_id="m1")
        self.assertEqual(len(h.world.marked_read), 1)

    def test_targets_are_checked(self):
        h = self.h
        mine = kept(h, DM, "我自己说的", sender="me")
        system = kept(h, DM, "你们已经成为好友", type="SYSTEM")
        team = kept(h, TEAM, "群里的一条")
        reply = kept(h, TEAM, "话题里的回复", root_id=team.id)
        for args, words in ((self.args(chat=TEAM), "没有这条消息"), (self.args(message_id="nope"), "没有这条消息"),
                            (self.args(message_id=mine.id), "自己发的"), (self.args(message_id=system.id), "系统消息"),
                            ({"chat": TEAM, "message_id": reply.id}, "话题里的回复"), ({"chat": DM}, "缺少")):
            for method in ("actions.describe", "actions.do"):
                with self.subTest(args=args, method=method), self.assertRaises(HubSideError) as e:
                    h.c(method, name=CID + "_mark_read", args=args, request_id="x-%s" % method)
                self.assertIn(words, e.exception.message)
        h.app.store._db.execute("UPDATE messages SET position = 0 WHERE id = ?", (self.m.id,))
        h.app.store._db.commit()
        with self.assertRaises(HubSideError) as e:
            h.c("actions.describe", name=CID + "_mark_read", args=self.args())
        self.assertIn("位置", e.exception.message)
        self.assertEqual(h.world.marked_read, [])

    def test_nothing_else_ever_marks_read(self):
        h = agent(self)
        kept(h, TEAM, "新消息")
        h.tool("messages", chat=TEAM, limit=50)
        h.tool("messages", chat=DM, limit=2)
        h.tool("chats")
        h.c("archive.changes", cursor="", limit=100)
        h.c("inbox.list") if "inbox.list" in getattr(h.app, "methods", {}) else None
        running(h, ask(h, "/agent 看下"))
        time.sleep(0.3)
        self.assertEqual(h.world.marked_read, [])


class ArchiveReactionsTest(unittest.TestCase):
    def setUp(self):
        patcher = patch.object(archive_reactions, "DEBOUNCE", 0.05)
        patcher.start()
        self.addCleanup(patcher.stop)

    def archive(self, h, cursor=""):
        """Every page from the cursor on, as one: {"batches": [...], "next": the last cursor}."""
        batches = []
        for _ in range(20):
            res = h.c("archive.changes", cursor=cursor, limit=100)
            batches += res["batches"]
            cursor = res["next"]
            if not res["more"]:
                return {"batches": batches, "next": cursor}
        self.fail("archive.changes never ended")

    def lines(self, batch, mid):
        return [m for b in batch["batches"] for m in b["messages"] if m["id"] == mid]

    def test_the_user_s_later_reaction_hands_the_message_again(self):
        h = agent(self, agent=False)
        m = kept(h, TEAM, "这个方案不错")
        first = self.archive(h)
        self.assertEqual([("reactions" in x) for x in self.lines(first, m.id)], [False], "none read: no field")
        h.world.others_reacted[m.id] = {"THUMBSUP": 2}
        h.world.react_as_me(m.id, kind="THUMBSUP")
        wait_until(lambda: h.app.store.reactions_latest(TEAM, [m.id]), what="read again")
        later = self.archive(h, first["next"])
        got = self.lines(later, m.id)
        self.assertEqual(len(got), 1)
        self.assertEqual(got[0]["reactions"], [{"key": "THUMBSUP", "count": 3, "mine": True}])
        self.assertTrue(got[0]["reactions_updated"])
        self.assertEqual(got[0]["text"], "这个方案不错", "the message whole")
        self.assertIn(":reactions=", later["next"])
        self.assertEqual(self.lines(self.archive(h, later["next"]), m.id), [], "handed once")
        h.world.unreact_as_me(m.id)
        wait_until(lambda: h.app.store.reactions_latest(TEAM, [m.id])[m.id][0]["mine"] is False, what="taken back")
        gone = self.lines(self.archive(h, later["next"]), m.id)
        self.assertEqual(gone[0]["reactions"], [{"key": "THUMBSUP", "count": 2, "mine": False}])

    def test_a_group_s_changed_reactions_say_whether_it_is_muted(self):
        from test_inbox_topics import CHATTER, signed_in

        h = signed_in(self, mute_ok=True, mutes={CHATTER: True, TEAM: False})
        loud, quiet = kept(h, TEAM, "普通群里的"), kept(h, CHATTER, "免打扰群里的")
        cursor = self.archive(h)["next"]
        for m in (loud, quiet):
            h.world.react_as_me(m.id, kind="OK")
        wait_until(lambda: h.app.store.reactions_latest(CHATTER, [quiet.id])
                   and h.app.store.reactions_latest(TEAM, [loud.id]), what="read again")
        got = {b["chat"]["id"]: b for b in self.archive(h, cursor)["batches"]}
        self.assertIs(got[CHATTER]["chat"].get("muted"), True, "as its messages' own batches say")
        self.assertIs(got[TEAM]["chat"].get("muted"), False)
        self.assertEqual([m["id"] for m in got[CHATTER]["messages"]], [quiet.id])

    def test_a_message_archived_after_its_reactions_were_read_carries_them(self):
        h = agent(self, agent=False)
        m = kept(h, TEAM, "先点了表情再归档")
        h.app.reaction_archive.note(TEAM, m.id, [{"key": "OK", "count": 1, "mine": True}])
        line = self.lines(self.archive(h), m.id)[0]
        self.assertEqual(line["reactions"], [{"key": "OK", "count": 1, "mine": True}])

    def test_the_reactions_this_program_puts_on_a_request_are_not_the_user_s(self):
        h = agent(self, agent_ack_reaction="THINKING")
        msg = ask(h, "/agent 看下")
        running(h, msg)
        h.world.react_as_me(msg.id, kind="THINKING")
        wait_until(lambda: h.app.store.reactions_latest(msg.chat_id, [msg.id]), what="read again")
        self.assertEqual(h.app.store.reactions_latest(msg.chat_id, [msg.id])[msg.id],
                         [{"count": 1, "key": "THINKING", "mine": False}])

    def test_nor_on_an_old_request_many_runs_later(self):
        h = agent(self, agent=False)
        m = kept(h, TEAM, "这个谁看下")
        for i in range(60):  # the oldest of them asked by this message
            run = h.app.agent._new_run({"chat_id": TEAM, "id": m.id if i == 0 else "later_%d" % i}, "x", 1000.0 + i)
            h.app.store.run_put(dict(run, kind="auto", state="done"))
        h.app.reaction_archive.note(TEAM, m.id, [{"key": "DONE", "count": 1, "mine": True}])
        self.assertEqual(h.app.store.reactions_latest(TEAM, [m.id])[m.id], [{"count": 1, "key": "DONE", "mine": False}])

    def test_a_confirmed_react_updates_the_archive(self):
        h = agent(self, agent=False)
        m = kept(h, TEAM, "收到")
        cursor = self.archive(h)["next"]
        h.c("actions.do", name=CID + "_react", args={"chat": TEAM, "message_id": m.id, "key": "OK", "active": True},
            request_id="r1")
        got = self.lines(self.archive(h, cursor), m.id)
        self.assertEqual(got[0]["reactions"], [{"key": "OK", "count": 1, "mine": True}])

    def test_wechat_archive_is_as_before(self):
        from test_wechat_platform import wechat

        from openmate_wechat import backend as wb

        wb.PERSONS.add(DM)  # a direct chat: archived
        self.addCleanup(wb.PERSONS.discard, DM)
        h = wechat(self)
        self.assertFalse(h.app.platform.archive_reactions)
        self.assertIsNone(h.app.backend.on_own_reactions, "nothing listens")
        batch = self.archive(h)
        ids = [m["id"] for b in batch["batches"] if b["chat"]["id"] == DM for m in b["messages"]]
        self.assertTrue(ids)
        h.world.react_as_me(ids[-1], kind="THUMBSUP")
        time.sleep(0.2)
        self.assertEqual(h.app.store.reactions_latest(DM, ids), {})
        again = self.archive(h)
        self.assertEqual(again, batch, "the same as before")
        self.assertNotIn("reactions", json.dumps(batch))
        self.assertNotIn(":", batch["next"])

if __name__ == "__main__":
    unittest.main()
