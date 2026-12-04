"""Agent 工作台: the user's own group as a desk for every Agent Persona runs (Claude Code, Codex, … on every computer,
as the hub lists them, agents.read), one topic per Agent. Off by default (the setting 「Agent 工作台」 and the group,
「工作台话题群」); while off nothing here reads, sends or takes a line, and /agent, 自动代答, the inbox, Persona's 渠道 and
the follow-ups of a thread go on as before.

- The topic: the first message is the Agent's status, edited in place (🟡 执行中, 🟠 等你确认, 🟢 待命, ⚫ 已结束), with its
  project, branch, computer, the last thing it was asked and when it last changed. A topic is opened for an Agent that
  works or waits for the user, or did anything since the desk was turned on (a few per round, so turning it on does
  not flood the group); the status is edited when the state changes, else at most every EDIT_EVERY.
- The user's own lines in a topic go to that Agent (agents.control, one client_msg_id per line: sent once however
  often it is tried); its answer comes back into the topic when the turn ends, cut into pieces (split_reply: by
  characters and UTF-8 bytes, a code block cut in two closed and opened again), formatted and, when the service
  refuses the format, as plain text. Lines in the group's main stream stay /agent's (only the commands below are
  taken there).
- 「话题里作答」 (workbench_asks, off by default): a question or approval an Agent waits on (GET /api/v1/interactions)
  goes into its topic; a reply there answers it: an option's number (POST …/choose, as a notification's tap, with the
  question's rev), y / n for an approval or a plan (POST …/resolve: allow, approve, a reason after n), words for a
  question that takes words. The hub decides what an extension may answer (only declining for cards only the user
  decides); what it refuses is said in the topic. A question answered elsewhere is taken back the way Persona's 渠道
  takes its own back (channel.ended_for_good, channel.take_back).
- 「工作台指令」 (workbench_commands, off by default): /ls lists the Agents, /tail [行数] shows the Agent's terminal
  (GET …/screen; its last items when the hub has no screen for it), /stop stops its turn (…/interrupt), /help; all
  answered here, no model asked. Off, they are lines like any other.

Everything is sent as the user into that one group only, once per key (the send journal), and told to the hub's
sent-as-user ledger (setting "workbench"). Only the user's own live lines are read (as /agent reads them); an echo of
what this sent, and an AI's line, never are.
"""

from __future__ import annotations

import hashlib
import json
import logging
import re
import threading
import time
from typing import Dict, List, Optional, Tuple

from . import views
from .agent import STOP_WORDS, _interrupted, agent_label, match_prefix, model_label
from .agents import kind_of, last_moved, project
from .backend import BackendError, SendRejected
from .channel import ended_for_good, take_back
from .hub import HubError
from .textutil import clip, local_stamp, one_line, rfc3339
from .ui import day_start
from .wire import RPCError

log = logging.getLogger("openmate.workbench")

NEW_TOPICS_MOST = 5  # topics opened in one round at most
EDIT_EVERY = 300.0  # a topic's status is edited at most this often, unless its state changed
MACHINES_EVERY = 600.0  # the computers' names are read again this often
KEEP = 7 * 86400.0  # what the workbench remembers of its messages, questions and lines
LS_MOST = 30
TAIL_LINES = 40
TAIL_MOST = 120
TAIL_CHARS = 6000
REPLY_CHARS = 6500  # one piece of an answer: at most so many characters…
REPLY_BYTES = 18000  # …and UTF-8 bytes (a message holds about 30 KB), before the AI mark and the piece number
REPLY_PIECES_MOST = 10
POST_TRIES = 3  # rounds an answer that did not all go out is tried again in (each piece once: the send journal)
TAKE_BACK_TRIES = 5  # rounds a question answered elsewhere is tried to be taken back in
UNSURE_LOOK = 50  # an opening status whose send is not known: looked for among the group's last so many messages
ASK_TEXT_MOST = 1500
FAIL_NOTE = "没能发给这个 Agent：%s"

STATES = {
    "needs": ("🟠", "等你确认"),
    "working": ("🟡", "执行中"),
    "stuck": ("🟡", "执行中（很久没有动静）"),
    "idle": ("🟢", "待命"),
    "ended": ("⚫", "已结束"),
}
ASK_KINDS = {"question": "要你回答", "permission": "要你批准", "plan": "计划要你确认", "screen": "终端里在等你",
             "elicitation": "要你填写"}
YES = ("y", "yes", "ok", "1", "是", "好", "好的", "同意", "允许", "批准", "可以", "确认", "行")
NO = ("n", "no", "2", "否", "不", "不行", "拒绝", "不同意", "不允许", "不批准")
COMMANDS = {"/ls": "ls", "/列表": "ls", "/tail": "tail", "/屏幕": "tail", "/stop": "stop", "/停": "stop",
            "/停止": "stop", "/help": "help", "/帮助": "help"}
HELP = ("Agent 工作台的指令（扩展直接处理，不经过模型）：\n"
        "/ls：列出各个 Agent 的状态\n"
        "/tail [行数]：在某个 Agent 的话题里发，看它终端的最后几行（默认 %d 行，最多 %d 行）\n"
        "/stop：在某个 Agent 的话题里发，让它停下这一轮\n"
        "话题里别的话都会发给这个 Agent。") % (TAIL_LINES, TAIL_MOST)
_FENCE = re.compile(r"^ {0,3}(`{3,}|~{3,})(.*)$")
_DIGITS = re.compile(r"^\d+(?:\s*[,，、\s]\s*\d+)*$")


# ---------------------------------------------------------------- pieces of an answer

def _fits(text: str, chars: int, most_bytes: int) -> bool:
    return len(text) <= chars and len(text.encode("utf-8")) <= most_bytes


def _cut_line(line: str, chars: int, most_bytes: int) -> List[str]:
    """A line longer than a piece, cut by characters so each part fits both budgets."""
    out, cur, used = [], [], 0
    for ch in line:
        b = len(ch.encode("utf-8"))
        if cur and (len(cur) + 1 > chars or used + b > most_bytes):
            out.append("".join(cur))
            cur, used = [], 0
        cur.append(ch)
        used += b
    if cur or not out:
        out.append("".join(cur))
    return out


def split_reply(text: str, chars: int = REPLY_CHARS, most_bytes: int = REPLY_BYTES) -> List[str]:
    """text cut into pieces of at most chars characters and most_bytes UTF-8 bytes each, between lines where it can.
    A piece that ends inside a fenced code block (``` or ~~~) closes it, and the next piece opens it again with the
    same opening line (```python), so every piece reads as it should on its own."""
    text = (text or "").strip("\n")
    if not text.strip():
        return []
    if _fits(text, chars, most_bytes):
        return [text]
    pieces: List[str] = []
    cur: List[str] = []
    size = [0, 0]  # the current piece's characters and bytes, the newlines between its lines counted
    fence: Optional[Tuple[str, str]] = None  # (marker, opening line) while inside a code block

    def add(line: str) -> None:
        sep = 1 if cur else 0
        cur.append(line)
        size[0] += len(line) + sep
        size[1] += len(line.encode("utf-8")) + sep

    def flush(reopen: bool) -> None:
        body = list(cur)
        if fence is not None:
            body.append(fence[0])  # closed where the piece ends
        if any(l.strip() and l != (fence or ("", ""))[1] for l in cur):
            pieces.append("\n".join(body))
        del cur[:]
        size[0] = size[1] = 0
        if fence is not None and reopen:
            add(fence[1])  # and opened again at the start of the next

    for raw in text.split("\n"):
        closing = (len(fence[0]) + 1) if fence is not None else 0
        reopen = (len(fence[1].encode("utf-8")) + 1) if fence is not None else 0
        room_chars, room_bytes = chars - 2 * closing - reopen - 1, most_bytes - 2 * closing - reopen - 1
        parts = [raw] if _fits(raw, room_chars, room_bytes) else _cut_line(raw, max(1, room_chars), max(4, room_bytes))
        for n, line in enumerate(parts):
            if len(parts) > 1 and cur and (n > 0 or size[0] + 1 + len(line) > chars or
                                           size[1] + 1 + len(line.encode("utf-8")) > most_bytes):
                flush(reopen=True)  # a line too long for a piece: each part of it a piece of its own, never rejoined
            m = _FENCE.match(line)
            after = fence
            if fence is None and m:
                after = (m.group(1), line.strip())
            elif fence is not None and m and m.group(1)[0] == fence[0][0] and len(m.group(1)) >= len(fence[0]) \
                    and not m.group(2).strip():
                after = None
            need_close = (len(after[0]) + 1) if after is not None else 0  # a piece still in a block after it closes it
            sep = 1 if cur else 0
            over = cur and (size[0] + sep + len(line) + need_close > chars or
                            size[1] + sep + len(line.encode("utf-8")) + need_close > most_bytes)
            if over:
                if fence is not None and after is None:
                    flush(reopen=False)  # the block's own closing line: the cut closes it already
                    fence = None
                    continue
                flush(reopen=True)
            add(line)
            fence = after
    if cur:
        flush(reopen=False)
    return pieces


# ---------------------------------------------------------------- the hub's question, as Persona words it

def go_json(value) -> str:
    """value as Go's encoding/json Marshal writes it (the hub hashes that): compact, <, > and & escaped, U+2028 and
    U+2029 escaped, the rest of Unicode as it is."""
    out = json.dumps(value, ensure_ascii=False, separators=(",", ":"))
    return (out.replace("<", "\\u003c").replace(">", "\\u003e").replace("&", "\\u0026")
            .replace("\u2028", "\\u2028").replace("\u2029", "\\u2029"))


def ask_rev(question: str, labels: List[str], multi: bool) -> str:
    """The rev a one-tap answer names its question by: the hub's askRev, sha256 of the JSON of the question, its
    options' labels in order and whether several may be chosen, the first 12 hex digits.
    From Persona (github.com/nwverse/persona, server/internal/hub/push_payload.go askRev, commit
    678adc29dc6510855760e3640e38726ebb848c15)."""
    doc = go_json({"question": question, "options": list(labels), "multi_select": bool(multi)})
    return hashlib.sha256(doc.encode("utf-8")).hexdigest()[:12]


def _options(q: dict) -> List[dict]:
    return [o for o in (q.get("options") or []) if isinstance(o, dict)]


def ask_view(ix: dict) -> Tuple[str, dict]:
    """A waiting card as the words put in the topic, and how a reply answers it: data["how"] is "choose" (an option's
    number), "text" (words), "allow" (y / n), "approve" (y / n), "dialog" (a terminal dialog's option) or "app" (only
    in the app: several questions, fields to fill in, a secret, a form)."""
    kind = str(ix.get("kind") or "")
    lines = ["🟠 等你确认 · " + ASK_KINDS.get(kind, "等你处理")]
    data: Dict[str, object] = {"kind": kind, "how": "app"}
    qs = [q for q in (ix.get("questions") or []) if isinstance(q, dict)]
    app_only = bool(ix.get("fields") or ix.get("secret") or ix.get("elicitation"))
    if kind == "question" and len(qs) == 1 and not app_only:
        q = qs[0]
        words = str(q.get("question") or "").strip()
        if q.get("header"):
            lines.append("【%s】" % one_line(str(q["header"]), 40))
        lines.append(clip(words, ASK_TEXT_MOST))
        opts = _options(q)
        if opts:
            for i, o in enumerate(opts, 1):
                desc = str(o.get("description") or "").strip()
                lines.append("%d. %s%s" % (i, one_line(str(o.get("label") or ""), 80),
                                           "：" + one_line(desc, 80) if desc else ""))
            multi = bool(q.get("multi_select"))
            lines.append("回复编号作答%s，也可以直接写你的回答。" % ("（可以多选，用逗号隔开，如 1,3）" if multi else ""))
            data.update(how="choose", question=words, labels=[str(o.get("label") or "") for o in opts], multi=multi)
        else:
            lines.append("直接回复你的回答。")
            data.update(how="text", question=words)
    elif kind == "question":
        for q in qs[:5]:
            lines.append("· " + one_line(str(q.get("question") or ""), 120))
        lines.append("这个问题要填的不止一项，请在 Persona App 里回答。")
    elif kind == "permission" and not app_only:
        title = str(ix.get("tool_title") or ix.get("tool_name_title") or ix.get("tool_name") or "一个操作")
        lines.append("它想：" + one_line(title, 80))
        summary = str(ix.get("summary") or "").strip()
        command = ""
        tin = ix.get("tool_input")
        if isinstance(tin, dict):
            command = str(tin.get("command") or "").strip()
            summary = summary or str(tin.get("description") or "").strip()
        if summary:
            lines.append(clip(summary, ASK_TEXT_MOST))
        if command:
            lines.append("```\n%s\n```" % clip(command, ASK_TEXT_MOST))
        if ix.get("reason"):
            lines.append("原因：" + one_line(str(ix["reason"]), 200))
        lines.append("回复 y（或 1）允许，n（或 2）拒绝；拒绝时可以在 n 后面写原因。")
        data.update(how="allow")
    elif kind == "plan" and not app_only:
        lines.append(clip(str(ix.get("plan") or ix.get("summary") or "").strip(), ASK_TEXT_MOST))
        lines.append("回复 y 批准这个计划，n 不批准；不批准时可以在 n 后面写修改意见。")
        data.update(how="approve")
    elif kind == "screen" and isinstance(ix.get("dialog"), dict) and not app_only:
        d = ix["dialog"]
        opts = _options(d)
        lines.append(clip(str(d.get("question") or ix.get("summary") or "").strip(), ASK_TEXT_MOST))
        if d.get("command"):
            lines.append("```\n%s\n```" % clip(str(d["command"]), ASK_TEXT_MOST))
        usable = [o for o in opts if not o.get("kind")]  # an option that wants typed words is the app's
        if opts and not d.get("multi") and usable:
            for i, o in enumerate(opts, 1):
                lines.append("%d. %s" % (i, one_line(str(o.get("label") or ""), 80)))
            lines.append("回复编号选择。")
            data.update(how="dialog", keys=[str(o.get("key") or "") if not o.get("kind") else "" for o in opts])
        else:
            lines.append("这个要在 Persona App 里处理。")
    else:
        text = str(ix.get("summary") or (ix.get("elicitation") or {}).get("message") or "").strip() \
            if isinstance(ix.get("elicitation") or {}, dict) else str(ix.get("summary") or "")
        if text:
            lines.append(clip(text, ASK_TEXT_MOST))
        lines.append("这个要在 Persona App 里处理。")
    return "\n".join(l for l in lines if l is not None), data


def parse_answer(text: str, data: dict) -> Optional[dict]:
    """How a reply answers the question (ask_view's data): {"choose": [indexes]} or {"resolve": Resolution}; None when
    it is no answer to it."""
    t = (text or "").strip()
    how = data.get("how")
    if not t or how == "app":
        return None
    first, _, rest = t.partition(" ")
    word = first.strip().lower().rstrip("。.!！")
    if how == "choose":
        labels = list(data.get("labels") or [])
        if _DIGITS.match(t):
            picks = [int(x) - 1 for x in re.split(r"[,，、\s]+", t) if x]
            if picks and all(0 <= p < len(labels) for p in picks) and len(set(picks)) == len(picks) and \
                    (len(picks) == 1 or data.get("multi")):
                return {"choose": picks}
            return None
        return {"resolve": {"answers": {str(data.get("question") or ""): t}}}
    if how == "text":
        return {"resolve": {"answers": {str(data.get("question") or ""): t}}}
    if how in ("allow", "approve"):
        if word in YES and not rest.strip():
            return {"resolve": {"allow": True} if how == "allow" else {"approve": True}}
        if word in NO:
            why = rest.strip()
            if how == "allow":
                return {"resolve": dict({"allow": False}, **({"message": why} if why else {}))}
            return {"resolve": dict({"approve": False}, **({"feedback": why} if why else {}))}
        return None
    if how == "dialog" and t.isdigit():
        keys = list(data.get("keys") or [])
        i = int(t) - 1
        if 0 <= i < len(keys) and keys[i]:
            return {"resolve": {"option": keys[i]}}
    return None


def answer_words(ans: dict, data: dict) -> str:
    """What an answer was, in a few words (the question's message says so once it went in)."""
    if "choose" in ans:
        labels = list(data.get("labels") or [])
        return "、".join(labels[i] for i in ans["choose"] if 0 <= i < len(labels))
    r = ans.get("resolve") or {}
    if "allow" in r:
        return "允许" if r["allow"] else "拒绝" + ("（%s）" % one_line(r["message"], 60) if r.get("message") else "")
    if "approve" in r:
        return "批准" if r["approve"] else "不批准" + ("（%s）" % one_line(r["feedback"], 60) if r.get("feedback") else "")
    if "answers" in r:
        return one_line(next(iter(r["answers"].values()), ""), 80)
    if "option" in r:
        keys = list(data.get("keys") or [])
        return "选项 %d" % (keys.index(r["option"]) + 1) if r["option"] in keys else "已选择"
    return "已作答"


# ---------------------------------------------------------------- the desk

def state_of(s: Optional[dict], now: float, today_start: float) -> str:
    if s is None:
        return "ended"
    k = kind_of(s, now, today_start)
    if k in ("needs", "working", "stuck"):
        return k
    if str(s.get("state") or "") == "offline" or str(s.get("status") or "") in ("offline", "closed", "exited"):
        return "ended"
    return "idle"


class Workbench:
    def __init__(self, app):
        self.app = app
        cfg = app.config
        self.enabled = bool(cfg.get("workbench", False))
        self.setting = str(cfg.get("workbench_chat") or "").strip()
        self.asks = bool(cfg.get("workbench_asks", False))
        self.commands = bool(cfg.get("workbench_commands", False))
        self._stop = threading.Event()
        self._wake = threading.Event()
        self._thread: Optional[threading.Thread] = None
        self._round_mu = threading.Lock()
        self._topic_locks: Dict[str, threading.Lock] = {}
        self._mu = threading.Lock()
        self._sessions: List[dict] = []  # the last read of the Agents
        self._sessions_at = 0.0
        self._machines: Dict[str, str] = {}
        self._machines_at = 0.0
        self._history: Dict[tuple, dict] = {}  # the question history read so far (channel.ended_for_good)
        self._last_prune = 0.0

    # ---------------------------------------------------------------- which group

    def declared(self) -> bool:
        """The extension offers the desk (its manifest has the setting): only Feishu's does."""
        props = ((self.app.manifest.get("configuration") or {}).get("properties") or {})
        return "workbench" in props

    def on(self) -> bool:
        app = self.app
        return (self.enabled and bool(self.setting) and app.connector_on and app.hub_role != "member"
                and getattr(app.hub, "available", False))

    def chat(self) -> str:
        """The desk's group: the setting, when it is a chat this extension stored, the account is still in, and it is
        not the 「Persona 渠道会话」 (whose every line is Persona's): "" else."""
        store = self.app.store
        if not self.on() or store is None:
            return ""
        s = self.setting
        if store.get_chat(s) is None or store.is_gone(s):
            return ""
        channel = getattr(self.app, "channel", None)
        if channel is not None and s == getattr(channel, "setting", ""):
            return ""
        return s

    def status_line(self) -> str:
        if not self.enabled:
            return "没有开启"
        if not self.setting:
            return "已打开，但还没有填「工作台话题群」"
        chat = self.chat()
        if not chat:
            channel = getattr(self.app, "channel", None)
            if channel is not None and self.setting == getattr(channel, "setting", ""):
                return "没有生效：「工作台话题群」和「Persona 渠道会话」是同一个会话"
            if not self.on():
                return "没有生效（连接器关着、不是主 hub，或拿不到 Persona hub）"
            return "没有生效：找不到「工作台话题群」这个会话（要是这个扩展收到过消息的会话）"
        n = len(self.app.store.wb_topics(chat))
        return "已开启（%d 个话题；话题里作答：%s；工作台指令：%s）" % (
            n, "开" if self.asks else "关", "开" if self.commands else "关")

    # ---------------------------------------------------------------- lifecycle

    def start(self) -> None:
        if not (self.enabled and self.setting):
            return  # off: nothing reads the hub or the group
        if self.app.store is not None:
            self.app.store.wb_restart()  # a question cut off while it was being taken back: looked at again
        self._thread = threading.Thread(target=self._loop, name="openmate-workbench", daemon=True)
        self._thread.start()

    def stop(self) -> None:
        self._stop.set()
        self._wake.set()
        th = self._thread
        if th is not None and th is not threading.current_thread():
            th.join(3.0)

    def _loop(self) -> None:
        first = True
        while not self._stop.is_set():
            self._wake.wait(min(1.0, self.app.timing.workbench_poll) if first else self.app.timing.workbench_poll)
            first = False
            self._wake.clear()
            if self._stop.is_set() or self.app.closing.is_set():
                return
            try:
                self.round()
            except Exception:
                if not self.app.closing.is_set():
                    log.exception("Agent 工作台: a round failed")

    def _ready(self) -> bool:
        app = self.app
        return (app.store is not None and app.backend is not None and app.signed_in and app.link == "up"
                and not app.handing_off())

    def round(self) -> None:
        """Read the Agents (and what they wait on), open and refresh their topics, follow the lines handed over."""
        with self._round_mu:
            if not self._ready():
                return
            chat = self.chat()
            if not chat:
                return
            app, store = self.app, self.app.store
            epoch = app.account_epoch()
            now = time.time()
            if now - self._last_prune > 3600:
                self._last_prune = now
                store.wb_prune(now - KEEP)
            since_key = "workbench_since:" + chat
            since = float(store.meta_get(since_key) or 0)
            if not since:
                since = now
                store.meta_set(since_key, repr(now))
            try:
                sessions = app.hub.agent_sessions()
            except HubError as e:
                log.info("Agent 工作台: the Agents could not be read (%s)", e.code or e.status)
                return
            with self._mu:
                self._sessions, self._sessions_at = sessions, now
            waiting: Optional[List[dict]] = None
            if self.asks:
                try:
                    waiting = app.hub.pending_interactions()
                except HubError as e:
                    log.info("Agent 工作台: the waiting questions could not be read (%s)", e.code or e.status)
            self._topics(chat, sessions, since, epoch)
            if waiting is not None:
                self._post_asks(chat, waiting, epoch)
                self._end_asks(chat, waiting, epoch)
            self._follow_turns(epoch)

    # ---------------------------------------------------------------- topics

    def _machine_name(self, mid: str) -> str:
        now = time.time()
        if now - self._machines_at > MACHINES_EVERY:
            self._machines_at = now
            try:
                self._machines = {str(m["id"]): str(m.get("name") or m["id"]) for m in self.app.hub.machines()}
            except HubError:
                pass
        return self._machines.get(mid, mid)

    def _snap(self, s: dict) -> dict:
        """What the status shows of a session, kept with its topic (an Agent gone from the list still shows it)."""
        return {"title": one_line(str(s.get("title") or project(s) or "Agent"), 40), "project": project(s),
                "branch": str(s.get("branch") or ""), "agent": str(s.get("agent") or ""),
                "model": model_label(str(s.get("model") or "")), "machine": self._machine_name(str(s.get("machine_id") or "")),
                "activity": one_line(str(s.get("activity") or ""), 60), "moved": last_moved(s)}

    def render(self, state: str, snap: dict, data: dict) -> str:
        emoji, word = STATES[state]
        lines = ["%s %s｜%s" % (emoji, word, snap.get("title") or "Agent")]
        where = [b for b in ("项目 " + snap["project"] if snap.get("project") else "",
                             "分支 " + snap["branch"] if snap.get("branch") else "") if b]
        if where:
            lines.append(" · ".join(where))
        who = []
        label = agent_label(snap.get("agent") or "")
        if snap.get("agent") and "🤖" not in label:
            who.append(label)
        if snap.get("model"):
            who.append(snap["model"])
        if snap.get("machine"):
            who.append("电脑 " + snap["machine"])
        if who:
            lines.append(" · ".join(who))
        if state in ("working", "stuck") and snap.get("activity"):
            lines.append("在做：" + snap["activity"])
        if data.get("last_cmd"):
            lines.append("最近指令：" + one_line(data["last_cmd"], 80))
        moved = float(snap.get("moved") or 0)
        if moved:
            lines.append("更新于 " + local_stamp(moved, self.app.tz))
        lines.append("在这个话题里回复，就是发给这个 Agent。")
        return "\n".join(lines)

    def _topics(self, chat: str, sessions: List[dict], since: float, epoch: int) -> None:
        store = self.app.store
        now = time.time()
        start = day_start(self.app.tz, now)
        topics = store.wb_topics(chat)
        live = {(str(s.get("machine_id") or ""), str(s.get("session_id") or "")): s for s in sessions}
        order = {"needs": 0, "stuck": 1, "working": 2, "idle": 3, "ended": 4}
        opened = 0
        for key, s in sorted(live.items(), key=lambda kv: (order[state_of(kv[1], now, start)], -last_moved(kv[1]))):
            if self._stop.is_set() or not self.app.owns(epoch):
                return
            row = topics.get(key)
            state = state_of(s, now, start)
            if row is None:
                if s.get("archived") or opened >= NEW_TOPICS_MOST:
                    continue
                if state not in ("needs", "working", "stuck") and last_moved(s) < since:
                    continue  # quiet since before the desk was turned on: no topic of its own yet
                if self._open(chat, key, s, state, epoch):
                    opened += 1
                continue
            if not row.get("root_id"):
                if (row.get("data") or {}).get("unsure"):
                    self._adopt(chat, row, epoch)
                continue
            self._refresh(chat, row, s, state, epoch)
        for key, row in topics.items():
            if key not in live and row.get("root_id") and row.get("state") != "ended":
                self._refresh(chat, row, None, "ended", epoch)

    def _open(self, chat: str, key: Tuple[str, str], s: dict, state: str, epoch: int) -> bool:
        store = self.app.store
        snap = self._snap(s)
        data = {"snap": snap}
        if state in ("working", "stuck", "needs"):
            data["last_cmd"] = self._last_instruction(*key)
        text = self.render(state, snap, data)
        row = {"chat_id": chat, "machine_id": key[0], "session_id": key[1], "root_id": "", "text": text,
               "state": state, "data": data}
        at = time.time()
        try:
            res = self._deliver(chat, "workbench:topic:%s:%s:%s" % (chat, key[0], key[1]), text, epoch=epoch,
                                summary="Agent 工作台为一个 Agent 开了话题，以你的身份发到")
        except RPCError as e:
            if "不确定" not in str(e):
                log.info("Agent 工作台: a topic was not opened (%s)", e.code or "error")
                return False  # surely not sent: opened again next round
            # it may be in the group: never sent again; its echo is looked for (_adopt), else it has no topic
            data["unsure"] = at
            with self.app.owned(epoch) as ok:
                if ok:
                    store.wb_topic_put(row)
            log.info("Agent 工作台: whether a topic was opened is not known: looked for, not sent again")
            return True
        root = str(res.get("message_ref") or "")
        if not root:
            return False
        with self.app.owned(epoch) as ok:
            if not ok:
                return False
            store.wb_topic_put(dict(row, root_id=root))
        log.info("Agent 工作台: a topic was opened for an Agent (%s)", state)
        return True

    def _adopt(self, chat: str, row: dict, epoch: int) -> None:
        """A topic whose opening send is not known: its status, when the group's last messages have it as the user's
        own (the send's echo), is its root from now on."""
        sent = float((row.get("data") or {}).get("unsure") or 0)
        for m in self.app.store.messages_before(chat, None, UNSURE_LOOK):  # the oldest first: the echo comes at once
            at = float(m.get("at") or m.get("received") or 0)
            if m.get("mine") and not m.get("root_id") and (m.get("text") or "").strip() == (row.get("text") or "").strip() \
                    and sent - 60 <= at <= sent + 300:
                with self.app.owned(epoch) as ok:
                    if ok and self.app.store.wb_topic_by_root(chat, m["id"]) is None:
                        data = dict(row.get("data") or {})
                        data.pop("unsure", None)
                        self.app.store.wb_topic_put(dict(row, root_id=m["id"], data=data))
                        self.app.store.wb_msg_add(chat, m["id"])
                        log.info("Agent 工作台: a topic whose opening was not known was found in the group")
                return

    def _refresh(self, chat: str, row: dict, s: Optional[dict], state: str, epoch: int) -> None:
        """The topic's status edited when it reads differently: at once when the state changed, else at most every
        EDIT_EVERY (a failed edit is tried again a minute later at the soonest)."""
        if not row.get("root_id"):
            return
        old = dict(row.get("data") or {})
        data = dict(old)
        was = row.get("state") or ""
        if s is not None and state in ("working", "stuck", "needs") and was not in ("working", "stuck", "needs"):
            cmd = self._last_instruction(row["machine_id"], row["session_id"])
            if cmd:
                data["last_cmd"] = cmd
        data["snap"] = self._snap(s) if s is not None else dict(old.get("snap") or {})
        text = self.render(state, data["snap"], data)
        if text == row.get("text"):
            return
        now = time.time()
        if now - float(old.get("edit_failed") or 0) < 60:
            return
        if state == was and now - float(old.get("edited") or row.get("created") or 0) < EDIT_EVERY:
            return  # the same state: at most every EDIT_EVERY
        if self._edit(chat, row["root_id"], text, "Agent 工作台更新了一个 Agent 的状态", epoch):
            data["edited"] = now
            data.pop("edit_failed", None)
            put = dict(row, text=text, state=state, data=data)
        else:
            put = dict(row, data=dict(old, edit_failed=now))  # the state stays as shown: tried again
        with self.app.owned(epoch) as ok:
            if ok:
                self.app.store.wb_topic_put(put)

    def _last_instruction(self, mid: str, sid: str) -> str:
        """The last thing the Agent was asked (its last line of the user's), "" when it cannot be read."""
        try:
            res = self.app.hub.items(mid, sid) or {}
        except HubError:
            return ""
        for it in reversed(res.get("items") or []):
            if isinstance(it, dict) and it.get("role") == "user" and (it.get("kind") or "text") == "text" and \
                    str(it.get("text") or "").strip():
                return one_line(str(it["text"]), 200)
        return ""

    # ---------------------------------------------------------------- sending

    def _deliver(self, chat: str, key: str, text: str, reply_to: str = "", root: str = "", rich: bool = False,
                 summary: str = "", epoch: Optional[int] = None, session: Tuple[str, str] = ("", "")) -> dict:
        """text into the desk's group as the user, once per key (the send journal), only while the account of epoch is
        the one signed in; formatted when rich (plain when the service refuses the format); told to the ledger."""
        app = self.app
        epoch = app.account_epoch() if epoch is None else epoch
        owner = getattr(app, "_owner", "")
        key = "%s@%s" % (key, owner)  # each account's own: the journal outlives an account switch

        def go() -> dict:
            if not app.owns(epoch, owner=owner):
                raise RPCError("换了%s账号，这条不再以你的身份发出" % app.platform.name, "cannot_send")
            if self.chat() != chat:
                raise RPCError("Agent 工作台已经关了，或者换了群", "cannot_send")
            try:
                mid = app.send_as_user(chat, text, reply_to or None, root or None, rich=rich)
            except SendRejected:
                if not rich:
                    raise
                mid = app.send_as_user(chat, text, reply_to or None, root or None)  # the format refused: plain
            app.store.wb_msg_add(chat, str(mid or ""))
            app.record_sent(chat, text, str(mid or ""), reply_to=reply_to, root=root, setting="workbench",
                            session_id=session[1], machine_id=session[0],
                            summary=summary + views.where(app.platform.name, app.store.get_chat(chat), chat))
            return {"text": "已发送", "message_ref": mid, "chat": chat}

        return app.send_once(key, "workbench", go)

    def _edit(self, chat: str, mid: str, text: str, summary: str, epoch: int) -> bool:
        app = self.app
        if not app.owns(epoch) or app.backend is None:
            return False
        try:
            app.backend.edit(chat, mid, text)
        except BackendError as e:
            log.info("Agent 工作台: a message was not edited (%s)", e.kind)
            return False
        app.record_sent(chat, text, mid, setting="workbench",
                        summary=summary + "（" + views.where(app.platform.name, app.store.get_chat(chat), chat) + "）")
        return True

    def _note(self, chat: str, row: dict, key: str, text: str, epoch: Optional[int]) -> None:
        """A short line under the user's line, in its topic."""
        root = row.get("root_id") or row.get("id") or ""
        try:
            self._deliver(chat, key, text, reply_to=row.get("id") or "", root=root,
                          summary="Agent 工作台把一句提示以你的身份发到", epoch=epoch)
        except RPCError as e:
            log.info("Agent 工作台: a note was not sent (%s)", e.code or "error")

    def _react(self, chat: str, mid: str, reaction: str, off: str = "", epoch: Optional[int] = None) -> None:
        backend = self.app.backend
        if backend is None or not self.app.owns(epoch):
            return
        try:
            if off:
                backend.unreact(chat, mid, off)
            if reaction:
                backend.react(chat, mid, reaction)
        except BackendError as e:
            log.info("Agent 工作台: a reaction was not set (%s)", e.kind)

    # ---------------------------------------------------------------- the user's lines

    def _ours(self, chat: str, row: dict) -> bool:
        store = self.app.store
        mid = str(row.get("id") or "")
        if store.wb_msg_has(chat, mid) or store.wb_topic_by_root(chat, mid) is not None:
            return True
        agent = self.app.agent
        return agent is not None and agent._own_echo(row, all_sends=True)

    def take(self, row: dict, body: str, epoch: Optional[int] = None) -> bool:
        """A fresh line of the user's own (as /agent reads it): True when it is the desk's (an Agent's topic, or a
        command in the group); False leaves it to /agent as before (also when the desk itself fails on it)."""
        if not self.enabled:
            return False
        try:
            return self._take(row, body, epoch)
        except Exception:
            log.exception("Agent 工作台: a line could not be looked at (left to /agent)")
            return False

    def _take(self, row: dict, body: str, epoch: Optional[int]) -> bool:
        chat = self.chat()
        if not chat or row.get("chat_id") != chat or not self._ready():
            return False
        if self._ours(chat, row):
            return True
        app = self.app
        said = (body or row.get("text") or "").strip()
        if app.agent is not None and app.agent._other_ai(said):
            return True  # an AI's line: never handed to an Agent
        root = str(row.get("root_id") or row.get("thread_id") or "")
        topic = app.store.wb_topic_by_root(chat, root) if root else None
        req = match_prefix(said, app.agent.prefix) if app.agent is not None else None
        text = (req if req is not None else said).strip()
        name = text.split(None, 1)[0].lower() if text else ""
        if topic is None:
            if self.commands and COMMANDS.get(name) in ("ls", "help"):
                self._spawn(self._command, chat, row, None, text, epoch)
                return True
            if self.commands and COMMANDS.get(name) in ("tail", "stop"):
                self._spawn(self._hint, chat, row, "在某个 Agent 的话题里发 %s。" % name, epoch)
                return True
            return False  # the group's main stream (or a topic not an Agent's): /agent's, as before
        if text.lower() in STOP_WORDS and not self.commands:
            return False  # /stop is /agent's unless the commands are on
        if self.commands and (name in COMMANDS or text.lower() in STOP_WORDS):
            self._spawn(self._command, chat, row, topic, text, epoch)
            return True
        if self.asks and app.store.wb_asks_open(chat, topic["root_id"]):
            self._spawn(self._answer, chat, row, topic, text, epoch)
            return True
        if not text:
            self._spawn(self._hint, chat, row, "Agent 工作台现在只转发文字。", epoch)
            return True
        self._spawn(self._forward, chat, row, topic, text, epoch)
        return True

    def _spawn(self, fn, *args) -> None:
        def run():
            topic = args[2] if len(args) > 2 and isinstance(args[2], dict) else None
            lock = self._lock_for(topic["root_id"] if topic else "main")
            with lock:  # one line of a topic at a time, in the order they came
                try:
                    fn(*args)
                except Exception:
                    if not self.app.closing.is_set():
                        log.exception("Agent 工作台: a line could not be handled")

        threading.Thread(target=run, name="openmate-workbench-line", daemon=True).start()

    def _lock_for(self, key: str) -> threading.Lock:
        with self._mu:
            lk = self._topic_locks.get(key)
            if lk is None:
                lk = self._topic_locks[key] = threading.Lock()
            return lk

    def _still(self, epoch: Optional[int]) -> bool:
        """Right before the hub is asked to act on a line: it is still the account's that heard it (another account's
        sign-in since: nothing of the one before is done)."""
        if self.app.owns(epoch):
            return True
        log.info("Agent 工作台: a line of the account signed in before was not acted on")
        return False

    def _hint(self, chat: str, row: dict, text: str, epoch: Optional[int]) -> None:
        self._note(chat, row, "workbench:hint:%s:%s" % (chat, row["id"]), text, epoch)

    # ---------------------------------------------------------------- handing a line to its Agent

    def _forward(self, chat: str, row: dict, topic: dict, text: str, epoch: Optional[int]) -> None:
        app, store, hub = self.app, self.app.store, self.app.hub
        mid, sid = topic["machine_id"], topic["session_id"]
        after = app.agent._latest_seq(mid, sid) if app.agent is not None else 0
        cmid = "openmate-wb-" + hashlib.sha256(("%s:%s" % (chat, row["id"])).encode("utf-8")).hexdigest()[:24]
        with app.owned(epoch) as ok:
            if not ok or not store.wb_turn_put({"chat_id": chat, "id": row["id"], "root_id": topic["root_id"],
                                                "machine_id": mid, "session_id": sid, "state": "waiting",
                                                "data": {"text": text, "seq": after, "cmid": cmid}}):
                return  # another account's by now, or taken already (delivered again)
        agent = app.agent
        ack = agent.ack if agent is not None else ""
        self._react(chat, row["id"], ack, epoch=epoch)
        deadline = time.time() + app.timing.agent_hub_wait
        while True:
            if not self._still(epoch):
                store.wb_turn_set(chat, row["id"], "gone")
                return
            try:
                hub.send_message(mid, sid, text, cmid)
                break
            except HubError as e:
                if e.code == "peer_held":
                    break  # in, held at its computer till something there is answered
                refused = not e.unsent and not e.unreachable and 400 <= e.status < 500 and e.status not in (408, 429)
                if refused or time.time() >= deadline:
                    store.wb_turn_set(chat, row["id"], "failed")
                    self._react(chat, row["id"], agent.fail_reaction if agent is not None else "", off=ack, epoch=epoch)
                    why = e.message or "hub 拒绝了"
                    if not refused and not e.unsent:
                        why += "（可能已经发到了，请在 Persona 里看一下）"
                    self._note(chat, row, "workbench:fail:%s:%s" % (chat, row["id"]), FAIL_NOTE % why, epoch)
                    return
                # the same client_msg_id again: the hub takes each once
                if self._stop.wait(min(app.timing.agent_hub_probe, max(0.0, deadline - time.time()))):
                    return
        with app.owned(epoch) as ok:
            if ok:
                cur = store.wb_topics(chat).get((mid, sid))
                if cur is not None:
                    data = dict(cur.get("data") or {}, last_cmd=one_line(text, 200))
                    store.wb_topic_put(dict(cur, data=data))
        log.info("Agent 工作台: a line was handed to its Agent")
        self._wake.set()

    def _follow_turns(self, epoch: int) -> None:
        for t in self.app.store.wb_turns_waiting():
            if self._stop.is_set() or not self.app.owns(epoch):
                return
            try:
                if t["state"] == "posting":
                    self._finish(t, epoch)  # its answer did not all go out (or a restart cut it off): again
                else:
                    self._follow(t, epoch)
            except HubError as e:
                log.info("Agent 工作台: an Agent's answer could not be read (%s)", e.code or e.status)

    def _follow(self, t: dict, epoch: int) -> None:
        app, store, hub = self.app, self.app.store, self.app.hub
        chat, mid, sid = t["chat_id"], t["machine_id"], t["session_id"]
        data = dict(t.get("data") or {})
        agent = app.agent
        if time.time() - float(t["at"]) > app.timing.agent_timeout:
            if store.wb_turn_set(chat, t["id"], "gone"):
                self._react(chat, t["id"], agent.fail_reaction if agent is not None else "",
                            off=agent.ack if agent is not None else "", epoch=epoch)
            return
        after = int(data.get("seq") or 0)
        items: List[dict] = []
        for _ in range(20):
            res = hub.items(mid, sid, after_seq=after) or {}
            page = [it for it in (res.get("items") or []) if isinstance(it, dict)]
            items += page
            if page:
                after = max(after, max(int(it.get("seq") or 0) for it in page))
            if not page or not res.get("more_after"):
                break
        ours, last = bool(data.get("ours")), data.get("last")
        ended = interrupted = False
        for it in items:
            if not ours:
                if it.get("client_msg_id") == data.get("cmid") or (
                        it.get("role") == "user" and str(it.get("text") or "").strip() == data.get("text")):
                    ours = True
                continue
            kind, role = it.get("kind") or "", it.get("role") or ""
            if role == "assistant" and kind == "text" and str(it.get("text") or "").strip():
                last = {"id": it.get("id") or "", "text": it.get("text") or "", "full": int(it.get("full_size") or 0)}
            elif kind == "turn_duration" or it.get("turn_duration"):
                ended = True
            elif kind == "notice" and _interrupted(str(it.get("text") or "")):
                interrupted = True
        if items:
            data.update(seq=after, ours=ours, last=last, quiet=time.time())
            with app.owned(epoch) as ok:
                if not ok or not store.wb_turn_set(chat, t["id"], "waiting", data):
                    return
        elif ours and last and time.time() - float(data.get("quiet") or t["at"]) >= app.timing.agent_settle:
            try:
                srow = hub.session_row(mid, sid) or {}
            except HubError:
                srow = {}
            ended = srow.get("status") in ("done", "idle") or srow.get("state") in ("unread", "idle")
        if not (ended or interrupted):
            return
        data.update(interrupted=interrupted and not last)
        if not store.wb_turn_set(chat, t["id"], "posting", data):
            return  # claimed once: its answer goes out once (each piece once more by the send journal)
        self._finish(dict(t, state="posting", data=data), epoch)

    def _finish(self, t: dict, epoch: int) -> None:
        """A turn ended: its answer into the topic (the pieces not yet out; each goes once by the send journal), then
        the done mark. One that did not all go out is tried again the next rounds, POST_TRIES at most."""
        store, agent, chat = self.app.store, self.app.agent, t["chat_id"]
        data = dict(t.get("data") or {})
        row = {"id": t["id"], "root_id": t["root_id"]}
        if data.get("interrupted"):
            self._note(chat, row, "workbench:stopped:%s:%s" % (chat, t["id"]), "这一轮被停下了。", epoch)
            whole = True
        else:
            whole = self._post_answer(chat, t, data.get("last"), epoch)
        if not whole:
            tries = int(data.get("post_tries") or 0) + 1
            if tries < POST_TRIES:
                store.wb_turn_data(chat, t["id"], dict(data, post_tries=tries))
                return
            store.wb_turn_state(chat, t["id"], "failed")
            self._react(chat, t["id"], agent.fail_reaction if agent is not None else "",
                        off=agent.ack if agent is not None else "", epoch=epoch)
            return
        store.wb_turn_state(chat, t["id"], "posted")
        self._react(chat, t["id"], agent.done_reaction if agent is not None else "",
                    off=agent.ack if agent is not None else "", epoch=epoch)

    def _post_answer(self, chat: str, t: dict, last: Optional[dict], epoch: int) -> bool:
        app, hub = self.app, self.app.hub
        mid, sid = t["machine_id"], t["session_id"]
        text = str((last or {}).get("text") or "")
        if last and int(last.get("full") or 0) > len(text) and last.get("id"):
            try:
                text = str((hub.item_full(mid, sid, last["id"]) or {}).get("text") or text)
            except HubError:
                pass
        if not text.strip():
            text = "（这一轮没有文字回复）"
        model = effort = kind = ""
        for s in self._sessions:
            if s.get("machine_id") == mid and s.get("session_id") == sid:
                model, effort, kind = str(s.get("model") or ""), str(s.get("effort") or ""), str(s.get("agent") or "")
        agent = app.agent
        margin_chars, margin_bytes = 300, 900  # the AI mark and the piece number go on top of a piece
        pieces = split_reply(agent._clean_answer(text, None, (model, effort)) if agent is not None else text,
                             REPLY_CHARS - margin_chars, REPLY_BYTES - margin_bytes)
        if len(pieces) > REPLY_PIECES_MOST:
            rest = sum(len(p) for p in pieces[REPLY_PIECES_MOST - 1:])
            pieces = pieces[:REPLY_PIECES_MOST - 1] + ["……后面还有约 %d 字，请在 Persona App 里看全文。" % rest]
        n = len(pieces)
        for i, piece in enumerate(pieces):
            body = piece + ("\n\n（%d/%d）" % (i + 1, n) if n > 1 else "")
            if agent is not None:
                body = agent.with_suffix(body, {"agent": kind}, (model, effort))
            try:
                self._deliver(chat, "workbench:answer:%s:%s:%d" % (chat, t["id"], i), body, reply_to=t["root_id"],
                              root=t["root_id"], rich=True, summary="Agent 工作台把 Agent 的回复以你的身份发到",
                              epoch=epoch, session=(mid, sid))
            except RPCError as e:
                log.info("Agent 工作台: a piece of an answer was not sent (%s)", e.code or "error")
                return False
        return True

    # ---------------------------------------------------------------- questions

    def _post_asks(self, chat: str, waiting: List[dict], epoch: int) -> None:
        store = self.app.store
        topics = store.wb_topics(chat)
        for ix in waiting:
            if self._stop.is_set() or not self.app.owns(epoch):
                return
            key = (str(ix.get("machine_id") or ""), str(ix.get("session_id") or ""))
            topic = topics.get(key)
            iid = str(ix.get("id") or "")
            if topic is None or not topic.get("root_id") or not iid or store.wb_ask(chat, iid) is not None:
                continue  # its topic opens first (the next round puts it there)
            text, data = ask_view(ix)
            data.update(raised=str(ix.get("created_at") or ""), machine_id=key[0], session_id=key[1])
            try:
                res = self._deliver(chat, "workbench:ask:%s:%s" % (chat, iid), text, reply_to=topic["root_id"],
                                    root=topic["root_id"], rich=True, epoch=epoch, session=key,
                                    summary="Agent 工作台把 Agent 等你确认的问题以你的身份发到")
            except RPCError as e:
                log.info("Agent 工作台: a question was not put in its topic (%s)", e.code or "error")
                continue
            with self.app.owned(epoch) as ok:
                if ok:
                    store.wb_ask_put(chat, iid, topic["root_id"], str(res.get("message_ref") or ""), data)

    def _end_asks(self, chat: str, waiting: List[dict], epoch: int) -> None:
        """A question no longer waiting, that its history says ended for good, and not answered here: taken back."""
        store = self.app.store
        now_waiting = {str(i.get("id") or "") for i in waiting}
        open_ = store.wb_asks_open(chat)
        wanted = set()
        for h in self._history.values():
            h["failed"] = False  # read again (from where it stopped) this round
        for a in open_:
            if a["ix"] in now_waiting:
                continue
            d = a.get("data") or {}
            view = {"ix": a["ix"], "machine_id": d.get("machine_id") or "", "session_id": d.get("session_id") or "",
                    "raised": d.get("raised") or "", "at": a["at"]}
            wanted.add((view["machine_id"], view["session_id"], view["raised"] or rfc3339(float(a["at"]) - 86400)))
            if not ended_for_good(self.app.hub, view, self._history):
                continue
            if not self.app.owns(epoch) or not store.wb_ask_end(chat, a["ix"], "recalling"):
                continue  # another account's by now, or answered here meanwhile: never taken back twice
            if not self.app.owns(epoch):
                store.wb_ask_state(chat, a["ix"], "open")
                continue
            how = take_back(self.app, chat, a["message_id"], epoch, "Agent 工作台: a question") \
                if a.get("message_id") else "ended"
            tries = int(d.get("tries") or 0) + 1
            if how == "failed" and tries < TAKE_BACK_TRIES:
                store.wb_ask_reopen(chat, a["ix"], dict(d, tries=tries))  # the service away: again next round
                continue
            store.wb_ask_state(chat, a["ix"], how)
            log.info("Agent 工作台: a question answered elsewhere (%s)", how)
        for k in [k for k in self._history if k not in wanted]:
            del self._history[k]

    def _answer(self, chat: str, row: dict, topic: dict, text: str, epoch: Optional[int]) -> None:
        app, store, hub = self.app, self.app.store, self.app.hub
        asks = store.wb_asks_open(chat, topic["root_id"])
        if not asks:
            return self._forward(chat, row, topic, text, epoch)
        parent = str(row.get("parent_id") or "")
        quoted = [x for x in asks if parent and x.get("message_id") == parent]
        a = quoted[0] if quoted else asks[0]  # the one the reply quotes, else the newest one waiting in this topic
        data = a.get("data") or {}
        ans = parse_answer(text, data)
        key = "workbench:answer-note:%s:%s" % (chat, row["id"])
        if ans is None:
            how = data.get("how")
            if how == "app":
                words = "这个话题里有一个要在 Persona App 里处理的问题，这句没有发给 Agent；处理完再发。"
            else:
                words = "这个话题里有一个等你确认的问题，请按上面说的回复；这句没有发给 Agent。"
            self._note(chat, row, key, words, epoch)
            return
        try:
            pending = {str(i.get("id") or ""): i for i in hub.pending_interactions()}
        except HubError as e:
            self._note(chat, row, key, "现在读不到 Persona 里等你确认的问题（%s），请稍后再回复。" % (e.message or e.code), epoch)
            return
        ix = pending.get(a["ix"])
        if ix is None:
            store.wb_ask_end(chat, a["ix"], "ended")
            self._note(chat, row, key, "这个问题已经结束了（在别处答了、撤了或者过期了），这句没有发出。", epoch)
            return
        cid = "openmate-wb-" + hashlib.sha256(("%s:%s" % (chat, row["id"])).encode("utf-8")).hexdigest()[:24]
        if not self._still(epoch):
            return
        try:
            if "choose" in ans:
                _, now_data = ask_view(ix)
                if now_data.get("how") != "choose" or now_data.get("labels") != data.get("labels") or \
                        now_data.get("question") != data.get("question"):
                    self._note(chat, row, key, "这个问题刚刚变了，这句没有发出；请看新的问题再回复。", epoch)
                    return
                picks = ans["choose"]
                rev = ask_rev(str(data.get("question") or ""), list(data.get("labels") or []), bool(data.get("multi")))
                try:
                    if len(picks) == 1:
                        hub.choose(a["ix"], rev, option=picks[0], client_id=cid)
                    else:
                        hub.choose(a["ix"], rev, options=picks, client_id=cid)
                except HubError as e:
                    if e.status == 409 and e.code == "ask_changed":
                        # the question, as read just now, is the one shown: answered by its labels instead
                        labels = list(data.get("labels") or [])
                        hub.resolve(a["ix"], {"answers": {str(data.get("question") or ""):
                                                          ", ".join(labels[i] for i in picks)}})
                    else:
                        raise
            else:
                hub.resolve(a["ix"], ans["resolve"])
        except HubError as e:
            if e.status in (409, 410) or e.code in ("not_pending",):
                store.wb_ask_end(chat, a["ix"], "ended")
                self._note(chat, row, key, "这个问题已经结束了（在别处答了、撤了或者过期了），这句没有发出。", epoch)
            elif e.status == 400 and e.code == "not_choosable":
                self._note(chat, row, key, "这个问题 Persona 要求在 App 里看过再答，这句没有发出。", epoch)
            elif e.status == 403:
                self._note(chat, row, key, "Persona 不让扩展替你做这个决定（%s），请在 Persona App 里处理。" % (e.message or "无权限"),
                           epoch)
            else:
                self._note(chat, row, key, "没能作答：%s" % (e.message or e.code or "hub 出错了"), epoch)
            return
        with app.owned(epoch) as ok:
            if ok:
                store.wb_ask_end(chat, a["ix"], "answered")
        agent = app.agent
        self._react(chat, row["id"], agent.done_reaction if agent is not None else "", epoch=epoch)
        if a.get("message_id"):
            body = "✅ 已作答：" + answer_words(ans, data)
            self._edit(chat, a["message_id"], body, "Agent 工作台把问题标成已作答", epoch if epoch is not None else
                       app.account_epoch())
        log.info("Agent 工作台: a question was answered in its topic (%s)", data.get("how"))

    # ---------------------------------------------------------------- commands

    def _command(self, chat: str, row: dict, topic: Optional[dict], text: str, epoch: Optional[int]) -> None:
        name, _, arg = text.partition(" ")
        what = COMMANDS.get(name.lower(), "stop" if text.lower() in STOP_WORDS else "")
        key = "workbench:cmd:%s:%s" % (chat, row["id"])
        root = row.get("root_id") or row.get("id") or ""
        if what == "help":
            words, rich = HELP, False
        elif what == "ls":
            words, rich = self._ls(), False
        elif what == "tail" and topic is not None:
            words, rich = self._tail(topic, arg), True
        elif what == "stop" and topic is not None:
            if not self._still(epoch):
                return
            try:
                self.app.hub.interrupt(topic["machine_id"], topic["session_id"])
                words = "已经让它停下这一轮。"
            except HubError as e:
                words = "没能让它停下：%s" % (e.message or e.code)
            rich = False
        else:
            return
        try:
            self._deliver(chat, key, words, reply_to=row["id"], root=root, rich=rich, epoch=epoch,
                          summary="Agent 工作台回答了一条指令，以你的身份发到")
        except RPCError as e:
            log.info("Agent 工作台: a command's answer was not sent (%s)", e.code or "error")

    def _fresh_sessions(self) -> List[dict]:
        with self._mu:
            fresh = time.time() - self._sessions_at < self.app.timing.workbench_poll * 2
            sessions = list(self._sessions)
        if fresh:
            return sessions
        try:
            sessions = self.app.hub.agent_sessions()
        except HubError:
            return sessions
        with self._mu:
            self._sessions, self._sessions_at = sessions, time.time()
        return sessions

    def _ls(self) -> str:
        now = time.time()
        start = day_start(self.app.tz, now)
        sessions = self._fresh_sessions()
        if not sessions and not self._sessions_at:
            return "现在读不到 Agent 列表，请稍后再试。"
        order = {"needs": 0, "stuck": 1, "working": 2, "idle": 3, "ended": 4}
        rows = []
        counts: Dict[str, int] = {}
        for s in sessions:
            st = state_of(s, now, start)
            counts[st] = counts.get(st, 0) + 1
            if st in ("needs", "stuck", "working") or last_moved(s) >= start:
                rows.append((order[st], -last_moved(s), st, s))
        rows.sort(key=lambda r: (r[0], r[1]))
        head = "Agent 工作台：等你确认 %d · 执行中 %d · 待命 %d" % (
            counts.get("needs", 0), counts.get("working", 0) + counts.get("stuck", 0), counts.get("idle", 0))
        lines = [head]
        for _, _, st, s in rows[:LS_MOST]:
            snap = self._snap(s)
            bits = [b for b in (snap["project"], snap["branch"], snap["machine"],
                                local_stamp(snap["moved"], self.app.tz) if snap["moved"] else "") if b]
            lines.append("%s %s — %s" % (STATES[st][0], snap["title"], " · ".join(bits)))
        if len(rows) > LS_MOST:
            lines.append("还有 %d 个没列出" % (len(rows) - LS_MOST))
        if len(lines) == 1:
            lines.append("今天还没有 Agent 做过事。")
        return "\n".join(lines)

    def _tail(self, topic: dict, arg: str) -> str:
        try:
            n = int(arg.strip()) if arg.strip() else TAIL_LINES
        except ValueError:
            n = TAIL_LINES
        n = max(1, min(TAIL_MOST, n))
        mid, sid = topic["machine_id"], topic["session_id"]
        why = ""
        try:
            got = self.app.hub.screen(mid, sid, n)
            screen = str(got.get("text") or "").rstrip()
            if screen.strip():
                lines = screen.split("\n")[-n:]
                body = "\n".join(lines)
                while len(body) > TAIL_CHARS and "\n" in body:
                    body = body.split("\n", 1)[1]
                return "终端最后 %d 行（%s）：\n```\n%s\n```" % (len(body.split("\n")), local_stamp(time.time(), self.app.tz),
                                                       body.replace("```", "ˋˋˋ"))
            why = "终端是空的"
        except HubError as e:
            why = e.message or e.code or "hub 出错了"
        # no screen (an Agent with no terminal, a hub that keeps it from extensions): its last items
        try:
            res = self.app.hub.items(mid, sid) or {}
        except HubError as e:
            return "读不到终端画面（%s），也读不到它最近的记录（%s）。" % (why, e.message or e.code)
        lines = []
        for it in (res.get("items") or [])[-8:]:
            if not isinstance(it, dict):
                continue
            t = one_line(str(it.get("text") or ""), 200)
            if not t:
                continue
            who = {"user": "你", "assistant": "Agent"}.get(str(it.get("role") or ""), str(it.get("kind") or "记录"))
            lines.append("%s：%s" % (who, t))
        return "读不到终端画面（%s），这是它最近的记录：\n%s" % (why, "\n".join(lines) or "（没有记录）")
