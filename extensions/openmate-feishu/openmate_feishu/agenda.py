"""The Feishu calendar in the Persona apps: a page in the main navigation and a card on Overview with today's and the
next days' events, read through lark-cli with the user's own sign-in. Read-only: OpenMate runs only
`lark-cli calendar +agenda`, never anything that writes, and keeps no credentials (lark-cli keeps them in ~/.lark-cli).

Settings: lark_cli (its path; else found on PATH or in a login shell, where an npm install usually is) and
lark_cli_profile (lark-cli's --profile: the app the user signed in to for Persona; empty is lark-cli's default).
"""

from __future__ import annotations

import datetime as _dt
import time
from typing import Any, Callable, Dict, List, Optional, Tuple

from openmate_core.drain import gate_of
from openmate_core.ui import Fresh, NotYet, Page, day_start, empty, row, snapshot_notice, snapshot_source, stat

from .larkcli import CalendarError, LarkCLI
from .meetings import ACTION as MEETING_OPEN

PAGE = "calendar"
CARD = "calendar-today"
DAYS = 7
AHEAD = 30.0  # older than this, read again in the background (the page shows the last read meanwhile)
STALE = 900.0
KEEP = 300.0  # while running, read this often anyway, so that a draw after a long while does not wait
REFRESH = 120
LATER_MOST = 30
PENDING_MOST = 30  # a page holds 300 items: invitations are also in their day's list
TODAY_MOST = 60
PAGE_WAIT = 12.0  # an open-calendar-event action can wait for a first read
WEEKDAYS = "一二三四五六日"
RSVP = {"needs_action": ("待回复", "caution"), "tentative": ("暂定", "caution"), "accept": ("已接受", "neutral"),
        "decline": ("已拒绝", "neutral")}


def event_time(t, tz) -> Tuple[Optional[_dt.datetime], bool]:
    """(the moment, all-day) of a start_time / end_time: {datetime, timezone}, {date}, or a timestamp."""
    if not isinstance(t, dict):
        return None, False
    if t.get("datetime"):
        try:
            d = _dt.datetime.fromisoformat(str(t["datetime"]).replace("Z", "+00:00"))
            return (d if d.tzinfo else d.replace(tzinfo=tz)).astimezone(tz), False
        except ValueError:
            return None, False
    if t.get("date"):
        try:
            return _dt.datetime.combine(_dt.date.fromisoformat(str(t["date"])), _dt.time(), tz), True
        except ValueError:
            return None, True
    if t.get("timestamp"):
        try:
            return _dt.datetime.fromtimestamp(int(t["timestamp"]), tz), False
        except (TypeError, ValueError, OverflowError, OSError):
            return None, False
    return None, False


class Event:
    def __init__(self, e: dict, tz):
        self.id = str(e.get("event_id") or "")
        self.title = str(e.get("summary") or "").strip() or "（无标题）"
        self.start, self.all_day = event_time(e.get("start_time"), tz)
        self.end, _ = event_time(e.get("end_time"), tz)
        self.rsvp = str(e.get("self_rsvp_status") or "")
        self.free = str(e.get("free_busy_status") or "").lower() == "free"  # marked free: not a meeting
        org = e.get("event_organizer") if isinstance(e.get("event_organizer"), dict) else {}
        self.organizer = str(org.get("display_name") or "")
        vchat = e.get("vchat") if isinstance(e.get("vchat"), dict) else {}
        self.video = bool(vchat.get("meeting_url"))
        link = str(e.get("app_link") or "")
        self.link = link if link.startswith("https://") else ""

    def span(self, with_day: bool = False) -> str:
        if self.start is None:
            return ""
        day = "%s 周%s " % (self.start.strftime("%m-%d"), WEEKDAYS[self.start.weekday()]) if with_day else ""
        if self.all_day:
            return day + "全天"
        end = self.end.strftime("%H:%M") if self.end else ""
        return day + self.start.strftime("%H:%M") + ("–" + end if end else "")

    def detail(self) -> str:
        parts = []
        if self.organizer:
            parts.append("组织者 " + self.organizer)
        if self.video:
            parts.append("视频会议")
        return " · ".join(parts)

    def badge(self) -> Optional[dict]:
        if self.rsvp in ("needs_action", "tentative"):
            text, tone = RSVP[self.rsvp]
            return {"text": text, "tone": tone}
        return None


class Agenda:
    """The next DAYS days of events, read in the background (Fresh)."""

    def __init__(self, app, clock: Callable[[], float] = time.time, cli: Optional[LarkCLI] = None,
                 spawn: Optional[Callable] = None):
        self.app = app
        self.clock = clock
        self.cli = cli or LarkCLI(app.config, gate=gate_of(app))
        source = snapshot_source(str(app.tz), self.cli.setting, self.cli.profile)
        self._fresh = Fresh(self._read, AHEAD, STALE, clock=clock,
                            key=lambda: (source, day_start(self.app.tz, self.clock())), spawn=spawn, name="calendar",
                            persist=(getattr(app, "store", None), "calendar"))

    def _read(self) -> List[dict]:
        begin = _dt.datetime.fromtimestamp(day_start(self.app.tz, self.clock()), self.app.tz)
        return self.cli.agenda(begin, begin + _dt.timedelta(days=DAYS))

    def warm(self) -> None:
        self._fresh.warm(every=KEEP, stop=getattr(self.app, "closing", None))

    def events(self, wait: Optional[float] = None) -> List[Event]:
        """The events; with wait, a first read is waited for that long at most (CalendarError "loading" after)."""
        tz = self.app.tz
        try:
            got = self._fresh.get(wait)
        except NotYet:
            raise CalendarError("正在读取日程，稍后自动刷新", "loading")
        out = [Event(e, tz) for e in got]
        out = [e for e in out if e.start is not None and e.rsvp != "decline"]
        out.sort(key=lambda e: (e.start, e.title))
        return out


class CalendarPage(Page):
    def __init__(self, app, agenda: Agenda, card: bool = False, meetings=None):
        self.app = app
        self.agenda = agenda
        self.card = card
        self.meetings = meetings

    def warm(self) -> None:
        self.agenda.warm()

    def _split(self, events: List[Event]):
        tz = self.app.tz
        now_ts = self.agenda.clock()
        now = _dt.datetime.fromtimestamp(now_ts, tz)
        tomorrow = _dt.datetime.fromtimestamp(day_start(tz, now_ts), tz) + _dt.timedelta(days=1)
        today = [e for e in events if e.start < tomorrow]
        later = [e for e in events if e.start >= tomorrow]
        return now, today, later

    def _stats(self, now, today: List[Event], events: List[Event], version: int) -> dict:
        timed = [e for e in today if not e.all_day]
        busy = [e for e in timed if not e.free]  # one marked free is listed, but is neither a meeting nor the next
        current = [e for e in busy if e.start <= now and (e.end or e.start) > now]
        upcoming = [e for e in busy if e.start > now]
        nxt = upcoming[0] if upcoming else None
        stats = [stat("今天", "%d 个" % len(today), "已过 %d 个" % sum(1 for e in timed if (e.end or e.start) <= now) if timed else "")]
        stats.append(stat("下一个", nxt.start.strftime("%H:%M") if nxt else "—", nxt.title if nxt else "今天没有了"))
        if current:
            end = max((e.end or e.start) for e in current)
            stats.append(stat("现在", "会议中", "%s 结束" % end.strftime("%H:%M"), "caution"))
        else:
            stats.append(stat("空闲", "到 " + nxt.start.strftime("%H:%M") if nxt else "今天都空", ""))
        pending = sum(1 for e in events if e.rsvp == "needs_action")
        if not self.card:
            stats.append(stat("待回复", pending, "接下来 %d 天" % DAYS, "caution" if pending else ""))
        if version >= 2:
            return {"type": "stat_grid", "stats": stats}
        return {"type": "text", "text": " · ".join("%s %s" % (s["label"], s["value"]) for s in stats)}

    def _row(self, e: Event, with_day: bool, interactive: bool, part: str) -> dict:
        # an event can be in two sections (an invitation is also one of the next days): keys are per section
        return row(e.title, e.detail(), e.span(with_day), "open:" + e.id if interactive and e.id else "",
                   key="%s:%s" % (part, e.id), badge=e.badge())

    def render(self, params: dict) -> dict:
        version = int(params.get("ui_version") or 1)
        recent = self.meetings.section(version) if self.meetings is not None and not self.card else None
        try:
            events = self.agenda.events(0.0)
        except CalendarError as e:
            loading = e.kind == "loading"
            sections = [{"items": [empty("正在读取日程" if loading else "日程读不到",
                                        "稍后自动刷新" if loading else e.message, version)]}]
            if recent:
                sections.append(recent)
            return {"sections": sections, "refresh_after": 5 if loading else REFRESH * 5}
        now, today, later = self._split(events)
        sections: List[Dict[str, Any]] = [{"items": [self._stats(now, today, events, version)]}]
        if self.card:
            nxt = [e for e in today if e.all_day or (e.end or e.start) > now][:3]
            sections.append({"items": [self._row(e, False, False, "next") for e in nxt] or [empty("今天没有日程了", "", version)]})
            return snapshot_notice({"sections": sections, "refresh_after": REFRESH}, ("", self.agenda._fresh))
        pending = [e for e in events if e.rsvp == "needs_action"]
        if pending:
            sections.append({"title": "待回复的邀请", "items": [self._row(e, True, True, "pending") for e in pending[:PENDING_MOST]],
                             **({"footer": "还有 %d 个" % (len(pending) - PENDING_MOST)} if len(pending) > PENDING_MOST else {})})
        sections.append({"title": "今天", "items": [self._row(e, False, True, "today") for e in today[:TODAY_MOST]]
                         or [empty("今天没有日程", "", version)],
                         **({"footer": "还有 %d 个" % (len(today) - TODAY_MOST)} if len(today) > TODAY_MOST else {})})
        if later:
            sections.append({"title": "接下来 %d 天" % (DAYS - 1),
                             "items": [self._row(e, True, True, "later") for e in later[:LATER_MOST]],
                             **({"footer": "还有 %d 个" % (len(later) - LATER_MOST)} if len(later) > LATER_MOST else {})})
        if recent:
            sections.append(recent)
        return snapshot_notice({"title": "日程", "sections": sections, "refresh_after": REFRESH},
                               ("", self.agenda._fresh))

    def action(self, params: dict) -> dict:
        a = params.get("action")
        aid = str(a.get("id") if isinstance(a, dict) else a or "")
        if self.meetings is not None and aid.startswith(MEETING_OPEN):
            return self.meetings.open(aid)
        if aid.startswith("open:"):
            try:
                events = self.agenda.events(PAGE_WAIT)
            except CalendarError as e:
                return {"toast": e.message}
            for e in events:
                if e.id == aid[5:]:
                    return {"open_url": e.link} if e.link else {"toast": "这个日程没有可以打开的链接"}
            return {"toast": "这个日程已经不在接下来 %d 天里了" % DAYS}
        return {}


def pages(app) -> Dict[str, Page]:
    agenda = Agenda(app)
    return {PAGE: CalendarPage(app, agenda), CARD: CalendarPage(app, agenda, card=True)}
