"""Read-only pending approvals and tasks assigned to the CLI user."""

import datetime as dt
import json

from openmate_core.ui import empty, row

from .larkcli import CalendarError
from .meetings import _time, _url
from .sync_worker import Stopped, SyncWorker

TITLE = "审批和任务"
ACTION = "approval-task:"
SOURCES = (
    ("approvals", ["approval", "tasks", "query", "--topic", "1", "--page-size", "100"], "tasks"),
    ("tasks", ["task", "+get-my-tasks", "--complete=false", "--page-all"], "items"),
)
LABELS = {"approvals": "审批", "tasks": "任务"}


class Approvals(SyncWorker):
    setting = "approvals"

    def __init__(self, *args, **kwargs):
        super().__init__(*args, **kwargs)
        self.snapshot = self.owner, self._load(self.owner)
        self.notices = {}

    def _load(self, owner):
        try:
            return json.loads(self.app.store.meta_get("approvals:" + owner, "{}")) if owner else {}
        except ValueError:
            return {}

    def owner_changed(self):
        self.snapshot = self.owner, self._load(self.owner)
        self.notices = {}
        super().owner_changed()

    def on_error(self, error):
        super().on_error(error)
        self._set_notices({"identity": error.message} if error.kind in ("auth", "missing") else self.notices)

    def _set_notices(self, notices):
        if notices != self.notices:
            self.notices = notices
            self.on_change()

    def _sync(self):
        owner = self.sync_owner()
        now = self.clock()
        previous = self.snapshot[1] if self.snapshot[0] == owner else {}
        snapshot = dict(previous)
        seen = previous.get("seen", {})
        first_seen = now if "approvals" in previous else None
        notices = {}
        for kind, command, field in SOURCES:
            try:
                data = self.read(command)
                if not isinstance(data, dict) or not isinstance(data.get(field), list):
                    raise CalendarError("lark-cli 的回答看不懂")
            except CalendarError as error:
                if error.kind in ("auth", "missing", "permission"):
                    notices[kind] = LABELS[kind] + "读不到：" + error.message
                super().on_error(error)
                continue
            values = (self._approvals(data[field], seen, first_seen) if kind == "approvals"
                      else self._tasks(data[field], owner))
            unique = {item["id"]: item for item in values}
            snapshot[kind] = [unique[key] for key in sorted(unique)]
            if kind == "approvals":
                count = data.get("count")
                snapshot["approval_count"] = max(count, len(unique)) if isinstance(count, int) else len(unique)
                snapshot["seen"] = {key: item["first"] for key, item in unique.items()}
        if not self.running() or owner != self.current_owner:
            raise Stopped()
        if snapshot != previous:
            # Verify a changed snapshot before associating it with the cached CLI identity.
            if now - self._identity_at >= 30 and self.refresh_owner() != owner:
                return
            self.app.store.meta_set("approvals:" + owner, json.dumps(snapshot, ensure_ascii=False))
        changed = snapshot != previous or notices != self.notices
        self.snapshot, self.notices = (owner, snapshot), notices
        if changed:
            self.on_change()

    @staticmethod
    def _approvals(items, seen, first_seen):
        for value in items:
            if not isinstance(value, dict) or not value.get("task_id"):
                continue
            ident = str(value["task_id"])
            yield dict(id=ident, title=str(value.get("title") or value.get("definition_name") or "（无标题）"),
                       name=str(value.get("initiator_name") or ""), category=str(value.get("definition_name") or ""),
                       url=_url(value.get("link")), first=seen.get(ident, first_seen))

    def _tasks(self, items, owner):
        for value in items:
            if not isinstance(value, dict) or not value.get("guid") or value.get("completed"):
                continue
            if not any(isinstance(m, dict) and m.get("role") == "assignee" and m.get("id") == owner
                       for m in value.get("members") or []):
                continue
            yield dict(id=str(value["guid"]), title=str(value.get("summary") or "（无标题）"),
                       url=_url(value.get("url")), due=_time(value.get("due_at"), self.app.tz),
                       created=_time(value.get("created_at"), self.app.tz) or 0)

    def view(self):
        owner, current = self.snapshot
        snapshot = current if self.enabled and owner and owner == self.current_owner else {}
        notices = self.notices if self.enabled else {}
        return snapshot, notices

    def counts(self, view):
        snapshot, notices = view
        return (snapshot.get("approval_count", 0) if "approvals" not in notices else 0,
                len(snapshot.get("tasks", ())) if "tasks" not in notices else 0)

    def section(self, view, version, now):
        snapshot, notices = view
        if not snapshot and not notices:
            return None
        rows = [empty(text, "", version) for text in notices.values()]
        approvals = sorted(snapshot.get("approvals", ()), key=lambda item: (
            item["first"] is not None, item["first"] or 0, item["id"]))
        tasks = sorted(snapshot.get("tasks", ()), key=lambda item: (
            item["due"] is None, item["due"] or 0, item["created"], item["id"]))
        if approvals and "approvals" not in notices:
            rows.append({"type": "text", "text": "待我审批"})
            for item in approvals[:5]:
                first = item["first"]
                age = "" if first is None else "%d 小时前" % max(0, int((now.timestamp() - first) / 3600))
                detail = " · ".join(filter(None, (item["name"], item["category"])))
                rows.append(self._row("approvals", item, detail, age))
            if snapshot["approval_count"] > 5:
                rows.append({"type": "text", "text": "还有 %d 条" % (snapshot["approval_count"] - 5)})
        if tasks and "tasks" not in notices:
            rows.append({"type": "text", "text": "分给我的任务"})
            for item in tasks[:5]:
                label, badge = self._due(item["due"], now)
                rows.append(self._row("tasks", item, "", label, **({"badge": badge} if badge else {})))
            if len(tasks) > 5:
                rows.append({"type": "text", "text": "还有 %d 条" % (len(tasks) - 5)})
        return {"title": TITLE, "items": rows or [empty("没有等你审批的单子和任务", "", version)]}

    @staticmethod
    def _row(kind, item, detail, label, **extra):
        key = ACTION + kind + ":" + item["id"]
        return row(item["title"], detail, label, action=key if item["url"] else None, key=key, **extra)

    @staticmethod
    def _due(due, now):
        if due is None:
            return "无截止日期", None
        date = dt.datetime.fromtimestamp(due, now.tzinfo).date()
        days = (date - now.date()).days
        if days < 0:
            return "", {"text": "逾期 %d 天" % -days, "tone": "danger"}
        if not days:
            return "", {"text": "今天到期", "tone": "caution"}
        return date.isoformat(), None

    def open(self, aid):
        kind, _, ident = aid[len(ACTION):].partition(":")
        snapshot, notices = self.view()
        if kind in LABELS and kind not in notices:
            for item in snapshot.get(kind, ()):
                if item["id"] == ident and item["url"]:
                    return {"open_url": item["url"]}
        return {"toast": "这条待办没有可以打开的链接"}
