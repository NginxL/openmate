"""Unit and tool-layer tests for bounded spill-to-disk and line-numbered outlines (openmate_core.spill)."""

try:
    import _runtmp  # noqa: F401
except ImportError:
    pass

import os
import re
import shutil
import stat
import sys
import tempfile
import time
import unittest

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
for p in (os.path.join(ROOT, "core"), os.path.join(ROOT, "tests")):
    if p not in sys.path:
        sys.path.insert(0, p)

from openmate_core import spill  # noqa: E402
from openmate_core import tools as toolmod  # noqa: E402
from openmate_core.backend import Chat, Message  # noqa: E402
from openmate_core.platform import Platform  # noqa: E402
from harness import Harness  # noqa: E402


class SpillUnitTest(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.mkdtemp(prefix="om-spill-test-")
        self.addCleanup(shutil.rmtree, self.tmp, True)

    def test_short_text_returns_verbatim_without_creating_files(self):
        short = "测试群（群，chat=G1），2 条，从旧到新：\n[1] 12-24 10:00 张三: 你好 (id=m1)\n[2] 12-24 10:01 李四: 收到 (id=m2)"
        out = spill.spill_if_large(short, header="测试群", item_count=2, spill_dir=self.tmp)
        self.assertEqual(out, short)
        self.assertEqual(os.listdir(self.tmp), [])

    def test_oversized_text_spills_with_0700_dir_0600_file_neutral_name_and_bounded_outline(self):
        base_at = 1766541600.0
        lines = ["项目群（群，chat=123@chatroom），60 条，从旧到新："]
        entries = []
        cur = 2
        secret_phrase = "绝密项目代号Alpha999"
        for i in range(60):
            if i == 10:
                body = "[聊天记录] 架构评审\n" + "\n".join("成员%d: 讨论细节 %s %s" % (k, secret_phrase, "细节" * 40) for k in range(25))
            else:
                body = "发言内容 %d %s %s" % (i, secret_phrase, "内容" * 100)
            block = "[%d] 12-24 %02d:%02d 成员%d: %s (id=m%d)" % (
                i + 1, 9 + (i // 10), i % 60, i % 5, body, i + 1
            )
            span = len(block.splitlines())
            lines.append(block)
            entries.append({
                "start_line": cur,
                "end_line": cur + span - 1,
                "at": base_at + i * 600,
                "sender": "成员%d" % (i % 5),
                "topic": ("root_%d" % (i // 15)) if i % 3 == 0 else "",
                "text": body,
                "is_forward": i == 10,
            })
            cur += span
        footer = "更早的消息：before=1"
        lines.append(footer)
        full = "\n".join(lines)
        self.assertGreater(len(full.encode("utf-8")), spill.SPILL_THRESHOLD_BYTES)

        out = spill.spill_if_large(
            full,
            header="项目群（群，chat=123@chatroom）",
            entries=entries,
            item_count=60,
            footer=footer,
            spill_dir=self.tmp,
        )
        self.assertIn("完整文件：", out)
        self.assertIn("60 条消息", out)
        self.assertIn(footer, out)
        self.assertIn("按行读取提示：", out)
        self.assertIn("合并转发", out)

        m = re.search(r"完整文件：(\S+)", out)
        self.assertIsNotNone(m, out)
        path = m.group(1)
        self.assertTrue(os.path.isabs(path))
        self.assertTrue(os.path.isfile(path))
        # Neutral filename: never contains sensitive message text or chat id.
        fname = os.path.basename(path)
        self.assertRegex(fname, r"^msg-\d+-[0-9a-f]{16}\.txt$")
        self.assertNotIn(secret_phrase, fname)
        self.assertNotIn("chatroom", fname)

        # Verify 0700 directory and 0600 file permissions.
        dir_mode = stat.S_IMODE(os.stat(os.path.dirname(path)).st_mode)
        file_mode = stat.S_IMODE(os.stat(path).st_mode)
        self.assertEqual(dir_mode, 0o700)
        self.assertEqual(file_mode, 0o600)

        # Verify outline line count <= 40.
        outline_lines = [ln for ln in out.splitlines() if ln.startswith("- L")]
        self.assertGreater(len(outline_lines), 0)
        self.assertLessEqual(len(outline_lines), spill.OUTLINE_MAX_LINES)

        # Verify complete lossless file content.
        with open(path, encoding="utf-8") as f:
            self.assertEqual(f.read(), full)

    def test_outline_never_exceeds_40_lines_for_many_segments_and_covers_full_range(self):
        base_at = 1766541600.0
        entries = []
        for i in range(120):
            entries.append({
                "start_line": i * 3 + 2,
                "end_line": i * 3 + 4,
                "at": base_at + i * 3600,  # each in its own hourly bucket
                "sender": "发言人%d" % (i % 7),
                "topic": "topic_%d" % i,
                "text": "第 %d 段讨论" % i,
            })
        outline = spill.build_outline(entries, max_lines=40)
        self.assertEqual(len(outline), 40)
        self.assertTrue(outline[0].startswith("- L2-"))
        self.assertIn("-L361 |", outline[-1])

    def test_symlink_at_default_dir_is_rejected(self):
        uid = os.getuid()
        target = os.path.join(self.tmp, "decoy")
        os.mkdir(target)
        link_path = os.path.join(self.tmp, "openmate-spill-%d" % uid)
        os.symlink(target, link_path)
        chosen = spill.private_spill_dir(self.tmp)
        self.assertNotEqual(os.path.realpath(chosen), os.path.realpath(target))
        self.assertEqual(stat.S_IMODE(os.stat(chosen).st_mode), 0o700)


class MessagesToolSpillIntegrationTest(unittest.TestCase):
    def test_messages_tool_keeps_short_verbatim_and_spills_oversized(self):
        h = Harness(self)
        h.sign_in()
        now = time.time()
        h.app.store.upsert_chat(Chat(id="C_SHORT", kind="group", name="短群"))
        h.app.store.add_messages([
            Message(id="s1", chat_id="C_SHORT", position=1, sender_id="u1", sender_name="小王",
                    text="普通短消息", at=now - 10),
        ], from_history=True)
        short_out = toolmod.call_tool(h.app, {"name": h.app.cid + "_messages", "args": {"chat": "C_SHORT"}})["text"]
        self.assertIn("普通短消息", short_out)
        self.assertNotIn("完整文件：", short_out)

        h.app.store.upsert_chat(Chat(id="C_LONG", kind="group", name="超长群"))
        big_msgs = []
        for idx in range(30):
            txt = ("[聊天记录] 长合并转发\n" + "\n".join("同学%d: 很长的讨论内容 %s" % (k, "甲乙丙丁" * 20) for k in range(15))
                   if idx == 5 else "第%d条长消息：" % idx + "正文内容" * 180)
            big_msgs.append(Message(
                id="b%d" % idx, chat_id="C_LONG", position=idx + 1,
                sender_id="u%d" % (idx % 4), sender_name="成员%d" % (idx % 4),
                text=txt, at=now - (30 - idx) * 60,
            ))
        h.app.store.add_messages(big_msgs, from_history=True)
        long_out = toolmod.call_tool(h.app, {
            "name": h.app.cid + "_messages",
            "args": {"chat": "C_LONG", "limit": 30},
        })["text"]
        self.assertIn("完整文件：", long_out)
        self.assertIn("30 条消息", long_out)
        self.assertIn("合并转发", long_out)
        self.assertIn("更早的消息：before=1", long_out)
        m = re.search(r"完整文件：(\S+)", long_out)
        self.assertIsNotNone(m)
        spilled_path = m.group(1)
        self.assertEqual(stat.S_IMODE(os.stat(spilled_path).st_mode), 0o600)
        outline_lines = [ln for ln in long_out.splitlines() if ln.startswith("- L")]
        self.assertLessEqual(len(outline_lines), 40)
        with open(spilled_path, encoding="utf-8") as f:
            raw = f.read()
        self.assertIn("第0条长消息：", raw)
        self.assertIn("第29条长消息：", raw)
        self.assertIn("[聊天记录] 长合并转发", raw)


if __name__ == "__main__":
    unittest.main()
