"""App configuration and archive integration for Feishu's opt-in message retention."""

try:  # first: every temporary directory of this run in one, removed at its end
    import _runtmp  # noqa: F401
except ImportError:  # (started by its path from elsewhere: its directory is not on the path)
    pass
import os
import tempfile
import time
import unittest

from harness import ConnectorApp, openmate_feishu
from openmate_core.backend import Chat, Message
from openmate_core.store import Store

DAY = 86400.0


def seed(app, chat_id, now, age, count=305):
    store = app.store
    store.upsert_chat(Chat(chat_id, "dm", chat_id))
    return store.add_messages([Message(str(i), chat_id, i, at=now - age, text="fixture")
                               for i in range(1, count + 1)], from_history=True, now=now - 2 * DAY)


def counts(app) -> dict:
    out: dict = {}
    for r in app.store.archive_rows(0, 100000):
        out[r["chat_id"]] = out.get(r["chat_id"], 0) + 1
    return out


class RetentionTest(unittest.TestCase):
    def app(self, platform=None, **config):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        app = ConnectorApp(platform or openmate_feishu.platform(), env={})
        app.config.update(config)
        app.store = Store(os.path.join(tmp.name, "test.db"))
        self.addCleanup(app.shutdown)
        return app

    def test_off_by_default_keeps_everything(self):
        app = self.app()
        now = time.time()
        seed(app, "old", now, 70 * DAY)
        before = counts(app)
        self.assertEqual(app.prune_messages(now=now), 0)
        self.assertEqual(counts(app), before)

    def test_old_messages_go_and_each_chat_keeps_its_newest_300(self):
        app = self.app(message_retention_days=30)
        now = time.time()
        self.assertEqual(app.prune_messages(now=now - 7 * DAY), 0)
        seed(app, "old-a", now, 31 * DAY)
        seed(app, "old-b", now, 31 * DAY, 310)
        seed(app, "small", now, 70 * DAY, 299)
        before = counts(app)
        self.assertEqual(app.prune_messages(now=now), 15)
        self.assertEqual(counts(app), {**before, "old-a": 300, "old-b": 300})
        self.assertEqual(app.store.messages_before("old-a", None, 300)[0]["position"], 6)
        self.assertEqual(app.prune_messages(now=now), 0)

    def test_messages_inside_the_window_stay(self):
        app = self.app(message_retention_days=30)
        now = time.time()
        rows = seed(app, "recent", now, 29 * DAY)
        app.m_archive_changes({"cursor": str(rows[-1]["seq"])})
        before = counts(app)
        self.assertEqual(app.prune_messages(now=now), 0)
        self.assertEqual(counts(app), before)

    def test_without_archive_progress_the_first_prune_keeps_even_very_old_messages(self):
        app = self.app(message_retention_days=30)
        now = time.time()
        seed(app, "old", now, 70 * DAY)
        before = counts(app)
        self.assertEqual(app.prune_messages(now=now), 0)
        self.assertEqual(counts(app), before)

    def test_while_the_knowledge_base_reads_only_what_it_read_goes(self):
        app = self.app(message_retention_days=30)
        now = time.time()
        rows = seed(app, "old", now, 70 * DAY)
        mid = rows[2]["seq"]
        app.m_archive_changes({"cursor": str(mid)})
        self.assertEqual(app.prune_messages(now=now), 3)
        left = {r["seq"] for r in app.store.archive_rows(0, 1000)}
        self.assertEqual({r["seq"] for r in rows} & left, {r["seq"] for r in rows[3:]})

    def test_once_archive_progress_is_stale_the_configured_window_applies(self):
        app = self.app(message_retention_days=30)
        now = time.time()
        seed(app, "old", now, 31 * DAY)
        app.store.acknowledge_message_archive(0, now=now - 7 * DAY)
        app.m_archive_changes({"cursor": "0"})
        self.assertEqual(app.prune_messages(now=now - 1), 0)
        self.assertEqual(app.prune_messages(now=now), 5)
        self.assertEqual(counts(app)["old"], 300)

    def test_wechat_has_no_such_setting(self):
        import test_wechat_platform  # noqa: F401  (puts openmate-wechat on the path)
        import openmate_wechat

        app = self.app(platform=openmate_wechat.platform(), message_retention_days=1)
        self.assertEqual(app._retention_days(), 0, "a setting WeChat's manifest lacks is never acted on")


if __name__ == "__main__":
    unittest.main()
