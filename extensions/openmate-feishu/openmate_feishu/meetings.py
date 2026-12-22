"""Synchronize finished Feishu meetings, then serve the cached rows to Persona."""

from __future__ import annotations

import datetime as dt
import json
import logging
import re
import tempfile
import threading
import time
from pathlib import Path
from urllib.parse import urlsplit

from openmate_core.drain import gate_of
from openmate_core.ui import empty, row
from openmate_core.views import rfc3339

from . import cli_watch
from .larkcli import CalendarError, LarkCLI, look_awake
from .meeting_store import MeetingStore
from .meeting_text import parse_note, plain_text, transcript_turns

log = logging.getLogger("openmate.meetings")
DAY = 86400
ACTIVE = 600
IDLE = 1800
IDENTITY_REFRESH = IDLE
TITLE_TTL = 7 * DAY
TRANSCRIPT_LIMIT = 200 * 1024
TRUNCATED = "\n（逐字稿太长，后面截掉了）"
SCOPES = ("vc:meeting.search:read vc:meeting:readonly minutes:minutes:readonly minutes:minutes.basic:read "
          "docx:document:readonly drive:drive.metadata:readonly")
ACTION = "meeting:open:"
_RETRY_FIELDS = {"tries", "misses", "next_try", "transcript_tries", "transcript_next"}
_BADGES = {
    "pending": ("等纪要", "caution"),
    "none": ("没有纪要", "neutral"),
    "denied": ("看不了", "caution"),
    "failed": ("读取失败", "caution"),
}


def _data(value):
    return value if isinstance(value, dict) else {}


def _entries(value):
    return [x for x in value if isinstance(x, dict)] if isinstance(value, list) else []


def _number(value, default, lo, hi):
    try:
        return min(hi, max(lo, int(value)))
    except (TypeError, ValueError, OverflowError):
        return default


def _time(value, tz):
    if value:
        try:
            parsed = dt.datetime.fromisoformat(str(value).replace("Z", "+00:00"))
            return (parsed if parsed.tzinfo else parsed.replace(tzinfo=tz)).timestamp()
        except (ValueError, OverflowError, OSError):
            pass
    return None


def _url(value):
    if not isinstance(value, str) or any(ord(c) < 32 for c in value):
        return ""
    try:
        parsed = urlsplit(value)
        return value if parsed.scheme == "https" and parsed.hostname and parsed.username is None else ""
    except ValueError:
        return ""


def _link(meeting):
    return meeting["note_url"] or meeting["minute_url"] or meeting["app_link"]


def _span(meeting, tz):
    start, end = meeting["start"], meeting["end"]
    stop = dt.datetime.fromtimestamp(end, tz)
    if start is None:
        return stop.strftime("%Y-%m-%d %H:%M 结束")
    begin = dt.datetime.fromtimestamp(start, tz)
    end_format = "%H:%M" if begin.date() == stop.date() else "%Y-%m-%d %H:%M"
    duration = max(0, int((end - start) / 60))
    return "%s–%s · %d 分钟" % (begin.strftime("%Y-%m-%d %H:%M"), stop.strftime(end_format), duration)


def _brief(meeting):
    return dict(meeting_id=meeting["meeting_id"], topic=meeting["topic"], state=meeting["state"], url=_link(meeting),
                start=rfc3339(meeting["start"]) if meeting["start"] is not None else "",
                end=rfc3339(meeting["end"]))


def _clip_transcript(raw):
    data = raw.encode("utf-8")
    if len(data) <= TRANSCRIPT_LIMIT:
        return raw
    return data[:TRANSCRIPT_LIMIT - len(TRUNCATED.encode("utf-8"))].decode("utf-8", "ignore").rstrip() + TRUNCATED


def _backoff(attempt):
    return ACTIVE * (2 ** min(attempt - 1, 10))


class SyncStopped(Exception):
    """An in-flight round has no more authorized work."""


class Meetings:
    def __init__(self, app, cli=None, clock=time.time, on_change=None):
        self.app = app
        self.cli = cli or LarkCLI(app.config, store=app.store, gate=gate_of(app))
        self.db = MeetingStore(app.store)
        self.clock = clock
        self.on_change = on_change or (lambda: None)
        self.looked = float("-inf")
        self._identity_at = float("-inf")
        self._identity = ("", "")
        self._synced = False
        self._notice = ""
        self._titles = {}  # keyed by verified identity, kind, token
        self._round = threading.Lock()
        self._paused = None  # why the last round paused (an error kind): logged once, when it begins

    @property
    def enabled(self):
        return self.app.config.get("meetings", True)

    @property
    def kb_enabled(self):
        return self.enabled and self.app.config.get("meetings_kb", True)

    @property
    def transcript_enabled(self):
        return self.app.config.get("meeting_transcript", False)

    def start(self):
        threading.Thread(target=self._loop, daemon=True, name="openmate-meetings").start()

    def _loop(self):
        stop = self.app.closing
        last = float("-inf")
        identity_due = self.clock() + IDLE / 2
        while not stop.is_set():
            quiet = look_awake()
            if quiet:  # just woke: no lark-cli yet (larkcli.Wake); the round due goes as soon as the quiet is over
                stop.wait(min(quiet, 15))
                continue
            now = self.clock()
            interval = ACTIVE if now - self.looked < IDLE else IDLE
            try:
                if self.enabled and now - last >= interval:
                    last = now
                    self.sync()
                    if look_awake():  # asleep during the round, which the quiet cut short: again once it is over
                        last = float("-inf")
                elif self.enabled and now >= identity_due:
                    # Discoveries that find no work do one search. Probe for external login changes separately.
                    self.check_identity()
                    identity_due = now + IDENTITY_REFRESH
                    if look_awake():
                        identity_due = now
            except Exception:
                if not stop.is_set():
                    log.exception("meeting synchronization failed")
            stop.wait(15)

    def look(self):
        if self.enabled:
            self.looked = self.clock()

    def _running(self):
        return self.enabled and not self.app.closing.is_set()

    def _read(self, args, timeout=25):
        gate_of(self.app).breathe()  # (what a round read is kept meeting by meeting: _save)
        if not self._running():
            raise SyncStopped()
        return _data(self.cli.read(args, timeout))

    def _set_identity(self, now):
        try:
            owner = self.cli.user_open_id(refresh=True)
        except CalendarError as error:
            if error.kind == "auth":
                cli_watch.report(self.app, False, self.cli)
            self._identity = ("", "")
            self._identity_at = float("-inf")
            self._synced = False
            raise
        cli_watch.report(self.app, bool(owner), self.cli)
        if owner != self._identity[0]:
            self._titles.clear()
            self._synced = False
        self._identity = owner, self.cli.cached_user_name
        self._identity_at = now
        if not owner:
            raise CalendarError("", "auth")
        return owner

    def sync(self):
        """One background round. Rows and notifications are committed in small transactions, with no CLI under a lock."""
        self._background(self._sync)

    def check_identity(self):
        now = self.clock()
        if now - self._identity_at >= IDLE / 2:
            self._background(lambda: self._set_identity(now), probe=True)

    def _background(self, work, probe=False):
        if not self._running() or not self._round.acquire(blocking=False):
            return
        previous = self._identity, self._synced, self._notice
        # a round that did not pause clears the reason; an identity check alone says nothing of the reads (a scope
        # missing for one of them is "auth" too): it keeps it
        paused = self._paused if probe else None
        try:
            with gate_of(self.app).unit("meetings") as ok:  # (held here while the program drains)
                if ok:
                    work()
        except SyncStopped:
            paused = self._paused  # stopped midway: says nothing either way
        except CalendarError as e:
            paused = e.kind
            if paused != self._paused:  # once per reason (it was every round, and nothing at all for auth)
                log.info("meeting synchronization paused (%s)", e.kind)
            if e.kind == "auth":
                self._identity = ("", "")
                self._identity_at = float("-inf")
                self._synced = False
                self._titles.clear()
                self._notice = "还没授权读会议：在这台电脑上运行 %s，按提示在飞书里确认" % (
                    self.cli.login_hint(e.scope or SCOPES))
            elif e.kind == "missing":
                self._identity = ("", "")
                self._identity_at = float("-inf")
                self._synced = False
                self._notice = e.message
        except BaseException:
            paused = self._paused  # (logged by the loop)
            raise
        finally:
            self._paused = paused
            self._round.release()
        if not self.app.closing.is_set() and previous != (self._identity, self._synced, self._notice):
            self.on_change()
            if previous[0][0] != self._identity[0] and self.kb_enabled:
                self.app.mark_changed("chats", "items")

    def _sync(self):
        now = self.clock()
        owner = self._identity[0] or self._set_identity(now)
        found = self._discover(owner, now)
        due = self.db.due(owner, now)
        transcripts = self.db.due_transcripts(owner, now) if self.transcript_enabled else []
        known = self.db.known(owner, found)
        new = found.keys() - known
        if now - self._identity_at >= 30 and (new or due or transcripts):
            # Recheck before an active round writes anything. An idle round just searches.
            if self._set_identity(now) != owner:
                self._sync()
                return
        if not self._running():
            raise SyncStopped()
        if new:
            self.db.discover(owner, {mid: found[mid] for mid in found if mid in new}, now)
            due = self.db.due(owner, now)
        changed = self._sync_notes(due, now)
        if self.transcript_enabled:
            # Includes those that just became ready. Their transcript gets its own archive position.
            changed |= self._sync_transcripts(owner, now)
        self._synced = True
        self._notice = ""
        if changed and not self.app.closing.is_set():
            self.on_change()

    def _discover(self, owner, now):
        date = dt.datetime.fromtimestamp(now, self.app.tz).date()
        days = _number(self.app.config.get("meetings_days"), 14, 1, 30) if self.db.has_rows(owner) else 30
        command = ["vc", "+search", "--participant-ids", owner, "--start", str(date - dt.timedelta(days=days)),
                   "--end", str(date + dt.timedelta(days=1)), "--page-size", "30"]
        found, token = {}, ""
        for _ in range(5):
            answer = self._read(command + (["--page-token", token] if token else []))
            for item in _entries(answer.get("items")):
                mid = str(item.get("id") or "")
                if not mid:
                    continue
                topic = str(item.get("display_info") or "").partition("\n")[0].strip() or "（无标题）"
                found[mid] = (topic, _url(_data(item.get("meta_data")).get("app_link")))
            following = str(answer.get("page_token") or "")
            if not answer.get("has_more") or not following or following == token:
                break
            token = following
        return found

    def _save(self, meeting, now, **fields):
        if not self._running():
            raise SyncStopped()
        notify = self.db.save(meeting["owner"], meeting["meeting_id"], dict(fields, updated=now))
        if notify and self.kb_enabled:
            self.app.mark_changed("chats")
        elif fields.get("state") == "denied" and self.kb_enabled:
            self.app.mark_changed("items")
        # Retry bookkeeping alone doesn't change what the pages display.
        return any(meeting[key] != value for key, value in fields.items() if key not in _RETRY_FIELDS)

    def _pending(self, meeting, now, **fields):
        end = fields.get("end", meeting["end"])
        misses = meeting["misses"] + 1
        if end is None or end > now:
            return self._save(meeting, now, **fields, next_try=now + ACTIVE, tries=0, misses=0)
        if now >= end + DAY:
            return self._save(meeting, now, **fields, state="none", next_try=0, tries=0)
        return self._save(meeting, now, **fields, next_try=min(end + DAY, now + _backoff(misses)), misses=misses, tries=0)

    def _failed(self, meeting, now, error, **fields):
        if error.kind in ("auth", "missing"):
            raise error
        if error.kind == "permission":
            return self._save(meeting, now, **fields, state="denied", next_try=0)
        tries = meeting["tries"] + 1
        return self._save(meeting, now, **fields, state="failed" if tries >= 6 else "pending", tries=tries,
                          next_try=0 if tries >= 6 else now + _backoff(tries))

    def _sync_notes(self, due, now):
        ready = []
        changed = False
        for i in range(0, len(due), 5):
            group = due[i:i + 5]
            try:
                answer = self._read(["vc", "+detail", "--meeting-ids", ",".join(m["meeting_id"] for m in group)])
            except CalendarError as e:
                for meeting in group:
                    changed |= self._failed(meeting, now, e)
                continue
            details = {str(x.get("meeting_id")): x for x in _entries(answer.get("meetings"))}
            for meeting in group:
                detail = details.get(meeting["meeting_id"])
                if not detail:
                    changed |= self._failed(meeting, now, CalendarError("会议详情缺失"))
                elif detail.get("error"):
                    changed |= self._failed(meeting, now, self.cli._error(detail))
                else:
                    changed |= self._sync_note(meeting, detail, now, ready)
        # One metadata request per round, across all detail batches.
        tokens = list(dict.fromkeys(fields["note_doc_token"] for _, fields in ready if fields.get("note_doc_token")))
        metas = {}
        if tokens:
            try:
                metas = {x.get("doc_token"): x for x in self._metas("docx", tokens)}
            except CalendarError as e:
                if e.kind in ("auth", "missing"):
                    raise
                if e.kind != "permission":
                    for meeting, fields in ready:
                        if fields.get("note_doc_token"):
                            changed |= self._failed(meeting, now, e, **fields)
                    ready = [(m, fields) for m, fields in ready if not fields.get("note_doc_token")]
        for meeting, fields in ready:
            meta = metas.get(fields.get("note_doc_token"), {})
            fields.update(note_url=_url(meta.get("url")), note_title=str(meta.get("title") or ""))
            changed |= self._save(meeting, now, **fields, state="ready", next_try=0, tries=0)
        return changed

    def _sync_note(self, meeting, detail, now, ready):
        fields = dict(start=_time(detail.get("start_time"), self.app.tz), end=_time(detail.get("end_time"), self.app.tz),
                      topic=str(detail.get("topic") or meeting["topic"]),
                      note_id=str(detail.get("note_id") or ""), minute_token=str(detail.get("minute_token") or ""))
        if not fields["end"] or fields["end"] > now or not (fields["note_id"] or fields["minute_token"]):
            return self._pending(meeting, now, **fields)
        try:
            if fields["note_id"]:
                note = _data(self._read(["note", "+detail", "--note-id", fields["note_id"]]).get("note"))
                fields.update(note_doc_token=str(note.get("note_doc_token") or ""),
                              verbatim_doc_token=str(note.get("verbatim_doc_token") or ""))
                result = parse_note(self._doc(fields["note_doc_token"])) if fields["note_doc_token"] else {}
                fields.update(result)
            else:
                artifacts = self._minute_artifacts(fields["minute_token"], ["--summary", "--todo", "--chapter"])
                fields.update(summary=str(artifacts.get("summary") or ""), chapters=_entries(artifacts.get("chapters")),
                              todos=[dict(text=str(t["content"]), owner=str(t.get("owner") or ""),
                                          done=bool(t.get("is_done")))
                                     for t in _entries(artifacts.get("todos")) if t.get("content")])
            if not any(fields.get(key) for key in ("summary", "todos", "chapters")):
                return self._pending(meeting, now, **fields)
            if fields["minute_token"]:
                try:
                    fields["minute_url"] = _url(self._minute(fields["minute_token"]).get("url"))
                except CalendarError as e:
                    if e.kind != "permission":
                        raise
        except CalendarError as e:
            return self._failed(meeting, now, e, **fields)
        ready.append((meeting, fields))
        return False

    def _minute(self, token, timeout=25):
        return _data(self._read(["minutes", "minutes", "get", "--params",
                                json.dumps({"minute_token": token})], timeout).get("minute"))

    def _minute_artifacts(self, token, options):
        answer = self._read(["minutes", "+detail", "--minute-tokens", token, *options])
        item = next((x for x in _entries(answer.get("minutes")) if x.get("minute_token") == token), None)
        if item is None:
            raise CalendarError("妙记详情缺失")
        if item.get("error"):
            raise self.cli._error(item)
        return _data(item.get("artifacts"))

    def _metas(self, kind, tokens, timeout=25):
        payload = {"request_docs": [{"doc_token": token, "doc_type": kind} for token in tokens], "with_url": True}
        return _entries(self._read(["drive", "metas", "batch_query", "--data", json.dumps(payload)], timeout).get("metas"))

    def _doc(self, token):
        if not self._running():
            raise SyncStopped()
        return self.cli.read_doc(token)

    def _transcript(self, meeting):
        if meeting["verbatim_doc_token"]:
            return _clip_transcript(plain_text(self._doc(meeting["verbatim_doc_token"])))
        if not meeting["minute_token"]:
            return ""
        with tempfile.TemporaryDirectory(prefix="meeting-", dir=self.app.data_dir) as work:
            data = self._minute_artifacts(meeting["minute_token"], ["--transcript", "--output-dir", work])
            if not data.get("transcript_file"):
                return ""
            try:
                base = Path(work).resolve()
                path = Path(data["transcript_file"])
                if not path.is_absolute():
                    path = path if path.is_file() else base / path
                path = path.resolve()
                if base not in path.parents or not path.is_file():
                    raise CalendarError("妙记逐字稿路径无效")
                with path.open("rb") as f:
                    raw = f.read(TRANSCRIPT_LIMIT + 4).decode("utf-8", "ignore")
                return _clip_transcript(raw)
            except (OSError, ValueError, RuntimeError, TypeError):
                raise CalendarError("读不到妙记逐字稿") from None

    def _sync_transcripts(self, owner, now):
        changed = False
        for meeting in self.db.due_transcripts(owner, now):
            if not self.transcript_enabled:
                break
            try:
                text = self._transcript(meeting)
                if not text and (meeting["verbatim_doc_token"] or meeting["minute_token"]):
                    raise CalendarError("逐字稿还未生成")
            except CalendarError as e:
                if e.kind in ("auth", "missing"):
                    raise
                tries = meeting["transcript_tries"] + 1
                after = -1 if tries >= 6 or e.kind == "permission" else now + _backoff(tries)
                self._save(meeting, now, transcript_tries=tries, transcript_next=after)
                continue
            changed |= self._save(meeting, now, transcript=text or None, transcript_next=-1)
        return changed

    def archive(self, after, limit):
        high = self.db.high_water()
        if not self.kb_enabled:
            return [], max(after, high), False
        owner = self._identity[0]
        if not owner:
            return [], after, False
        size = min(20, limit)
        initial = after
        changes = self.db.archive(owner, after, size + 1)
        more = len(changes) > size
        out, offered = {}, set()
        for meeting in changes[:size]:
            after = meeting["seq"]
            chat_id = "meeting-" + meeting["meeting_id"]
            transcript = meeting["part"] == "transcript"
            if transcript and not self.transcript_enabled:
                continue
            messages = self._messages(meeting, chat_id, transcript)
            if not messages:
                continue
            batch = out.setdefault(chat_id, {"chat": dict(id=chat_id, name=meeting["topic"], kind="meeting",
                                                           updated_at=rfc3339(meeting["end"])), "messages": []})
            batch["messages"].extend(messages)
            offered.add(meeting["meeting_id"])
        if owner != self._identity[0]:
            return [], initial, False
        if self.db.offered(owner, offered):
            self.app.mark_changed("items")
        return list(out.values()), after if more else max(after, high), more

    def _messages(self, meeting, chat_id, transcript):
        def message(suffix, position, sender, text, at):
            return dict(id=chat_id + "-" + suffix, position=str(position), sender_name=sender,
                        text=text, at=rfc3339(at), type="TEXT")

        end = meeting["end"]
        if transcript:
            start = meeting["start"] if meeting["start"] is not None else end
            turns = []
            elapsed = -1
            source = transcript_turns(meeting["transcript"] or "", allow_untimed=not meeting["verbatim_doc_token"])
            for i, (speaker, offset, text) in enumerate(source):
                elapsed = elapsed + 1 if offset is None else offset
                turns.append(message("t%d" % i, 5 + i, speaker, text, start + elapsed))
            return turns

        head = [meeting["topic"], _span(meeting, self.app.tz)]
        people = [p["name"] for p in meeting["people"] if p["name"]][:30]
        if people:
            head.append("参会人：" + "、".join(people))
        for label, col in (("智能纪要", "note_url"), ("妙记", "minute_url")):
            if meeting[col]:
                head.append(label + "：" + meeting[col])
        related = list(dict.fromkeys(_url(link) for link in meeting["links"]))
        for link in related:
            if link and link not in (meeting["note_url"], meeting["minute_url"]):
                head.append("相关链接：" + link)
        todos = "\n".join("- [%s] %s%s" % ("x" if t["done"] else " ", t["text"],
                                          "（" + t["owner"] + "）" if t["owner"] else "")
                          for t in meeting["todos"])
        chapters = "\n".join((" · ".join(str(c[k]) for k in ("title", "summary_content") if c.get(k)))
                             for c in meeting["chapters"]).strip()
        sections = [("head", "会议信息", "\n".join(head)),
                    ("summary", "智能纪要" if meeting["note_id"] else "妙记", meeting["summary"]),
                    ("todos", "待办", todos), ("chapters", "章节", chapters)]
        return [message(suffix, i, sender, text, end)
                for i, (suffix, sender, text) in enumerate(sections, 1) if text]

    def items(self, params):
        owner = self._identity[0]
        if not self.kb_enabled or not owner:
            return {"items": []}
        now = self.clock()
        items = []
        for meeting in self.db.recent(owner, now - 30 * DAY, now, 200, view="items"):
            chat = "meeting-" + meeting["meeting_id"]
            item = dict(kind="meetings", id=meeting["minute_token"] or "vc-" + meeting["meeting_id"],
                        title=meeting["topic"], at=rfc3339(meeting["start"] or meeting["end"]))
            if _link(meeting):
                item["url"] = _link(meeting)
            if meeting["state"] == "ready":
                item["where"] = self.app.platform.connector_id + "-" + chat
            items.append(item)
        return {"items": items if owner == self._identity[0] else []}

    def doc_title(self, params):
        return {"title": self._doc_title(params.get("url"))}

    def _doc_title(self, url):
        if not self.kb_enabled or not _url(url):
            return ""
        match = re.fullmatch(r"/(minutes|docx|wiki)/([A-Za-z0-9_-]+)/?", urlsplit(url).path)
        if not match:
            return ""
        kind, token = match.groups()
        owner = self._identity[0]
        title = self.db.cached_title(owner, kind, token) if owner else ""
        if title:
            return title if owner == self._identity[0] else ""
        key = (owner, kind, token)
        now = self.clock()
        cached = self._titles.get(key)
        if cached and now - cached[0] < TITLE_TTL:
            return cached[1] if owner == self._identity[0] else ""
        try:
            if kind == "minutes":
                title = self._minute(token, timeout=8).get("title")
            else:
                title = next((x.get("title") for x in self._metas(kind, [token], timeout=8)
                              if x.get("doc_token") == token), "")
        except (CalendarError, SyncStopped):
            return ""
        if not title or owner != self._identity[0]:
            return ""
        if owner:
            if len(self._titles) >= 512:
                self._titles.clear()
            self._titles[key] = now, str(title)
        return str(title)

    def tool(self, args):
        if not self.enabled:
            return "会议和妙记功能没开"
        self.look()
        owner = self._identity[0]
        mid = str(args.get("meeting_id") or "").strip()
        now = self.clock()
        if mid:
            meeting = self.db.get(owner, mid) if owner else None
            if not meeting or meeting["end"] > now or owner != self._identity[0]:
                return "没有找到这场已结束的会议"
            result = _brief(meeting)
            result.update({k: meeting[k] for k in ("summary", "todos", "chapters")})
            if meeting["transcript"]:
                result["transcript"] = meeting["transcript"][:20000]
        else:
            days = _number(args.get("days"), 7, 1, 30)
            query = str(args.get("query") or "").strip()
            recent = self.db.recent(owner, now - days * DAY, now, 50, query=query) if owner else []
            result = {"meetings": [_brief(m) for m in recent] if owner == self._identity[0] else []}
            if self._notice:
                result["notice"] = self._notice
        return json.dumps(result, ensure_ascii=False)

    def open(self, aid):
        self.look()
        owner = self._identity[0]
        meeting = self.db.get(owner, aid[len(ACTION):]) if self.enabled and owner else None
        if meeting and owner == self._identity[0] and meeting["end"] <= self.clock() and _link(meeting):
            return {"open_url": _link(meeting)}
        return {"toast": "这场会议没有可以打开的链接"}

    def section(self, version, *, today=False):
        if not self.enabled:
            return None
        self.look()
        title = "会议" if today else "最近的会议"
        if self._notice:
            return {"title": title, "items": [empty("会议读不到", self._notice, version)]}
        owner, name = self._identity
        if not self._synced or not owner:
            return None
        now = self.clock()
        meetings = self.db.recent(owner, now - (2 if today else 7) * DAY, now, 150 if today else 20, view="page")
        if owner != self._identity[0]:
            return None
        rows = [self._row(m) for m in (meetings[:5] if today else meetings)]
        if today:
            account = getattr(self.app, "account", None)
            stored_name = meetings[0]["self_name"] if meetings else None
            me = {owner, name, stored_name, getattr(account, "name", "")} - {"", None}
            todos = [(m, i, t) for m in meetings for i, t in enumerate(m["todos"])
                     if not t["done"] and t["owner"] in me][:5]
            if todos:
                rows.append({"type": "text", "text": "会上分给我的"})
                rows.extend(row(t["text"], m["topic"], action=ACTION + m["meeting_id"],
                                key="meeting-todo:%s:%d" % (m["meeting_id"], i)) for m, i, t in todos)
        return {"title": title, "items": rows or [empty("这段时间没有已结束的会议", "", version)]}

    def _row(self, meeting):
        state = meeting["state"]
        if state == "ready":
            badge = ("已入库", "positive") if meeting["archive_offered"] else (
                ("待入库", "neutral") if self.kb_enabled else ("未入库", "neutral"))
        else:
            badge = _BADGES[state]
        mid = meeting["meeting_id"]
        return row(meeting["topic"], _span(meeting, self.app.tz), action=ACTION + mid, key="meeting:" + mid,
                   badge={"text": badge[0], "tone": badge[1]})


def tools(app):
    name = app.cid + "_meetings"
    schema = {"name": name, "description": "只读查询最近结束的飞书会议、总结和待办。提供 meeting_id 查看单场会议的纪要。",
              "input_schema": {"type": "object", "properties": {
                  "query": {"type": "string", "description": "会议主题关键词"},
                  "days": {"type": "integer", "minimum": 1, "maximum": 30, "default": 7},
                  "meeting_id": {"type": "string"}}}}

    def read(args):
        service = getattr(app, "meetings", None)
        return service.tool(args) if service else "会议和妙记尚未同步"

    return {name: (schema, read)}
