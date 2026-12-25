"""The hub's HTTP API, with the scoped token the hub gives the extension (initialize hub.url / hub.token, or the
environment's PERSONA_HUB_URL / PERSONA_HUB_TOKEN). Only the routes /agent needs, each under the scope the manifest
asks for (docs/extensions/extensions.md "Hub API: scopes"):

    assistant.ask   POST /api/v1/assistant/conversations, POST …/conversations/{id}/stop,
                    GET  /api/v1/assistant/reporters (a reporting conversation stopped at the hub)
    agents.control  POST /api/v1/sessions/{mid}/{sid}/messages (a conversation's, or a task's Agent's), …/interrupt,
                    …/unread-promote (a conversation this extension opened, marked unread again: {"promoted": true})
    agents.read     GET  /api/v1/sessions/{mid}/{sid}/items, …/items/{item}/full,
                    GET  /api/v1/sessions?machine_id=&session_id= (the session's status),
                    GET  /api/v1/sessions?state=working&include_hidden=1 (placement: how many sessions each computer
                    has working),
                    GET  /api/v1/interactions, …/interactions/history (the questions waiting now, and how one
                    ended: the 渠道 takes back one answered elsewhere)
    machines.read   GET  /api/v1/machines, …/machines/{id}/metrics (placement: which computers, and how loaded)
    kb.read         GET  /api/v1/kb/chats/{id}/context
    inbox.read      GET  /api/v1/inbox (the 今天 page)
    todos.read      GET  /api/v1/todos (the 今天 page; /agent: the open task its conversation handed out)
    style.read      (over stdio, not here: style.resolve, the tone card a reply is written with; tone.py)
    notify          POST /api/v1/notify (linkwatch.py: the live link down a long time, and back; the hub's push
                    grading may hold it for the user's digest: {"sent": false, "held": true})
    (none)          GET  /api/v1/health, the hub's one route without authentication: is the hub reachable now?

The manager relays these to the hub. While its bus connection is down it answers 503 manager_offline (nothing was sent);
when the request to the hub breaks it answers 502 hub_unreachable, and the hub may or may not have got it.
"""

from __future__ import annotations

import http.client
import re
import json
import socket
import time
import urllib.error
import urllib.parse
import urllib.request
from datetime import datetime, timezone
from email.utils import parsedate_to_datetime
from typing import Any, Dict, List, Optional

_LOOPBACK = {"127.0.0.1", "localhost", "::1", "[::1]"}


# Codes for failures on this side of the relay (status 0): the connection was refused, so nothing was sent; or it
# broke or timed out after it was made, so the request may have arrived.
NOT_CONNECTED = "not_connected"
NETWORK = "network"

UNSENT = ("manager_offline", "assistant_offline", NOT_CONNECTED)  # assistant_offline: nothing reached it
UNREACHABLE = UNSENT + ("hub_unreachable", NETWORK)  # the hub itself was not reached
# The hub's answers for a call to a machine that broke or timed out on the way (apierr.Call): it may have run.
MACHINE_UNSURE = ("node_unreachable", "timeout")


def hub_time(v: Any) -> float:
    """A hub time (RFC 3339, Go's zero time for none) as a timestamp; 0 when none."""
    s = str(v or "").strip()
    if not s or s.startswith("0001-"):
        return 0.0
    # Go writes 0–9 fraction digits (".49", ".123456789"); Python before 3.11 takes only 3 or 6
    s = re.sub(r"\.(\d+)", lambda m: "." + (m.group(1) + "000000")[:6], s.replace("Z", "+00:00"), count=1)
    try:
        return datetime.fromisoformat(s).timestamp()
    except ValueError:
        return 0.0


def session_busy(row: dict) -> bool:
    return row.get("status") == "working" or (row.get("state") == "working" and not row.get("background_working"))


def _date_wait(v, now: Optional[float] = None) -> float:
    """Retry-After given as an HTTP date: the seconds from now until then; 0 when it is not one or already past."""
    try:
        when = parsedate_to_datetime(str(v or ""))
        if when.tzinfo is None:
            when = when.replace(tzinfo=timezone.utc)
        return max(0.0, when.timestamp() - (time.time() if now is None else now))
    except (TypeError, ValueError, OverflowError):
        return 0.0


class HubError(Exception):
    def __init__(self, status: int, message: str, code: str = "", retryable: Optional[bool] = None,
                 delivered: str = "", token_refused: bool = False, reason: str = "",
                 data: Optional[dict] = None, retry_after: float = 0.0, timed_out: bool = False):
        super().__init__(message)
        self.data = data if isinstance(data, dict) else {}  # the answer's own fields (machine_name, launcher, model …)
        self.retry_after = retry_after  # the answer's Retry-After in seconds, 0 when it gave none
        self.status = status
        self.message = message
        self.code = code
        self.retryable = retryable  # the hub's "retryable" and "delivered" ("none": nothing ran), when it said them
        self.delivered = delivered
        self.token_refused = token_refused
        self.reason = reason
        # no answer in the time it was given (the client's timeout, or the caller's own time gone before it asked):
        # nothing the hub said, unlike a refusal, a cut-off answer, an error status or an answer that does not parse
        self.timed_out = timed_out

    @property
    def unreachable(self) -> bool:
        """The hub could not be reached (a network failure, not the hub's answer)."""
        return self.code in UNREACHABLE

    @property
    def unsent(self) -> bool:
        """Nothing ran: it never reached the hub, or the hub says nothing ran and it may be tried again (the machine
        is offline). Sending it again cannot do it twice."""
        return self.code in UNSENT or (self.delivered == "none" and self.retryable is True)

    @property
    def transient(self) -> bool:
        """A network failure on the way (to the hub, or from the hub to the machine): it may work a little later.
        Unless unsent, it may also have run."""
        return self.unsent or self.unreachable or (self.code in MACHINE_UNSURE and self.status >= 500)

    @property
    def send_uncertain(self) -> bool:
        """The send may already be in the session or held by its manager."""
        if self.token_refused or self.unsent or self.delivered == "none":
            return False
        return (self.delivered == "unknown" or self.status in (0, 408, 502, 504)
                or self.code in ("internal", "timeout", "unknown") or self.transient)


class HubAPI:
    def __init__(self, base_url: str, token: str, timeout: float = 30.0):
        self.base = (base_url or "").rstrip("/")
        self.token = token or ""
        self.timeout = timeout
        host = urllib.parse.urlsplit(self.base).hostname or ""
        handlers = []
        if host in _LOOPBACK:  # the hub on this machine: never through a proxy
            handlers.append(urllib.request.ProxyHandler({}))
        self._opener = urllib.request.build_opener(*handlers)
        self.answered_at = 0.0  # when the hub last answered a request with a result (the wall clock: it goes on asleep)
        self.home = ""  # the assistant's computer as the hub last said (placement asks again behind the start it is for)

    @property
    def available(self) -> bool:
        return bool(self.base and self.token)

    def request(self, method: str, path: str, body: Optional[dict] = None, query: Optional[Dict[str, Any]] = None,
                timeout: Optional[float] = None, op_id: str = "") -> Any:
        try:
            return self._request(method, path, body, query, timeout, op_id)
        except HubError as e:
            if not 400 <= e.status < 500:
                self.answered_at = 0.0  # it is not all well with it: asked whether it is there before the next start
            raise

    def _request(self, method: str, path: str, body: Optional[dict], query: Optional[Dict[str, Any]],
                 timeout: Optional[float], op_id: str) -> Any:
        if not self.available:
            raise HubError(0, "没有 Persona hub 的地址或令牌")
        url = self.base + path
        if query:
            url += "?" + urllib.parse.urlencode({k: v for k, v in query.items() if v is not None})
        data = None
        # the hub words its errors in the request's language; they are shown in the chat
        headers = {"Authorization": "Bearer " + self.token, "Accept": "application/json", "Accept-Language": "zh-CN"}
        if body is not None:
            data = json.dumps(body, ensure_ascii=False).encode("utf-8")
            headers["Content-Type"] = "application/json"
        if op_id:
            headers["X-Persona-Op-Id"] = op_id  # one operation however often it is sent (docs: "Operation receipts")
        req = urllib.request.Request(url, data=data, method=method, headers=headers)
        try:
            with self._opener.open(req, timeout=timeout or self.timeout) as resp:
                raw = resp.read()
        except urllib.error.HTTPError as e:
            token_refused = e.code == 401 and e.headers.get("X-Persona-Auth-Refused") == "token"
            raw = b""
            cut = False
            try:
                raw = e.read()
            except Exception:
                cut = True  # the answer broke off: what it said is not known
            finally:
                e.close()
            if cut:
                raise HubError(e.code, "和 Persona hub 的连接中途断了（HTTP %d）" % e.code, NETWORK,
                               token_refused=token_refused)
            message, code, retryable, delivered, reason = "", "", None, "", ""
            body: dict = {}
            try:
                after = max(0.0, float(e.headers.get("Retry-After") or 0))
            except (TypeError, ValueError):
                after = _date_wait(e.headers.get("Retry-After"))
            try:
                doc = json.loads(raw or b"{}")
                if isinstance(doc, dict):
                    body = doc
                    message = str(doc.get("error") or doc.get("message") or "")
                    code = str(doc.get("code") or "")
                    reason = str(doc.get("reason") or "")
                    if isinstance(doc.get("retryable"), bool):
                        retryable = doc["retryable"]
                    delivered = str(doc.get("delivered") or "")
                    if not code and str(doc.get("state") or "") in ("pending", "unknown"):
                        code = str(doc["state"])  # a receipt the hub could not settle (503 state unknown)
            except ValueError:
                pass
            raise HubError(e.code, message or ("hub 回答 HTTP %d" % e.code), code, retryable, delivered, token_refused, reason,
                           data=body, retry_after=after)
        except http.client.HTTPException as e:  # cut off mid-answer (IncompleteRead, a bad status line): it may have run
            raise HubError(0, "和 Persona hub 的连接中途断了（%s）" % type(e).__name__, NETWORK)
        except (urllib.error.URLError, OSError) as e:
            cause = getattr(e, "reason", e) if isinstance(e, urllib.error.URLError) else e
            refused = isinstance(cause, (ConnectionRefusedError, socket.gaierror))  # not connected: nothing was sent
            raise HubError(0, "连不上 Persona hub（%s）" % type(cause).__name__, NOT_CONNECTED if refused else NETWORK,
                           timed_out=isinstance(cause, (socket.timeout, TimeoutError)))
        self.answered_at = time.time()
        if not raw:
            return {}
        try:
            return json.loads(raw)
        except ValueError:
            raise HubError(0, "hub 的回答不是 JSON", NETWORK)

    # ---- the routes ----

    def health(self, timeout: float = 10.0) -> None:
        """Raises HubError unless the hub answers now."""
        self.request("GET", "/api/v1/health", timeout=timeout)

    def capabilities(self) -> dict:
        """What the assistant offers ({"guest_conversations": true}); {} from a hub that doesn't say (404)."""
        try:
            return self.request("GET", "/api/v1/assistant/capabilities", timeout=15) or {}
        except HubError as e:
            if e.status == 404:
                return {}
            raise

    def start_conversation(self, prompt: str, purpose: Optional[str], report_tasks: bool, machine_id: str = "", launcher: str = "",
                           guest_tools: Optional[List[str]] = None, op_id: str = "",
                           images: Optional[List[dict]] = None, timeout: float = 120, *, model: str = "", effort: str = "") -> dict:
        """A conversation; with guest_tools a guest one (docs/assistant/assistant.md "Guest conversations"): it answers
        someone else for the user, with none of the assistant's powers but these connector tools. With op_id the hub
        starts it once however often it is asked (assistant_start_ops): the same op_id and body get the first answer.
        HubError code "pending": that start is still under way (ask again); "unknown": nobody can tell whether it
        started (never ask again on your own)."""
        body: Dict[str, Any] = {"prompt": prompt}
        if purpose is not None:
            body["purpose"] = purpose
        body["report_tasks"] = bool(report_tasks)
        if images:  # [{mime, data (base64)}]: pictures with the first message (only when some)
            body["images"] = list(images)
        if guest_tools:
            body["guest"] = {"tools": list(guest_tools)}
        if machine_id:
            body["machine_id"] = machine_id
        if launcher:
            body["launcher"] = launcher
        if model:
            body["model"] = model
        if effort:
            body["effort"] = effort
        out = self.request("POST", "/api/v1/assistant/conversations", body, timeout=timeout, op_id=op_id)
        state = str((out or {}).get("state") or "") if isinstance(out, dict) else ""
        if state in ("pending", "unknown") and not (out or {}).get("session"):
            raise HubError(202, "hub 还在处理这次启动" if state == "pending" else "hub 不确定这次有没有启动", state)
        sess = (out or {}).get("session") or {}
        if not sess.get("session_id"):
            raise HubError(0, "hub 没有给出会话 id", NETWORK)
        return sess

    def assistant_probe(self, timeout: float) -> None:
        self.request("GET", "/api/v1/assistant", timeout=timeout)

    def start_candidates(self, timeout: float) -> dict:
        doc = self.request("GET", "/api/v1/sessions", query={"include_hidden": 1, "limit": 200}, timeout=timeout)
        if not isinstance(doc, dict) or not isinstance(doc.get("sessions"), list):
            raise HubError(0, "hub 的会话列表不是列表")
        return doc

    def assistant_machine(self, timeout: float = 10.0) -> str:
        """The computer the assistant runs on (assistant.ask): where a conversation started without a machine goes."""
        doc = self.request("GET", "/api/v1/assistant", timeout=timeout)
        a = (doc.get("assistant") if isinstance(doc, dict) and isinstance(doc.get("assistant"), dict) else doc) or {}
        self.home = str(a.get("machine_id") or "") if isinstance(a, dict) else ""
        return self.home

    def machines(self, timeout: float = 10.0) -> List[dict]:
        """The user's computers (machines.read), in their configured order."""
        doc = self.request("GET", "/api/v1/machines", timeout=timeout)
        items = doc.get("machines") if isinstance(doc, dict) else None
        return [m for m in items if isinstance(m, dict) and m.get("id")] if isinstance(items, list) else []

    def machine_metrics(self, machine_id: str, timeout: float = 10.0) -> dict:
        """One computer's readings (machines.read): {system: {cores, …}, latest: {t, load, mem_used, mem_total, …}};
        the hub leaves `latest` out when no sample arrived in the last 30 seconds."""
        doc = self.request("GET", "/api/v1/machines/%s/metrics" % _seg(machine_id), query={"range": "1h"}, timeout=timeout)
        m = doc.get("metrics") if isinstance(doc, dict) else None
        return m if isinstance(m, dict) else {}

    def working_sessions(self, timeout: float = 10.0) -> Dict[str, int]:
        """machine id → how many of its sessions are working a turn right now (agents.read), hidden ones included; a
        computer with none is absent. The hub's working list also holds sessions done but not yet seen: only status
        working counts. One page (the hub's most, 200): a list longer than that raises, as a count read only in part
        could come out low."""
        doc = self.request("GET", "/api/v1/sessions", query={"state": "working", "include_hidden": 1, "limit": 200},
                           timeout=timeout)
        items = doc.get("sessions") if isinstance(doc, dict) else None
        if not isinstance(items, list):
            raise HubError(0, "hub 的会话列表不是列表")
        if doc.get("has_more"):
            raise HubError(0, "在干活的会话一页列不完")
        out: Dict[str, int] = {}
        for s in items:
            if isinstance(s, dict) and s.get("status") == "working" and s.get("machine_id"):
                mid = str(s["machine_id"])
                out[mid] = out.get(mid, 0) + 1
        return out

    def send_message(self, machine_id: str, session_id: str, text: str, client_msg_id: str = "",
                     images: Optional[List[dict]] = None, timeout: float = 120) -> dict:
        body: Dict[str, Any] = {"text": text}
        if images:  # [{mime, data (base64)}]: pictures with it (only when some)
            body["images"] = list(images)
        if client_msg_id:
            body["client_msg_id"] = client_msg_id
        return self.request("POST", "/api/v1/sessions/%s/%s/messages" % (_seg(machine_id), _seg(session_id)),
                            body, timeout=timeout)

    def items(self, machine_id: str, session_id: str, after_seq: Optional[int] = None, *,
              timeout: Optional[float] = None, lazy_images: bool = False) -> dict:
        query = {"after_seq": after_seq} if after_seq is not None else {"turns": 1}
        if lazy_images:
            query["lazy_images"] = 1
        return self.request("GET", "/api/v1/sessions/%s/%s/items" % (_seg(machine_id), _seg(session_id)),
                            query=query, timeout=timeout)

    def item_full(self, machine_id: str, session_id: str, item_id: str) -> dict:
        return self.request("GET", "/api/v1/sessions/%s/%s/items/%s/full" % (_seg(machine_id), _seg(session_id), _seg(item_id)))

    def session_row(self, machine_id: str, session_id: str, *, timeout: float = 15,
                    include_archived: bool = False) -> Optional[dict]:
        """The session's row in the session list (status, state, updated_at), None when the list has no such row."""
        query = {"machine_id": machine_id, "session_id": session_id, "summary": 1, "limit": 1}
        if include_archived:
            query["include_archived"] = 1
        res = self.request("GET", "/api/v1/sessions", query=query, timeout=timeout) or {}
        for row in res.get("sessions") or []:
            if isinstance(row, dict) and row.get("session_id") == session_id:
                return row
        return None

    def todos(self) -> List[dict]:
        """Every to-do, as the hub lists them (`origin`: the conversation that handed it out; `done_at`; `agents`)."""
        res = self.request("GET", "/api/v1/todos", timeout=10) or {}  # optional: a slow answer asks the conversation
        return [t for t in (res.get("todos") or []) if isinstance(t, dict)] if isinstance(res, dict) else []

    def reporters(self, timeout: float = 15) -> List[dict]:
        doc = self.request("GET", "/api/v1/assistant/reporters", timeout=timeout)
        if not isinstance(doc, dict) or not isinstance(doc.get("reporters"), list):
            raise HubError(0, "hub 的汇报会话列表不是列表")
        return doc["reporters"]

    def reporter_state(self, session_id: str) -> str:
        """Whether the hub tells the conversation about the tasks it opened: "reporting"; "stopped" (its task notices
        are dropped until it is asked again); "absent" (not, or no more, a reporting conversation: they go to the main
        conversation); "unknown" from a hub without the list (404)."""
        try:
            rows = self.reporters()
        except HubError as e:
            if e.status == 404:
                return "unknown"
            raise
        for r in rows:
            if isinstance(r, dict) and r.get("session_id") == session_id:
                return "stopped" if r.get("stopped_at") else "reporting"
        return "absent"

    def stop_conversation(self, session_id: str) -> dict:
        return self.request("POST", "/api/v1/assistant/conversations/%s/stop" % _seg(session_id), {})

    def unread_promote(self, machine_id: str, session_id: str, timeout: float = 10) -> dict:
        """Mark a conversation this extension opened unread again in Persona (an extension may only promote, and only
        the sessions it opened: 403 otherwise)."""
        return self.request("POST", "/api/v1/sessions/%s/%s/unread-promote" % (_seg(machine_id), _seg(session_id)),
                            {"promoted": True}, timeout=timeout)

    def interrupt(self, machine_id: str, session_id: str) -> dict:
        return self.request("POST", "/api/v1/sessions/%s/%s/interrupt" % (_seg(machine_id), _seg(session_id)), {})

    def pending_interactions(self) -> List[dict]:
        """The questions and approvals waiting for an answer now (those the hub shows extensions), each with its id."""
        doc = self.request("GET", "/api/v1/interactions", timeout=15)
        items = doc.get("interactions") if isinstance(doc, dict) else None
        if not isinstance(items, list):
            raise HubError(0, "Persona hub 的待答列表看不懂", NETWORK)
        return [i for i in items if isinstance(i, dict) and i.get("id")]

    def interaction_history(self, machine_id: str, session_id: str, since: str, before: str = "", before_id: str = "",
                            limit: int = 200) -> tuple:
        """How a session's questions raised since then ended, the newest first, one page: ([{interaction: {id, …},
        status}, …], the next older page's (before, before_id), or ("", "") when this was the last)."""
        q = {"machine_id": machine_id, "session_id": session_id, "since": since, "limit": limit}
        if before:
            q.update(before=before, before_id=before_id)
        doc = self.request("GET", "/api/v1/interactions/history", query=q, timeout=15)
        items = doc.get("interactions") if isinstance(doc, dict) else None
        if not isinstance(items, list):
            raise HubError(0, "Persona hub 的问题记录看不懂", NETWORK)
        recs = [i for i in items if isinstance(i, dict) and isinstance(i.get("interaction"), dict)]
        return recs, (str(doc.get("next_before") or ""), str(doc.get("next_before_id") or ""))

    def kb_chat_context(self, kb_chat_id: str) -> Optional[dict]:
        try:
            return self.request("GET", "/api/v1/kb/chats/%s/context" % _seg(kb_chat_id), timeout=15)
        except HubError as e:
            if e.status == 404:
                return None
            raise


def _seg(s: str) -> str:
    return urllib.parse.quote(str(s), safe="")
