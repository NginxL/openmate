"""sender_kinds (Feishu, off by default): what OpenMate hands over says who wrote each message, the user ("self"),
someone else ("other") or a program ("bot", as the service told it: People), in the knowledge base's archive, a
thread's page, the Inbox's tags and the context lines the models read. Off: nothing of it, as before."""

try:  # first: every temporary directory of this run in one, removed at its end
    import _runtmp  # noqa: F401
except ImportError:  # (started by its path from elsewhere: its directory is not on the path)
    pass
import unittest

from harness import Harness, wait_until
from test_blocked import archived

TEAM = "chat_example_team"
BOT = "bot_example_notice"  # the fixture's bot: people_kinds says "bot"


def things(h):
    return {t["thread"]: t for t in h.c("inbox.collect")["things"]}


def ready(test, **cfg):
    h = Harness(test, config=cfg)
    h.sign_in()
    wait_until(lambda: len(things(h)) >= 4, what="the seeded chats")
    return h


class SenderKindsTest(unittest.TestCase):
    def setUp(self):
        self.h = ready(self, sender_kinds=True)
        h = self.h
        self.mine = h.world.push(TEAM, "me", "我先看看")
        self.bot = h.world.push(TEAM, BOT, "构建失败：main 第 12 次")
        self.other = h.world.push(TEAM, "user_example_a", "@示例用户 帮忙看下构建", at_me=True)
        h.app.store.set_people_kinds({BOT: "bot", "user_example_a": "user"})

    def test_the_archive_and_a_thread_s_page_say_who_wrote(self):
        h = self.h
        kinds = {m["id"]: m.get("sender_kind") for m in wait_until(
            lambda: (lambda a: a if any(m["id"] == self.other.id for m in a) else None)(archived(h)), what="archived")}
        self.assertEqual((kinds[self.mine.id], kinds[self.bot.id], kinds[self.other.id]), ("self", "bot", "other"))
        page = {m["id"]: m for m in h.c("thread.page", thread=TEAM, limit=50)["messages"]}
        self.assertEqual((page[self.mine.id]["sender_kind"], page[self.bot.id]["sender_kind"],
                          page[self.other.id]["sender_kind"]), ("self", "bot", "other"))

    def test_the_inbox_s_tags_and_context_say_it(self):
        t = wait_until(lambda: (lambda x: x if x and x["last"] == self.other.id else None)(things(self.h).get(TEAM)),
                       what="the team's item")
        self.assertIn({"key": "sender_kind", "value": "other", "name": "他人"}, t["tags"])
        self.assertIn("示例通知机器人（机器人）: 构建失败", t["context"])
        self.assertNotIn("示例同事甲（机器人）", t["context"])

    def test_a_sender_not_known_yet_is_someone_else(self):
        h = self.h
        stranger = h.world.push(TEAM, "user_example_new", "新来的")
        page = {m["id"]: m for m in h.c("thread.page", thread=TEAM, limit=50)["messages"]}
        self.assertEqual(page[stranger.id]["sender_kind"], "other")


class SenderKindsOffTest(unittest.TestCase):
    def test_off_by_default_nothing_is_added(self):
        h = ready(self)
        bot = h.world.push(TEAM, BOT, "构建失败")
        h.app.store.set_people_kinds({BOT: "bot"})
        page = h.c("thread.page", thread=TEAM, limit=50)["messages"]
        self.assertFalse(any("sender_kind" in m for m in page))
        got = wait_until(lambda: (lambda a: a if any(m["id"] == bot.id for m in a) else None)(archived(h)), what="archived")
        self.assertFalse(any("sender_kind" in m for m in got))
        for t in things(h).values():
            self.assertFalse(any(tag["key"] == "sender_kind" for tag in t.get("tags") or []))
            self.assertNotIn("（机器人）", t["context"])


class WechatSenderKindsTest(unittest.TestCase):
    def test_wechat_has_no_such_setting(self):
        from test_wechat_platform import wechat

        h = wechat(self)
        h.app.config["sender_kinds"] = True  # a config may carry it: WeChat's manifest has no such setting
        page = h.c("thread.page", thread="chat_example_dm_a", limit=50)["messages"]
        self.assertFalse(any("sender_kind" in m for m in page))


if __name__ == "__main__":
    unittest.main()
