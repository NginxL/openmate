"""The meetings connector end to end, with synthetic lark-cli answers."""

import datetime as dt
import json
import os
import subprocess
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

from test_agenda import INPLACE, NOW, TZ, Runner, items, section
from test_larkcli import RESOURCE_DENIAL, rejected
from test_today import make

from openmate_core.app import ConnectorApp
from openmate_core.backend import Chat, Message
from openmate_core.store import Store
from openmate_feishu import agenda, platform
from openmate_feishu.larkcli import LarkCLI
from openmate_feishu.meeting_text import parse_note, plain_text, transcript_turns
from openmate_feishu.meetings import ACTION, ACTIVE, DAY, TRANSCRIPT_LIMIT, TRUNCATED, Meetings

DOC_URL = "https://example.com/docx/doxexample1"
MINUTE_URL = "https://example.com/minutes/obcnexample1"
APP_LINK = "https://example.com/client/vctab/open?meetingId=example1"
CONTENT = """<title>智能纪要：周会</title>
<blockquote><p>会议主题：周会</p><p>参会人：<cite type="user" user-id="ou_example" user-name="张三"></cite>
<cite type="user" user-id="ou_other" user-name="李四"></cite></p></blockquote>
# 总结
一起讨论了接口。
<grid><column><p>安排如下：</p></column></grid>
- 下周评审

# 待办
- [ ] 整理接口清单（张三）
- [x] 联调 (李四)
- [ ] 发会议纪要
- [ ] 补示例（示例用户）
- [ ] 核对清单（ou_example）
<readonly-block type="isv"><p>跳过控件正文</p></readonly-block>
# 相关链接
- 妙记：[周会](https://example.com/minutes/obcnexample1)
- 参考：[接口](https://example.com/docx/doxexample3)
"""
VERBATIM = """# 文字记录：周会 2026年12月3日

> 会议主题：周会
> 会议时间：2026年12月3日（周三） 15:00 - 15:04 （GMT+08:00）
> 相关链接：[智能纪要：周会 2026年12月3日](https://example.com/docx/doxexample1)

张三 00:00:40{trailing}
开始评审。
请看清单：
> 示例用户 00:00:50
下一行继续。

李四 00:01:21
我整理材料。
""".format(trailing="  ")


class MeetingTextTest(unittest.TestCase):
    def test_verbatim_document_ignores_preamble_and_quoted_speakers(self):
        self.assertEqual(list(transcript_turns(plain_text(VERBATIM))), [
            ("张三", 40, "开始评审。\n请看清单：\n> 示例用户 00:00:50\n下一行继续。"),
            ("李四", 81, "我整理材料。")])

    def test_unrecognized_top_level_heading_ends_note_section(self):
        note = parse_note("""# 总结
确认评审时间。
## 时间
周一下午。
# 智能章节
章节内容。
# 待办
- [ ] 整理清单（张三）
# 补充信息
- [ ] 示例信息
# 相关链接
- [纪要](https://example.com/docx/doxexample1)
# 附录
- [参考](https://example.com/docx/doxexample2)
""")
        self.assertEqual(note["summary"], "确认评审时间。\n## 时间\n周一下午。")
        self.assertEqual(note["todos"], [{"text": "整理清单", "owner": "张三", "done": False}])
        self.assertEqual(note["links"], [DOC_URL])


class CLI:
    def __init__(self):
        self.calls = []
        self.owner = "ou_example"
        self.found = ["example1"]
        self.next_page = None
        self.details = {}
        self.errors = {}
        self.replies = {}
        self.minute_entry = {}
        self.transcript_file = ""
        self.meta_title = "智能纪要：周会"

    def __call__(self, args, **kwargs):
        assert args[:3] == ["/bin/sh", "--profile", "example"]
        args = args[3:]
        cmd = " ".join(args[:3] if args[:2] in (["drive", "metas"], ["minutes", "minutes"]) else args[:2])
        self.calls.append((cmd, args, kwargs))
        assert all("apply-permission" not in arg for arg in args)
        if cmd != "auth status":
            assert args[args.index("--as") + 1] == "user" and args[-2:] == ["--format", "json"]
        if cmd in self.replies:
            return self.replies[cmd]
        if cmd in self.errors:
            error = self.errors[cmd]
            if isinstance(error, BaseException):
                raise error
            return subprocess.CompletedProcess(args, 1, "", "读取中…\n" + json.dumps(
                {"ok": False, "error": error}, indent=2) + "\n读取结束")
        if cmd == "auth status":
            user = {"available": bool(self.owner), "openId": self.owner, "userName": "张三"}
            return subprocess.CompletedProcess(args, 0, json.dumps({"identities": {"user": user}}), "")

        def option(key):
            return args[args.index(key) + 1]

        if cmd == "vc +search":
            assert option("--participant-ids") == self.owner
            more = bool(self.next_page and "--page-token" not in args)
            found = self.found if "--page-token" not in args else self.next_page
            data = {"items": [dict(id=mid, display_info="周会\n录制：周会", meta_data={"app_link": APP_LINK})
                              for mid in found], "has_more": more, "page_token": "cursor-example" if more else ""}
        elif cmd == "vc +detail":
            ids = option("--meeting-ids").split(",")
            assert len(ids) <= 5
            data = {"meetings": [dict(meeting_id=mid, **self.details[mid]) for mid in ids if mid in self.details]}
        elif cmd == "note +detail":
            token = option("--note-id")
            data = {"note": dict(note_id=token, note_doc_token="doxexample1", verbatim_doc_token="doxexample2")}
        elif cmd == "docs +fetch":
            raw = CONTENT if option("--doc") == "doxexample1" else VERBATIM
            data = {"document": {"content": raw, "revision_id": 12}}
        elif cmd == "minutes +detail":
            token = option("--minute-tokens")
            entry = dict(minute_token=token, **self.minute_entry)
            if "--transcript" in args and self.transcript_file:
                root = Path(option("--output-dir"))
                path = root / "artifact-example" / "transcript.txt"
                path.parent.mkdir()
                path.write_text(self.transcript_file)
                entry = dict(minute_token=token, artifacts={"transcript_file": str(path)})
            data = {"minutes": [entry]}
        elif cmd == "minutes minutes get":
            data = {"minute": dict(title="周会", url=MINUTE_URL)}
        elif cmd == "drive metas batch_query":
            docs = json.loads(option("--data"))["request_docs"]
            data = {"metas": [dict(doc_token=d["doc_token"], title=self.meta_title, url=DOC_URL) for d in docs]}
        else:
            raise AssertionError(cmd)
        return subprocess.CompletedProcess(args, 0, json.dumps({"ok": True, "data": data}), "")

    def commands(self):
        return [c for c, _, _ in self.calls]


class MeetingsTest(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.tmp = tmp.name
        self.app = ConnectorApp(platform(), env={})
        self.app.config = {"lark_cli": "/bin/sh", "lark_cli_profile": "example"}
        self.app.data_dir = self.tmp
        self.app.tz = TZ
        self.app.store = Store(os.path.join(self.tmp, "openmate.db"))
        self.addCleanup(lambda: self.app.store.close())
        self.app.initialized = True
        self.app.ready.set()
        self.scopes = []
        self.app.mark_changed = lambda *scopes: self.scopes.extend(scopes)
        self.cli = CLI()
        self.now = NOW
        self.service = self.create_service()
        self.cli.details["example1"] = self.detail(note=True, minute=True)

    def create_service(self):
        cli = LarkCLI(self.app.config, run=self.cli, store=self.app.store)
        self.app.meetings = Meetings(self.app, cli=cli, clock=lambda: self.now)
        return self.app.meetings

    def detail(self, note=False, minute=False, end=None):
        stop = dt.datetime.fromtimestamp(self.now - 1800 if end is None else end, TZ)
        start = stop - dt.timedelta(minutes=40)
        return dict(topic="周会", start_time=start.strftime("%Y-%m-%d %H:%M"), end_time=stop.strftime("%Y-%m-%d %H:%M"),
                    note_id="note_example" if note else "", minute_token="obcnexample1" if minute else "")

    def row(self, mid="example1"):
        return self.service.db.get(self.cli.owner, mid)

    def archive(self, cursor="", limit=100):
        return self.app.handle("connector.archive.changes", {"cursor": cursor, "limit": limit})

    def test_sync_note_and_idle_search(self):
        self.service.sync()
        self.assertEqual(self.cli.commands(), ["auth status", "vc +search", "vc +detail", "note +detail", "docs +fetch",
                                              "minutes minutes get", "drive metas batch_query"])
        search = self.cli.calls[1][1]
        self.assertEqual(search[search.index("--start") + 1], "2026-10-17")
        self.assertEqual(self.app.store.meta_get("lark_cli_open_id"), "ou_example")
        self.assertEqual(self.service.cli.user_open_id(), "ou_example")
        meeting = self.row()
        self.assertEqual(meeting["state"], "ready")
        self.assertEqual(meeting["summary"], "一起讨论了接口。\n\n安排如下：\n\n- 下周评审")
        self.assertEqual(meeting["todos"][:3], [
            {"text": "整理接口清单", "owner": "张三", "done": False}, {"text": "联调", "owner": "李四", "done": True},
            {"text": "发会议纪要", "owner": "", "done": False}])
        self.assertEqual(meeting["people"], [{"name": "张三", "open_id": "ou_example"}, {"name": "李四", "open_id": "ou_other"}])
        self.assertEqual(meeting["links"][0], MINUTE_URL)
        self.assertEqual((meeting["note_url"], meeting["minute_url"]), (DOC_URL, MINUTE_URL))
        self.assertIsNone(meeting["transcript"])
        self.assertIn("chats", self.scopes)
        self.assertIn("items", self.scopes)
        self.cli.calls.clear()
        self.now += ACTIVE
        self.service.sync()
        self.assertEqual(self.cli.commands(), ["vc +search"])
        search = self.cli.calls[0][1]
        self.assertEqual(search[search.index("--start") + 1], "2026-11-02")

    def test_search_pagination_detail_batching_and_single_metadata_lookup(self):
        self.cli.found = ["example%d" % i for i in range(1, 6)]
        self.cli.next_page = ["example6"]
        self.cli.details.update({mid: self.detail(note=True) for mid in self.cli.found + self.cli.next_page})
        self.service.sync()
        self.assertEqual(self.cli.commands().count("vc +search"), 2)
        self.assertEqual(self.cli.commands().count("vc +detail"), 2)
        self.assertEqual(self.cli.commands().count("drive metas batch_query"), 1)
        self.assertEqual(self.row("example6")["state"], "ready")

    def test_background_starts_now_and_changes_interval_when_viewed(self):
        start = self.now
        rounds, probes = [], []

        class Stop:
            def is_set(stop):
                return self.now >= start + 3000

            def wait(stop, seconds):
                self.now += seconds
                if self.now == start + 1800:
                    self.service.look()

        with patch.object(self.app, "closing", Stop()), patch.object(
            self.service, "sync", side_effect=lambda: rounds.append(self.now - start)
        ), patch.object(self.service, "check_identity", side_effect=lambda: probes.append(self.now - start)):
            self.service._loop()
        self.assertEqual(rounds, [0, 1800, 2400])
        self.assertEqual(probes, [900, 2700])

    def test_pending_backoff_then_none_and_ongoing_skip(self):
        self.cli.found += ["example2"]
        self.cli.details = {"example1": self.detail(), "example2": self.detail(note=True, end=self.now + DAY * 2)}
        self.service.sync()
        self.assertNotIn("note +detail", self.cli.commands())
        self.assertEqual(self.row()["state"], "pending")
        self.assertEqual(self.row()["next_try"], self.now + 600)
        self.assertEqual(len(self.service.db.recent(self.cli.owner, self.now - DAY, self.now, 20)), 1)
        self.now += 600
        self.service.sync()
        self.assertEqual(self.row()["next_try"], self.now + 1200)
        self.now += DAY
        self.service.sync()
        self.assertEqual(self.row()["state"], "none")

    def test_denied_minutes_never_requests_permission(self):
        self.cli.details["example1"] = self.detail(minute=True)
        self.cli.minute_entry = {"error": "No read permission for minute obcnexample1. Ask the user before running +apply-permission."}
        self.service.sync()
        self.assertEqual(self.row()["state"], "denied")
        self.assertFalse(self.archive()["batches"])
        self.assertEqual(self.cli.commands()[-1], "minutes +detail")
        entries = self.app.handle("connector.items.list", {})["items"]
        self.assertEqual(entries[0]["id"], "obcnexample1")
        self.assertNotIn("where", entries[0])

    def test_all_failed_minutes_batch_is_denied_without_retry(self):
        self.cli.details["example1"] = self.detail(minute=True)
        self.cli.replies["minutes +detail"] = rejected({
            "data": {"minutes": [{"minute_token": "obcnexample1", "title": "", "note_id": "",
                                  "error": "No read permission for minute obcnexample1. Ask the user before running: "
                                           "minutes +apply-permission --minute-token obcnexample1 --perm view"}]},
            "meta": {"count": 1},
        })
        self.service.sync()
        meeting = self.row()
        self.assertEqual((meeting["state"], meeting["tries"], meeting["next_try"]), ("denied", 0, 0))
        self.assertEqual(self.cli.commands()[-1], "minutes +detail")

    def test_minutes_metadata_acl_does_not_stop_note_sync(self):
        self.cli.found += ["example2"]
        self.cli.details["example2"] = self.detail(note=True)
        self.cli.replies["minutes minutes get"] = rejected({"error": RESOURCE_DENIAL})
        self.service.sync()
        self.assertEqual((self.row()["state"], self.row()["minute_url"]), ("ready", ""))
        self.assertEqual(self.row("example2")["state"], "ready")
        self.assertNotIn("auth login", str(self.service.section(8)))

    def test_vc_detail_classifies_each_failed_item_and_preserves_successes(self):
        self.cli.found += ["example2", "example3"]
        self.cli.replies["vc +detail"] = rejected({
            "data": {"meetings": [
                {"meeting_id": "example1", "error": RESOURCE_DENIAL},
                {"meeting_id": "example2", "error": "upstream request timed out"},
                {"meeting_id": "example3", **self.detail(note=True)},
            ]},
            "meta": {"count": 3},
        })
        self.service.sync()
        records = self.app.store._all("SELECT meeting_id, state, tries FROM meetings ORDER BY meeting_id")
        self.assertEqual([tuple(row) for row in records], [
            ("example1", "denied", 0), ("example2", "pending", 1), ("example3", "ready", 0)])

    def test_auth_from_stderr_stops_round_and_renders_hint(self):
        self.cli.found += ["example2"]
        self.cli.details["example2"] = self.detail(note=True)
        self.cli.errors["note +detail"] = {"type": "authorization", "subtype": "missing_scope",
                                          "missing_scopes": ["docx:document:readonly"]}
        self.service.sync()
        self.assertEqual(self.cli.commands().count("note +detail"), 1)
        self.assertNotIn("docs +fetch", self.cli.commands())
        notice = self.service.section(8, today=True)["items"][0]
        self.assertIn("lark-cli --profile example auth login --scope docx:document:readonly", notice["detail"])
        self.assertEqual(self.service.db.due(self.cli.owner, self.now)[0]["tries"], 0)
        del self.cli.errors["note +detail"]
        self.service.sync()
        self.assertEqual(self.row()["state"], "ready")

    def test_a_pause_is_logged_once_per_reason_and_auth_too(self):
        self.cli.owner = ""
        with self.assertLogs("openmate.meetings", "INFO") as logs:
            for _ in range(4):
                self.service.sync()
                self.now += ACTIVE
            self.cli.owner = "ou_example"
            self.cli.errors["vc +search"] = {"type": "api_error", "message": "request timed out"}
            for _ in range(3):
                self.service.sync()
                self.now += ACTIVE * 2
                self.service.check_identity()  # the sign-in is fine meanwhile: the timeout is not logged again
            del self.cli.errors["vc +search"]
            self.service.sync()
            self.cli.owner = ""
            self.now += ACTIVE * 2  # the identity is checked again a quarter of an hour on
            self.service.check_identity()
        self.assertEqual([line.rpartition(":")[2] for line in logs.output], [
            "meeting synchronization paused (auth)", "meeting synchronization paused (timeout)",
            "meeting synchronization paused (auth)"])

    def test_a_round_waits_for_the_quiet_after_a_wake_and_goes_as_soon_as_it_is_over(self):
        from openmate_feishu import larkcli

        start, mono, rounds = self.now, [5000.0], []
        wake = larkcli.Wake(wall=lambda: self.now, mono=lambda: mono[0])

        class Stop:
            def is_set(stop):
                return self.now >= start + 7200 + 300

            def wait(stop, seconds):
                self.now += seconds
                mono[0] += seconds
                if self.now - start == 60:  # the lid closed a minute in, for two hours
                    self.now += 7200

        with patch.object(larkcli, "_WAKE", wake), patch.object(self.app, "closing", Stop()), \
                patch.object(self.service, "sync", side_effect=lambda: rounds.append(self.now - start)), \
                patch.object(self.service, "check_identity"):
            self.service._loop()
        woke = 60 + 7200
        after = [r for r in rounds if r >= woke]
        self.assertEqual(rounds[0], 0)
        self.assertTrue(after, rounds)
        self.assertGreaterEqual(after[0] - woke, larkcli.WAKE_QUIET)
        self.assertLessEqual(after[0] - woke, larkcli.WAKE_QUIET + 15)

    def test_failed_reads_stop_after_six_attempts(self):
        self.cli.errors["vc +detail"] = subprocess.TimeoutExpired("lark-cli", 25)
        for tries in range(1, 7):
            self.service.sync()
            meeting = self.service.db.due(self.cli.owner, self.now + DAY) if tries < 6 else []
            self.assertEqual(len(meeting), int(tries < 6))
            self.now += ACTIVE * 2 ** (tries - 1)
        self.assertIsNone(self.row())
        # A failed detail has no end time until one successful detail call; it is deliberately hidden from pages.
        record = self.app.store._one("SELECT state, tries FROM meetings WHERE meeting_id='example1'")
        self.assertEqual(tuple(record), ("failed", 6))

    def test_owner_switch_filters_cached_rows_and_does_not_export(self):
        self.service.sync()
        self.assertTrue(self.service.section(6)["items"])
        self.cli.owner = "ou_replacement"
        self.cli.found = []
        self.now += 1800
        self.service.check_identity()
        self.assertIsNone(self.service.section(6))
        self.assertFalse(self.archive("0")["batches"])
        self.service.sync()
        self.assertEqual(self.app.store.meta_get("lark_cli_open_id"), "ou_replacement")
        self.assertEqual(json.loads(self.service.tool({}))["meetings"], [])
        self.assertNotIn("周会", str(self.service.section(6)))
        self.assertFalse(self.archive("0")["batches"])
        self.assertEqual(self.app.handle("connector.items.list", {}), {"items": []})
        self.assertNotIn("open_url", self.service.open(ACTION + "example1"))

    def test_legacy_and_incremental_archive_with_limits(self):
        self.service.sync()
        self.app.store.upsert_chat(Chat("chat_example", "group", "示例群聊"), now=self.now)
        self.app.store.add_messages([Message(id="message_example", chat_id="chat_example", text="示例消息",
                                             at=self.now, position=1)], from_history=False)
        chat = self.archive("0", limit=1)
        self.assertEqual(chat["batches"][0]["chat"]["id"], "chat_example")
        self.assertTrue(chat["more"])
        first = self.archive(chat["next"], limit=1)
        self.assertEqual(first["next"], "v1:1:mail=0:meetings=1:reactions=0")
        batch = first["batches"][0]
        self.assertEqual(batch["chat"], {"id": "meeting-example1", "name": "周会", "kind": "meeting",
                                         "updated_at": "2026-11-16T01:30:00Z"})
        lines = batch["messages"]
        self.assertEqual([x["id"] for x in lines], ["meeting-example1-" + part for part in ("head", "summary", "todos")])
        self.assertEqual([x["position"] for x in lines], ["1", "2", "3"])
        self.assertTrue(all(x["type"] == "TEXT" and x["at"] == batch["chat"]["updated_at"] for x in lines))
        self.assertIn("张三、李四", lines[0]["text"])
        self.assertEqual(lines[1]["sender_name"], "智能纪要")
        self.assertIn("[x] 联调（李四）", lines[2]["text"])
        self.assertEqual(self.archive(first["next"]), {"batches": [], "next": first["next"], "more": False})
        self.assertEqual(self.archive("1")["batches"], [batch])

    def test_archive_cap_and_disabled_cursor_skips_delivered_window(self):
        self.cli.found = ["example%d" % i for i in range(1, 23)]
        self.cli.details = {mid: self.detail(note=True) for mid in self.cli.found}
        self.service.sync()
        first = self.archive("0")
        self.assertEqual(len(first["batches"]), 20)
        self.assertTrue(first["more"])
        self.app.config["meetings_kb"] = False
        skipped = self.archive(first["next"])
        self.assertEqual(skipped, {"batches": [], "next": "v1:0:mail=0:meetings=22:reactions=0", "more": False})
        self.assertEqual(self.app.handle("connector.items.list", {}), {"items": []})
        self.app.config["meetings_kb"] = True
        self.assertFalse(self.archive(skipped["next"])["batches"])
        entries = self.service.items({})["items"]
        self.assertEqual(sum("where" in entry for entry in entries), 20)

    def test_items_list_and_title_resolution_cache(self):
        self.cli.found += ["example2"]
        self.cli.details["example2"] = self.detail(note=True)
        self.service.sync()
        self.archive("0", limit=1)
        result = self.app.handle("connector.items.list", {})["items"]
        by_id = {item["id"]: item for item in result}
        self.assertEqual(by_id["obcnexample1"], dict(kind="meetings", id="obcnexample1", title="周会", url=DOC_URL,
                                                    at="2026-11-16T00:50:00Z", where="matefeishu-meeting-example1"))
        self.assertNotIn("vc-example2", by_id)
        count = len(self.cli.calls)
        self.assertEqual(self.service.doc_title({"url": MINUTE_URL}), {"title": "周会"})
        self.assertEqual(self.service.doc_title({"url": DOC_URL}), {"title": self.cli.meta_title})
        self.assertEqual(len(self.cli.calls), count)
        wiki = "https://example.com/wiki/wikiexample1"
        self.assertEqual(self.service.doc_title({"url": wiki}), {"title": self.cli.meta_title})
        self.assertLessEqual(self.cli.calls[-1][2]["timeout"], 8)
        self.cli.errors["drive metas batch_query"] = subprocess.TimeoutExpired("lark-cli", 8)
        self.assertEqual(self.service.doc_title({"url": wiki + "?x=1"}), {"title": self.cli.meta_title})
        self.assertEqual(self.service.doc_title({"url": "https://example.com/wiki/wikiexample2"}), {"title": ""})
        self.now += 7 * DAY
        self.assertEqual(self.service.doc_title({"url": wiki}), {"title": ""})

    def test_ready_items_appear_with_where_only_after_archive_offers_them(self):
        self.service.sync()
        self.assertEqual(self.row()["state"], "ready")
        self.assertEqual(self.service.items({}), {"items": []})
        self.scopes.clear()
        batch, cursor, _ = self.service.archive(0, 20)
        self.assertEqual(len(batch), 1)
        self.assertEqual(self.service.items({})["items"][0]["where"], "matefeishu-meeting-example1")
        self.assertEqual(self.scopes, ["items"])
        self.assertEqual(self.service.archive(cursor, 20)[0], [])
        self.assertEqual(self.scopes, ["items"])

    def test_unchanged_pending_retry_does_not_invalidate_pages(self):
        self.cli.details["example1"] = self.detail()
        self.service.sync()
        self.assertEqual(self.row()["state"], "pending")
        with patch.object(self.service, "on_change") as redraw:
            self.now = self.row()["next_try"]
            self.service.sync()
            self.assertGreater(self.row()["next_try"], self.now)
            redraw.assert_not_called()
            self.now = self.row()["next_try"]
            self.cli.details["example1"]["note_id"] = "note_example"
            self.service.sync()
            self.assertEqual(self.row()["state"], "ready")
            redraw.assert_called_once()

    def test_transcript_later_appends_unique_messages_after_restart(self):
        self.service.sync()
        first = self.archive("0")["next"]
        self.service = self.create_service()
        self.app.config["meeting_transcript"] = True
        self.service.sync()
        result = self.archive(first)
        lines = result["batches"][0]["messages"]
        self.assertEqual([m["id"] for m in lines], ["meeting-example1-t0", "meeting-example1-t1"])
        self.assertEqual([m["sender_name"] for m in lines], ["张三", "李四"])
        self.assertEqual(lines[0]["at"], "2026-11-16T00:50:40Z")
        self.assertEqual(lines[1]["at"], "2026-11-16T00:51:21Z")
        self.assertFalse(self.archive(result["next"])["batches"])

    def test_minutes_artifacts_and_file_transcript_size_and_cleanup(self):
        self.cli.details["example1"] = self.detail(minute=True)
        self.cli.minute_entry = {"artifacts": {"summary": "接口待评审", "todos": [{"content": "整理材料", "is_done": False}],
                                               "chapters": [{"title": "背景", "summary_content": "评审安排"}]}}
        self.cli.transcript_file = "张三：开始\n" + "例" * TRANSCRIPT_LIMIT
        self.app.config["meeting_transcript"] = True
        self.service.sync()
        meeting = self.row()
        self.assertTrue(meeting["transcript"].endswith(TRUNCATED))
        self.assertLessEqual(len(meeting["transcript"].encode("utf-8")), TRANSCRIPT_LIMIT)
        self.assertEqual(meeting["todos"], [{"text": "整理材料", "owner": "", "done": False}])
        self.assertFalse(list(Path(self.tmp).glob("meeting-*")))
        lines = self.archive("0")["batches"][0]["messages"]
        self.assertEqual(lines[1]["sender_name"], "妙记")
        self.assertIn("背景 · 评审安排", lines[3]["text"])
        self.assertEqual(lines[4]["sender_name"], "张三")

    def test_today_and_calendar_are_local_and_open_links(self):
        page, card, _ = make(self)
        page.meetings = self.service
        app = self.app
        sample = agenda.Agenda(app, clock=lambda: self.now, cli=LarkCLI(app.config, run=Runner()), spawn=INPLACE)
        calendar = agenda.CalendarPage(app, sample, meetings=self.service)
        params = {"ui_version": 6}
        self.assertNotIn("最近的会议", str(calendar.render(params)))
        self.assertNotIn("会上分给我的", str(page.render(params)))
        self.service.sync()
        self.archive("0")
        self.app.store.meta_set("account_name", "示例用户")
        before = len(self.cli.calls)
        calendar_view = calendar.render(params)
        items(calendar_view)
        recent = section(calendar_view, "最近的会议")
        self.assertEqual(recent[0]["badge"]["text"], "已入库")
        self.assertEqual(recent[0]["action"], {"id": ACTION + "example1"})
        today_view = page.render(params)
        today_rows = section(today_view, "会议")
        self.assertEqual([r.get("title") or r.get("text") for r in today_rows],
                         ["周会", "会上分给我的", "整理接口清单", "补示例", "核对清单"])
        self.assertNotIn("会上分给我的", str(card.render(params)))
        for view in (page, calendar):
            self.assertEqual(view.action({"action": recent[0]["action"]}), {"open_url": DOC_URL})
        self.app.config["meetings"] = False
        self.service.sync()
        self.assertNotIn("最近的会议", str(calendar.render(params)))
        self.assertNotIn("会上分给我的", str(page.render(params)))
        self.assertEqual(len(self.cli.calls), before)

    def test_meeting_block_reads_one_indexed_query(self):
        self.service.sync()
        db = self.app.store._reader
        queries = []
        db.set_trace_callback(queries.append)
        try:
            self.service.section(8, today=True)
        finally:
            db.set_trace_callback(None)
        self.assertEqual(len(queries), 1)
        plan = " ".join(r[3] for r in db.execute("EXPLAIN QUERY PLAN " + queries[0]))
        self.assertIn("meetings_end", plan)

    def test_tool_list_filter_detail_and_disabled(self):
        self.service.sync()
        before = len(self.cli.calls)

        def call(**args):
            return self.app.handle("connector.tools.call", {"name": "matefeishu_meetings", "args": args})["text"]

        self.assertEqual(json.loads(call(days=5, query="周会"))["meetings"][0]["url"], DOC_URL)
        self.assertEqual(json.loads(call(query="示例评审"))["meetings"], [])
        self.assertIn("接口", json.loads(call(meeting_id="example1"))["summary"])
        self.app.config["meetings"] = False
        self.assertIn("没开", call())
        self.assertEqual(len(self.cli.calls), before)
