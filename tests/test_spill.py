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


class SpillReviewFixesTest(unittest.TestCase):
    """Regression & negative tests for wx-spill-privacy, wx-spill-remote, and wx-outline-lines."""

    def setUp(self):
        self.tmp = tempfile.mkdtemp(prefix="om-spill-rev-")
        self.addCleanup(shutil.rmtree, self.tmp, True)

    def test_p1_09_wx_spill_privacy_account_isolation_quota_write_failure_and_startup_prune(self):
        from unittest import mock

        # 1. Account-isolated 0700 directories with hashed names (no plaintext account id).
        p_a = spill.write_spill_file("alpha\n" * 10, spill_dir=self.tmp, account_id="wxid_secret_alice", chat_id="C1")
        p_b = spill.write_spill_file("beta\n" * 10, spill_dir=self.tmp, account_id="wxid_secret_bob", chat_id="C1")
        dir_a = os.path.dirname(p_a)
        dir_b = os.path.dirname(p_b)
        self.assertNotEqual(dir_a, dir_b)
        self.assertNotIn("alice", dir_a)
        self.assertNotIn("bob", dir_b)
        self.assertEqual(stat.S_IMODE(os.stat(dir_a).st_mode), 0o700)
        self.assertEqual(stat.S_IMODE(os.stat(dir_b).st_mode), 0o700)
        self.assertEqual(stat.S_IMODE(os.stat(p_a).st_mode), 0o600)

        # 2. Total file-count and byte quotas evict oldest entries across subdirectories.
        q_root = tempfile.mkdtemp(prefix="om-spill-quota-")
        self.addCleanup(shutil.rmtree, q_root, True)
        paths = []
        for i in range(6):
            p = spill.write_spill_file(
                ("row-%d-" % i) + ("X" * 400),
                spill_dir=q_root,
                account_id="acct_%d" % (i % 2),
                chat_id="C1",
                max_files=3,
                max_bytes=1500,
            )
            os.utime(p, (1000 + i, 1000 + i))
            paths.append(p)
        top = spill.private_spill_dir(q_root)
        spill.prune_spill_dir(top, max_files=3, max_bytes=1500, now=2000)
        remaining = []
        for root, _, names in os.walk(top):
            remaining.extend(os.path.join(root, n) for n in names if n.endswith(".txt"))
        self.assertLessEqual(len(remaining), 3)
        self.assertLessEqual(sum(os.path.getsize(x) for x in remaining), 1500)

        # 3. Write failure cleans up partial file immediately (zero leftover fragments).
        fail_root = tempfile.mkdtemp(prefix="om-spill-fail-")
        self.addCleanup(shutil.rmtree, fail_root, True)
        real_write = os.write
        calls = {"n": 0}

        def flaky_write(fd, data):
            calls["n"] += 1
            if calls["n"] == 1:
                raise OSError("simulated ENOSPC")
            return real_write(fd, data)

        with mock.patch("openmate_core.spill.os.write", side_effect=flaky_write):
            with self.assertRaises(OSError):
                spill.write_spill_file("payload" * 100, spill_dir=fail_root, account_id="acct_fail", chat_id="C1")
        leftovers = []
        for root, _, names in os.walk(fail_root):
            leftovers.extend(names)
        self.assertEqual(leftovers, [], "partial file must be unlinked immediately on write error")

        # 4. Startup prune removes >64 expired files in one sweep (no 64-entry blind spot).
        bulk_root = tempfile.mkdtemp(prefix="om-spill-bulk-")
        self.addCleanup(shutil.rmtree, bulk_root, True)
        bulk_paths = []
        for i in range(80):
            bp = spill.write_spill_file("old-%d" % i, spill_dir=bulk_root, account_id="acct_old", chat_id="C1",
                                        max_files=200)
            bulk_paths.append(bp)
        for bp in bulk_paths:
            os.utime(bp, (100.0, 100.0))
        removed = spill.prune_spill_root(bulk_root, ttl=3600.0, now=10_000.0)
        self.assertEqual(removed, 80)

    def test_p1_10_wx_spill_remote_account_chat_bound_line_paging_for_feishu_and_wechat(self):
        from openmate_core.wire import RPCError

        # Test both Feishu (default connector) and WeChat platform compatibility.
        wx_dir = os.path.join(ROOT, "extensions", "openmate-wechat")
        if wx_dir not in sys.path:
            sys.path.insert(0, wx_dir)
        import openmate_wechat
        for label, plat in (("feishu", None), ("wechat", openmate_wechat.platform())):
            with self.subTest(platform=label):
                h = Harness(self, platform=plat) if plat is not None else Harness(self)
                h.sign_in()
                now = time.time()
                # Short chat stays 100% verbatim.
                h.app.store.upsert_chat(Chat(id="C_SHORT_" + label, kind="group", name="短群"))
                h.app.store.add_messages([
                    Message(id="s1", chat_id="C_SHORT_" + label, position=1, sender_id="u1",
                            sender_name="小王", text="短消息原样直出", at=now - 10),
                ], from_history=True)
                short_res = toolmod.call_tool(h.app, {
                    "name": h.app.cid + "_messages",
                    "args": {"chat": "C_SHORT_" + label},
                })["text"]
                self.assertIn("短消息原样直出", short_res)
                self.assertNotIn("spill_id=", short_res)

                # Oversized chat spills and provides remote-readable spill_id.
                chat_id = "C_BIG_" + label
                other_chat = "C_OTHER_" + label
                h.app.store.upsert_chat(Chat(id=chat_id, kind="group", name="大群"))
                h.app.store.upsert_chat(Chat(id=other_chat, kind="group", name="别群"))
                msgs = [
                    Message(
                        id="m%d" % idx, chat_id=chat_id, position=idx + 1,
                        sender_id="u%d" % (idx % 3), sender_name="成员%d" % (idx % 3),
                        text="标记LINE_%02d：" % idx + ("长正文" * 160), at=now - (30 - idx) * 60,
                    )
                    for idx in range(30)
                ]
                h.app.store.add_messages(msgs, from_history=True)
                spilled_out = toolmod.call_tool(h.app, {
                    "name": h.app.cid + "_messages",
                    "args": {"chat": chat_id, "limit": 30},
                })["text"]
                self.assertIn("spill_id=", spilled_out)
                m_sid = re.search(r"spill_id=(msg-\d+-[0-9a-f]{16})", spilled_out)
                self.assertIsNotNone(m_sid, spilled_out)
                sid = m_sid.group(1)

                # Bound read succeeds for same account + same chat.
                page1 = toolmod.call_tool(h.app, {
                    "name": h.app.cid + "_messages",
                    "args": {"chat": chat_id, "spill_id": sid, "start_line": 2, "line_count": 5},
                })["text"]
                self.assertIn("L2:", page1)
                self.assertIn("标记LINE_00：", page1)
                self.assertIn("标记LINE_04：", page1)
                self.assertNotIn("标记LINE_05：", page1)
                self.assertIn("下一段：", page1)

                # Cross-chat access MUST be rejected!
                with self.assertRaises(RPCError) as e_chat:
                    toolmod.call_tool(h.app, {
                        "name": h.app.cid + "_messages",
                        "args": {"chat": other_chat, "spill_id": sid, "start_line": 1, "line_count": 5},
                    })
                self.assertEqual(e_chat.exception.code, "forbidden")

                # Path traversal spill_id MUST be rejected!
                with self.assertRaises(RPCError) as e_bad:
                    toolmod.call_tool(h.app, {
                        "name": h.app.cid + "_messages",
                        "args": {"chat": chat_id, "spill_id": "../etc/passwd", "start_line": 1},
                    })
                self.assertEqual(e_bad.exception.code, "invalid_params")

                # Cross-account access MUST be rejected!
                h.app.account = type(h.app.account)(id="other_acct_999", name="别人")
                h.app._owner = "other_acct_999"
                with self.assertRaises(RPCError):
                    toolmod.call_tool(h.app, {
                        "name": h.app.cid + "_messages",
                        "args": {"chat": chat_id, "spill_id": sid, "start_line": 1},
                    })

    def test_p2_01_wx_outline_lines_single_line_lf_alignment_and_shlex_quote(self):
        import shlex

        # Directory containing spaces & shell metacharacters.
        spaced_base = os.path.join(self.tmp, "dir with 'spaces' & $var")
        os.makedirs(spaced_base, exist_ok=True)

        # Build entries with embedded newlines, CR, Unicode U+2028/U+2029 in header, sender, topic, and text.
        lines = ["标题含换行"]
        entries = []
        cur = 2
        for i in range(60):
            # Include \u2028 and \r (NOT LF) inside a single physical LF line to verify LF-only counting!
            body = "第%d条\u2028同行内容\r仍在物理一行 %s" % (i, "内容" * 80)
            block = "[%d] %s" % (i + 1, body)
            span = block.count("\n") + 1
            self.assertEqual(span, 1)
            lines.append(block)
            entries.append({
                "start_line": cur,
                "end_line": cur + span - 1,
                "at": 1766541600.0 + i * 3600,
                "sender": "多行\n昵称\u2028超长" + ("名" * 50),
                "topic": "多行\n话题\r名称" + ("题" * 40),
                "text": "正文\n含换行\u2029" + body,
            })
            cur += span
        full = "\n".join(lines)
        expected_lf_lines = full.count("\n") + 1

        out = spill.spill_if_large(
            full,
            header="群名\n带换行\u2028和超长标题" + ("长" * 150),
            entries=entries,
            item_count=60,
            footer="更早\n的消息：before=1",
            spill_dir=spaced_base,
            account_id="acct_outline",
            chat_id="C_OUTLINE",
        )
        # 1. Total physical LF line count matches raw.count('\n') + 1 (not str.splitlines()).
        self.assertIn("共 %d 行" % expected_lf_lines, out)

        # 2. Extract file path and verify shlex.quote() was used in the sed hint.
        m_path = re.search(r"完整文件：(.+)", out)
        self.assertIsNotNone(m_path)
        fpath = m_path.group(1).strip()
        self.assertTrue(os.path.isfile(fpath))
        self.assertIn("sed -n '<起始行>,<结束行>p' " + shlex.quote(fpath), out)

        # 3. Every outline line is strictly single-line and total outline entries <= 40.
        out_lines = out.split("\n")
        outline_lines = [ln for ln in out_lines if ln.startswith("- L")]
        self.assertEqual(len(outline_lines), 40)
        self.assertTrue(outline_lines[0].startswith("- L2-"))
        self.assertIn("-L%d |" % expected_lf_lines, outline_lines[-1])
        # Header line itself must also stay strictly 1 physical line.
        self.assertIn("结果较长已落盘", out_lines[0])
        self.assertTrue(out_lines[1].startswith("完整文件："))


if __name__ == "__main__":
    unittest.main()
