"""What /agent's routes (agent_routes) and model aliases (agent_models) may say besides where a request starts, and the
words for a start the hub refused. All of it is off until a setting line asks for it.

A line's options (words "key=value" after what the line always had):

    conv=global | chat | message   one Persona conversation for the command everywhere; one per Feishu chat; one per
                                   request (as without it)
    conv=scoped                    one going on in the chat with oneself, one per other private chat, one per topic
                                   (chat and root message) in a group; a private chat not surely the one with oneself
                                   keeps its own (larkx #2067)
    group=<name>                   commands with the same group share that conversation (conv=global or chat)
    ttl=<hours>                    conv=chat: the chat's conversation is left this long after its last request (72)
    reset=<flag>                   a request that starts with the flag (say --new) starts a new conversation
    fallback=<a>,<b>               other routes (their prefix) or model aliases to start on, in order, when this one
                                   cannot
    retries=<n>                    tries again on the same one after a failure that may pass (0)
    backoff=<min>-<max>            seconds between those tries, doubled each time, with jitter (1-30)
    cooldown=<seconds>             a candidate that failed is passed over this long, in memory (300)
    ack=<words>                    said under the request once it is taken (the rest of the line: write it last)

Names a refusal quotes from the hub's answer (a computer, a launcher, a model) go through plain_name: a bare name,
with no path, home directory, drive, host name, address, link, @ or Markdown in it.
"""

from __future__ import annotations

import random
import re
from typing import Dict, List, Optional, Tuple

from .hub import NOT_CONNECTED, HubError

CONV_MODES = {"global": "global", "chat": "chat", "message": "", "scoped": "scoped"}
CONV_WORDS = {"global": "全局共用一个对话", "chat": "每个会话一个对话", "": "每条新开对话",
              "scoped": "和自己的私聊一个对话、其他私聊每个会话一个、群里每个话题一个"}
TTL_HOURS = 72.0
RETRIES_MOST = 5
BACKOFF = (1.0, 30.0)
COOLDOWN = 300.0
ACK_MOST = 80
FALLBACKS_MOST = 5
_GROUP = re.compile(r"[A-Za-z0-9][A-Za-z0-9_-]{0,31}")
_RESET = re.compile(r"[^\s/@][^\s]{0,15}")
_ACK = re.compile(r"(?:^|\s)ack=")
POLICY_KEYS = ("fallback", "retries", "backoff", "cooldown")

# ---------------------------------------------------------------- names from the hub's answers

_LINK = re.compile(r"(?:[a-z][a-z0-9+.-]*://|www\.)\S+", re.IGNORECASE)
_IPV4 = re.compile(r"(?<![\w.])\d{1,3}(?:\.\d{1,3}){3}(?::\d+)?(?![\w.])")
_IPV6 = re.compile(r"(?<![\w:])(?:[0-9A-Fa-f]{0,4}:){2,7}[0-9A-Fa-f]{0,4}(?![\w:])")
# a host name: labels joined by dots, the last one letters only ("mbp.local", "host.example.com"); a model id's dots
# sit between digits ("gpt-6.2-sol"), which this leaves alone
# (labels may carry "_" and letters of any script: "dev_mac.local", "mac.本地")
_HOST = re.compile(r"(?<![\w.-])(?:\w(?:[\w-]*\w)?\.)+[^\W\d_]{2,}(?![\w.-])")
_MARKDOWN = re.compile(r"[`*_~#>|\[\](){}<>!\\]")


def plain_name(v, most: int = 40) -> str:
    """A value the hub's answer gave, as a bare name: links, addresses and host names go, a path keeps its last part
    only (no directory, home or drive), then @ and Markdown marks go; one line, at most `most` characters. "" when
    nothing is left."""
    s = str(v or "")
    s = " ".join(s.split())
    s = _LINK.sub(" ", s)
    words = []
    for w in s.split():
        if "/" in w or "\\" in w or w.startswith("~") or re.match(r"^[A-Za-z]:", w):
            w = re.split(r"[/\\]", w.rstrip("/\\"))[-1]  # a path: its last part
            w = "" if re.match(r"^(?:~|[A-Za-z]:)", w) else w
        words.append(w)
    s = " ".join(w for w in words if w)
    s = _IPV4.sub(" ", s)
    s = _IPV6.sub(" ", s)
    s = _HOST.sub(" ", s)
    s = _MARKDOWN.sub("", s.replace("@", " "))
    return " ".join(s.split())[:most].strip()


def plain_list(v, most: int = 6) -> List[str]:
    out: List[str] = []
    for x in (v if isinstance(v, (list, tuple)) else []):
        name = plain_name(x)
        if name and name not in out:
            out.append(name)
    return out[:most]


# ---------------------------------------------------------------- a start the hub refused

#: The refusals of a conversation start that Persona's protocol codes (409; 503 for terminal_not_ready): what each
#: means and what to do, in this extension's own words. {m}: the computer; {l}: the launcher; {model}: the model.
REFUSALS: Dict[str, str] = {
    "no_machine": "Persona 还没有可以干活的电脑。请先在 Persona 里添加并连接一台电脑，再重新发送。",
    "machine_pending": "{m}还没有确认是你的电脑。请先在 Persona 里确认这台电脑，再重新发送。",
    "machine_unhealthy": "{m}现在状态不正常，开不了新的会话。请在 Persona 里检查这台电脑，恢复后再重新发送。",
    "node_outdated": "{m}上的 Persona 版本太旧。请先升级这台电脑上的 Persona，再重新发送。",
    "claude_missing": "{m}上还没有装 Claude Code，或者启动器找不到它。请先在这台电脑上装好，再重新发送。",
    "not_logged_in": "{m}上的 Claude Code 还没有登录。请在这台电脑上登录，或在 Persona 里配置模型密钥，再重新发送。",
    "claude_not_logged_in": "{m}上的 Claude Code 还没有登录。请在这台电脑上登录，或在 Persona 里配置模型密钥，再重新发送。",
    "codex_not_logged_in": "{m}上的 Codex 还没有登录。请在这台电脑上登录 Codex，再重新发送。",
    "codex_invalid_config_model": "{m}上 Codex 配置的模型{model}用不了{suggest}。请改好这台电脑上的 Codex 配置，再重新发送。",
    "launcher_incompatible": "启动器{l}和这次请求不兼容。请在扩展设置里换一个启动器，或升级{m}上的 Persona，再重新发送。",
    "launcher_missing": "{m}上找不到启动器{l}，可能已经被删掉。请在 Persona 里重新连接模型，或在扩展设置里换一个启动器，再重新发送。",
    "launcher_kind_missing": "{m}上没有这一类启动器{l}。请在 Persona 里连接对应的模型，或在扩展设置里换一个启动器，再重新发送。",
    "model_not_offered": "启动器{l}不提供模型{model}{available}。请在扩展设置里换一个模型，再重新发送。",
    "terminal_not_ready": "{m}的终端还没有准备好。请在这台电脑上打开终端并保持登录，再重新发送。",
}
NO_MACHINE_NAME = "目标电脑"


def refusal_words(e: HubError) -> Optional[str]:
    """What the chat is told for a conversation start the hub refused with a code REFUSALS knows (409, or 503
    terminal_not_ready): 「这次没能开始处理（错误码 …）：…」. None for anything else (said as before). Only names
    are taken from the answer, each through plain_name; the computer's own words (user_message, detail) never are."""
    code = e.code
    if code not in REFUSALS or not (e.status == 409 or (e.status == 503 and code == "terminal_not_ready")):
        return None
    d = e.data
    quoted = lambda v: "「%s」" % plain_name(v) if plain_name(v) else ""  # noqa: E731
    suggestion = plain_name(d.get("suggestion"))
    available = plain_list(d.get("available_models"))
    words = REFUSALS[code].format(
        m=plain_name(d.get("machine_name")) or NO_MACHINE_NAME, l=quoted(d.get("launcher")),
        model=quoted(d.get("model")), suggest="，可以改成「%s」" % suggestion if suggestion else "",
        available="，它有：%s" % "、".join(available) if available else "")
    return "这次没能开始处理（错误码 %s）：%s" % (code, words)


# ---------------------------------------------------------------- retrying and falling back

TEMPORARY_STATUS = (408, 425, 429)
TEMPORARY_CODES = ("overloaded", "overloaded_error", "rate_limited", NOT_CONNECTED)


def temporary(e: HubError) -> bool:
    """A failure that may pass on the same candidate: 408, 425, 429, a 5xx, overloaded, a refused connection, or
    whatever the hub marks retryable."""
    return (e.status in TEMPORARY_STATUS or 500 <= e.status < 600 or e.code in TEMPORARY_CODES or e.retryable is True)


def may_have_run(e: HubError) -> bool:
    """The hub's word that the start may have reached the computer (delivered is something else than none)."""
    return e.delivered not in ("", "none")


def nothing_ran(e: HubError) -> bool:
    """This answer alone says nothing ran: it never reached the hub, the hub says delivered none, or it refused the
    request outright (a 4xx that is not a timeout) without saying it may have been delivered."""
    if may_have_run(e) or e.token_refused or e.status in (401, 403):
        return False  # (a token the hub refuses: no other candidate would do better)
    return e.unsent or e.delivered == "none" or (400 <= e.status < 500 and e.status != 408)


def backoff_wait(policy: dict, attempt: int, retry_after: float = 0.0, rand=random.random) -> float:
    """Seconds before try number `attempt` (1: the first retry) on the same candidate: the answer's Retry-After when
    it gave one, else the lower bound doubled each time with jitter (half to all of it); never above the upper bound."""
    low, high = policy.get("backoff") or BACKOFF
    if retry_after > 0:
        return min(retry_after, high)
    return min(high, low * (2 ** max(0, attempt - 1))) * (0.5 + 0.5 * rand())


def _number(v: str, low: float, high: float) -> Optional[float]:
    try:
        n = float(v)
    except ValueError:
        return None
    return n if n == n and low <= n <= high else None


def take_option(spec: dict, key: str, value: str) -> bool:
    """One "key=value" option of a line written into spec (its "policy" for the retry and fallback ones); False when
    the key is not one, is given twice or its value is not usable."""
    if not value:
        return False
    if key in POLICY_KEYS:
        policy = spec.setdefault("policy", {})
        if key in policy:
            return False
        if key == "fallback":
            names = [n.strip() for n in value.split(",") if n.strip()]
            if not names or len(names) > FALLBACKS_MOST or len({n.lower() for n in names}) < len(names):
                return False
            policy[key] = names
        elif key == "retries":
            n = _number(value, 0, RETRIES_MOST)
            if n is None or n != int(n):
                return False
            policy[key] = int(n)
        elif key == "backoff":
            low, dash, high = value.partition("-")
            a, b = _number(low, 0.1, 600), _number(high if dash else low, 0.1, 600)
            if a is None or b is None or a > b:
                return False
            policy[key] = (a, b)
        else:
            n = _number(value, 0, 86400)
            if n is None:
                return False
            policy[key] = n
        return True
    if key in spec.get("_seen", ()):
        return False
    if key == "conv" and value in CONV_MODES:
        spec["conv"] = CONV_MODES[value]
    elif key == "group" and _GROUP.fullmatch(value):
        spec["group"] = value.lower()
    elif key == "ttl" and _number(value, 0.01, 8760) is not None:
        spec["ttl"] = float(value)
    elif key == "reset" and _RESET.fullmatch(value):
        spec["reset"] = value
    else:
        return False
    spec.setdefault("_seen", set()).add(key)
    return True


def split_ack(line: str) -> Tuple[str, Optional[str]]:
    """(the line before its ack= option, the acknowledgement's words or None when it has none). The words are the
    rest of the line, so they may have spaces."""
    m = _ACK.search(line)
    if m is None:
        return line, None
    return line[:m.start()], line[m.end():].strip()


def usable_ack(words: str) -> bool:
    """One line, at most ACK_MOST characters, not a command (never starts with "/")."""
    return bool(words) and len(words) <= ACK_MOST and not words.startswith("/") and "\n" not in words and "\r" not in words


def finish_policy(spec: dict) -> None:
    """The line's policy with its defaults; no "policy" at all when the line asked for none of it."""
    policy = spec.pop("policy", None)
    spec.pop("_seen", None)
    if not policy:
        return
    spec["policy"] = {"fallback": list(policy.get("fallback") or ()), "retries": int(policy.get("retries") or 0),
                      "backoff": tuple(policy.get("backoff") or BACKOFF),
                      "cooldown": float(policy["cooldown"]) if "cooldown" in policy else COOLDOWN}


def label(launcher: str, model: str, effort: str, name: str = "") -> str:
    """A candidate as the chat reads it: 「启动器 · 模型（思考强度）」, each part a bare name (plain_name), a part
    not set left out; its own name (a route's prefix, an alias: the user's own words, as written) when nothing else
    is known."""
    from .agent import mark_model  # (agent imports this module)
    parts = [p for p in (plain_name(launcher), plain_name(mark_model(model) or model)) if p]
    out = " · ".join(parts) or " ".join(str(name or "").split())[:40] or "默认"  # (its name is the user's own word)
    effort = plain_name(effort, 16)
    return out + ("（%s）" % effort if effort else "")
