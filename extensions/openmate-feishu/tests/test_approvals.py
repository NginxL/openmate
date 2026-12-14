"""Local-only coverage for the two pending-work sources on Today."""

import datetime as dt
import json
import subprocess
import threading
import unittest
from unittest.mock import patch

from test_agenda import NOW, TZ, items, section
from test_today import make

from openmate_feishu.approvals import Approvals
from openmate_feishu import larkcli
from openmate_feishu.larkcli import LarkCLI
from openmate_feishu.sync_worker import ACTIVE, IDLE


def response(args, data, *, wrapped=True):
    return subprocess.CompletedProcess(args, 0, json.dumps({"ok": True, "data": data} if wrapped else data), "")


def failed(args, data):
    return subprocess.CompletedProcess(args, 1, "", json.dumps({"ok": False, **data}))


class ApprovalsTest(unittest.TestCase):
    def setUp(self):
        self.now = NOW
        self.page, _, _ = make(self, clock=lambda: self.now)
        self.app = self.page.app
        self.addCleanup(self.app.store.close)
        self.app.closing = threading.Event()
        self.commands = []
        self.error = None
        self.owner = "ou_example"
        self.approvals = [dict(task_id=str(i), title="示例审批 %d" % i, initiator_name="发起人甲",
                               definition_name="示例流程", support_api_operate=False,
                               link="https://approval.example.org/item/%d" % i) for i in range(1, 8)]
        self.tasks = [
            self.task("无期限"), self.task("下周", 4), self.task("今天", 0), self.task("逾期", -2),
            self.task("只关注", role="follower"), self.task("别人的", owner="ou_other"),
            dict(self.task("已完成", -3), completed=True),
        ]
        self.worker = self.create_worker()

    def create_worker(self):
        self.page.approvals = Approvals(self.app, LarkCLI(self.app.config, run=self.run_cli, store=self.app.store),
                                        clock=lambda: self.now)
        return self.page.approvals

    def task(self, name, days=None, role="assignee", owner="ou_example"):
        result = dict(guid=name, summary=name, members=[dict(id=owner, role=role, type="user")],
                      url="https://tasks.example.org/todo", created_at="2026-11-10T10:00:00+08:00", completed=False)
        if days is not None:
            result["due_at"] = dt.datetime.fromtimestamp(NOW + 86400 * days + 3600, TZ).isoformat()
        return result

    def run_cli(self, args, **_):
        command = args[3:]
        self.commands.append(command)
        if command == ["auth", "status"]:
            return response(args, {"identities": {"user": {"available": True, "openId": self.owner}}}, wrapped=False)
        if command[:3] == ["approval", "tasks", "query"]:
            if self.error is not None:
                return failed(args, self.error)
            self.assertEqual(command, ["approval", "tasks", "query", "--as", "user", "--topic", "1", "--page-size",
                                       "100", "--format", "json"])
            return response(args, dict(count=len(self.approvals), tasks=self.approvals))
        if command[:2] == ["task", "+get-my-tasks"]:
            self.assertEqual(command, ["task", "+get-my-tasks", "--as", "user", "--complete=false",
                                       "--page-all", "--format", "json"])
            return response(args, dict(items=self.tasks, has_more=False))
        self.fail("unexpected CLI command")

    def test_readonly_snapshot_sorts_tasks(self):
        self.worker.sync()
        self.assertEqual(len(self.commands), 3)
        self.now += 7200
        self.approvals.reverse()
        self.worker.sync()
        reloaded = self.create_worker()
        view = reloaded.section(reloaded.view(), 8, dt.datetime.fromtimestamp(self.now, TZ))
        top = [r for r in view["items"] if r.get("title", "").startswith("示例审批")]
        self.assertEqual(len(top), 5)
        self.assertNotIn("value", top[0])
        self.assertEqual(top[0]["subtitle"], "发起人甲 · 示例流程")
        self.assertIn("还有 2 条", str(view))
        task_rows = [r for r in view["items"] if r.get("title") in ("逾期", "今天", "下周", "无期限")]
        self.assertEqual([r["title"] for r in task_rows], ["逾期", "今天", "下周", "无期限"])
        self.assertEqual(task_rows[0]["badge"], {"text": "逾期 2 天", "tone": "danger"})
        self.assertEqual(task_rows[1]["badge"], {"text": "今天到期", "tone": "caution"})
        self.assertEqual(task_rows[2]["value"], "2026-11-20")
        self.assertEqual(self.page.action({"action": top[0]["action"]}), {"open_url": self.approvals[-1]["link"]})
        self.assertEqual(reloaded.counts(reloaded.view()), (7, 4))

    def test_preexisting_approvals_have_no_age_and_sort_before_new_items(self):
        older, recent, latest = self.approvals[:3]
        self.approvals = [dict(older, task_id="9")]
        self.worker.sync()
        self.now += 3600
        self.approvals.append(dict(recent, task_id="2"))
        self.worker.sync()
        self.now += 7200
        self.approvals.append(dict(latest, task_id="1"))
        self.worker.sync()
        reloaded = self.create_worker()
        view = reloaded.section(reloaded.view(), 8, dt.datetime.fromtimestamp(self.now, TZ))
        rows = [r for r in view["items"] if r.get("title", "").startswith("示例审批")]
        self.assertEqual([(r["title"], r.get("value")) for r in rows],
                         [(older["title"], None), (recent["title"], "2 小时前"), (latest["title"], "0 小时前")])

    def test_seen_is_pruned_only_after_a_successful_approval_read(self):
        older, recent = self.approvals[:2]
        self.approvals = [older]
        self.worker.sync()
        self.now += 3600
        self.approvals.append(recent)
        self.worker.sync()
        key = "approvals:" + self.owner
        kept = json.loads(self.app.store.meta_get(key))["seen"]
        self.assertEqual(kept[recent["task_id"]], self.now)
        self.approvals = []
        self.error = {"error": "request timed out"}
        self.now += 3600
        self.worker.sync()
        self.assertEqual(json.loads(self.app.store.meta_get(key))["seen"], kept)
        self.error = None
        self.worker.sync()
        self.assertEqual(json.loads(self.app.store.meta_get(key))["seen"], {})
        self.approvals = [recent]
        self.now += 3600
        self.worker.sync()
        self.assertEqual(json.loads(self.app.store.meta_get(key))["seen"], {recent["task_id"]: self.now})

    def test_today_cached_status_counts_disabled_empty_and_auth(self):
        params = {"ui_version": 8}
        old = self.page.render(params)
        self.assertNotIn("审批和任务", str(old))
        self.worker.sync()
        before = len(self.commands)
        view = self.page.render(params)
        items(view)
        self.assertTrue(section(view, "审批和任务"))
        self.assertIn("审批 7 · 任务 4", str(view))
        status = lambda v: next(t for i in items(v) for t in i.get("tiles", []) if t["key"] == "b:needs")["value"]
        self.assertEqual(status(view), status(old))
        self.assertEqual(len(self.commands), before)
        self.error = {"error": {"type": "authorization", "subtype": "missing_scope"}}
        self.worker.sync()
        self.assertIn("授权", str(section(self.page.render(params), "审批和任务")))
        self.assertEqual(self.worker.counts(self.worker.view()), (0, 4))
        self.app.config["approvals"] = False
        self.assertNotIn("审批和任务", str(self.page.render(params)))
        self.assertNotIn("任务 4", str(self.page.render(params)))
        self.app.config["approvals"] = True
        self.error, self.approvals, self.tasks = None, [], []
        self.worker.sync()
        self.assertIn("没有等你审批的单子和任务", str(section(self.page.render(params), "审批和任务")))

    def test_cadence_with_recent_page_visits(self):
        offsets = []
        start = self.now

        class Stop:
            def is_set(stop):
                return self.now >= start + 2 * IDLE + 3 * ACTIVE

            def wait(stop, seconds):
                self.now += seconds
                if self.now == start + IDLE:
                    self.worker.look()

        self.worker._identity_at = start
        with patch.object(self.app, "closing", Stop()), patch.object(
            self.worker, "sync", side_effect=lambda: offsets.append(self.now - start)
        ), patch.object(self.worker, "refresh_owner", side_effect=lambda: setattr(self.worker, "_identity_at", self.now)):
            self.worker._loop()
        self.assertEqual(offsets, [0, 900, 1200, 1500, 2400])

    def clocked_loop(self, until, on_wait=None, sync=None):
        """Run the worker's loop on the test's clock (the wake's clocks too): each wait moves them all on. on_wait(now)
        may put the computer to sleep (the wall clock alone jumps). The rounds' times, from the loop's start."""
        start = self.now
        mono = [5000.0]
        wake = larkcli.Wake(wall=lambda: self.now, mono=lambda: mono[0])
        rounds = []

        class Stop:
            def is_set(stop):
                return self.now >= start + until

            def wait(stop, seconds):
                self.now += seconds
                mono[0] += seconds
                if on_wait is not None:
                    on_wait(self.now - start)

        def asleep(seconds):
            self.now += seconds

        def round_():
            rounds.append(self.now - start)
            if sync is not None:
                sync(rounds, asleep)

        self.worker._identity_at = start
        with patch.object(larkcli, "_WAKE", wake), patch.object(self.app, "closing", Stop()), \
                patch.object(self.worker, "sync", side_effect=round_), \
                patch.object(self.worker, "refresh_owner", side_effect=lambda: setattr(self.worker, "_identity_at", self.now)):
            self.worker._loop()
        return rounds

    def test_a_round_waits_for_the_quiet_after_a_wake_and_goes_as_soon_as_it_is_over(self):
        def lid(at):
            if at == 60:  # the lid closed a minute in, for two hours: the loop's next look notices it
                self.now += 7200

        rounds = self.clocked_loop(7200 + 300, on_wait=lid)
        woke = 60 + 7200
        after = [r for r in rounds if r >= woke]
        self.assertEqual(rounds[0], 0)
        self.assertTrue(after, rounds)
        self.assertGreaterEqual(after[0] - woke, larkcli.WAKE_QUIET, "no round within the quiet")
        self.assertLessEqual(after[0] - woke, larkcli.WAKE_QUIET + 15, "the round as soon as the quiet is over")

    def test_a_round_the_quiet_cut_short_goes_again_once_it_is_over(self):
        def sync(rounds, asleep):
            if len(rounds) == 1:
                asleep(120)  # two minutes asleep during the first round: its lark-cli calls met the quiet
                larkcli.look_awake()

        rounds = self.clocked_loop(1200, sync=sync)
        self.assertGreaterEqual(len(rounds), 2, rounds)
        self.assertLessEqual(rounds[1], 120 + larkcli.WAKE_QUIET + 15, "again after the quiet, not an interval later")

    def test_account_switch_cannot_render_the_old_snapshot(self):
        self.worker.sync()
        self.app.store.meta_set("lark_cli_open_id", "ou_other")
        self.assertEqual(self.worker.view(), ({}, {}))
        self.owner = "ou_other"
        self.tasks, self.approvals = [], []
        self.worker.sync()
        self.assertEqual(self.worker.counts(self.worker.view()), (0, 0))

    def test_a_pause_is_logged_once_per_reason(self):
        self.error = {"error": {"type": "authorization", "subtype": "missing_scope",
                                "missing_scopes": ["approval:task:read"]}}
        with self.assertLogs("openmate.feishu.sync", "INFO") as logs:
            for _ in range(5):
                self.worker.sync()
                self.worker._background(self.worker.refresh_owner, probe=True)  # the sign-in is fine meanwhile
            self.error = {"error": {"type": "api_error", "message": "request timed out"}}
            self.worker.sync()
            self.worker.sync()
            self.error = None
            self.worker.sync()  # a round that did not pause
            self.error = {"error": {"type": "api_error", "message": "request timed out"}}
            self.worker.sync()
        self.assertEqual([line.rpartition(":")[2] for line in logs.output], [
            "approvals synchronization paused (auth)", "approvals synchronization paused (timeout)",
            "approvals synchronization paused (timeout)"])

    def test_a_sign_in_gone_for_days_is_logged_once(self):
        self.owner = ""
        with self.assertLogs("openmate.feishu.sync", "INFO") as logs:
            for _ in range(5):
                self.worker.sync()
                self.now += IDLE
        self.assertEqual(len(logs.output), 1)
        self.assertIn("approvals synchronization paused (auth)", logs.output[0])

    def test_missing_cli_shows_one_reason_without_reading(self):
        self.app.config["lark_cli"] = "/nonexistent/example-lark-cli"
        self.worker = self.create_worker()
        self.worker.sync()
        rows = section(self.page.render({"ui_version": 8}), "审批和任务")
        self.assertEqual(len(rows), 1)
        self.assertIn("没找到 lark-cli", str(rows[0]))
        self.assertFalse(self.commands)
