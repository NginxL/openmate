"""Neutral safe Markdown and rich-text helpers shared across Feishu backends (pure Python 3.9+ stdlib).

Decouples richmd.py and the external backend from larkagentx.py.
"""

from __future__ import annotations

import dataclasses
import re
import string
from typing import Any, Dict, Iterable, List, Optional, Tuple
from urllib.parse import urlsplit

EMOTION_KEY_RE = re.compile(r"[A-Za-z0-9_+-]{1,64}")
ANCHOR_HREF, ANCHOR_CONTENT, ANCHOR_TEXT, ANCHOR_PC_HREF = 1, 2, 3, 8

# ASCII punctuation escaped with a backslash except "(", ")" and "]" so math/link syntax stays inert.
_ESCAPED = frozenset(string.punctuation) - frozenset("()]")


def escape(words: str) -> str:
    """Literal words: each ASCII punctuation mark escaped, so none starts Markdown or HTML."""
    return "".join("\\" + c if c in _ESCAPED else c for c in (words or ""))


def link(href: str, words: str = "") -> str:
    """A Markdown link to an http(s) address, or the escaped words (or address) when it has no such address."""
    href, words = (href or "").strip(), (words or "").strip()
    ok = bool(href) and not any(c.isspace() or ord(c) < 32 or ord(c) == 127 for c in href)
    if ok:
        try:
            parts = urlsplit(href)
            ok = parts.scheme.lower() in ("http", "https") and bool(parts.netloc)
        except ValueError:
            ok = False
    if not ok:
        return escape(words or href)
    for c, code in (("\\", "%5C"), ("(", "%28"), (")", "%29"), ("<", "%3C"), (">", "%3E")):
        href = href.replace(c, code)
    if not words or words == href:
        return "<%s>" % href
    label = escape(words).replace("\\[", "&#91;").replace("]", "&#93;")
    return "[%s](%s)" % (label, href)


def code_span(words: str) -> str:
    words = re.sub(r"\r\n?|\n", " ", words or "")
    if not words.strip():
        return escape(words)
    fence = "`" * (max([len(r) for r in re.findall(r"`+", words)] or [0]) + 1)
    pad = " " if words[:1] in ("`", " ") or words[-1:] in ("`", " ") else ""
    return fence + pad + words + pad + fence


def code_block(words: str, lang: str = "") -> str:
    words = (words or "").replace("\r\n", "\n").replace("\r", "\n")
    fence = "`" * max(3, (max([len(r) for r in re.findall(r"`+", words)] or [0]) + 1))
    lang = lang.strip() if re.match(r"^[A-Za-z0-9_+.#-]{1,30}$", (lang or "").strip()) else ""
    return fence + lang + "\n" + words.rstrip("\n") + "\n" + fence


def join_runs(pieces: Iterable[str]) -> str:
    """Runs of a line side by side; two bold ones that meet merge cleanly."""
    out = ""
    for p in pieces:
        if out.endswith("**") and p.startswith("**") and not out.endswith("\\**"):
            out = out[:-2] + p[2:]
        else:
            out += p
    return out


def format_emotion_key(key: str) -> str:
    """Format an inline emoji key as '[表情:KEY]' when valid, else '[表情]'."""
    k = (key or "").strip()
    return "[表情:%s]" % k if EMOTION_KEY_RE.fullmatch(k) else "[表情]"


# ---- pure stdlib wire helpers (used by richmd.py without importing larkagentx.py) ----

def _varint(b: bytes, i: int) -> Tuple[int, int]:
    out, shift = 0, 0
    while True:
        if i >= len(b) or shift > 63:
            raise ValueError("a varint runs past the end")
        c = b[i]
        i += 1
        out |= (c & 0x7F) << shift
        if not c & 0x80:
            return out, i
        shift += 7


def _wire_raw_fields(b: bytes) -> List[Tuple[int, bytes]]:
    out: List[Tuple[int, bytes]] = []
    i, n = 0, len(b or b"")
    try:
        while i < n:
            key, i = _varint(b, i)
            wt, field = key & 7, key >> 3
            if wt == 0:
                _, i = _varint(b, i)
            elif wt == 2:
                size, i = _varint(b, i)
                if i + size > n:
                    raise ValueError("a field runs past the end")
                out.append((field, b[i:i + size]))
                i += size
            elif wt == 1:
                i += 8
            elif wt == 5:
                i += 4
            else:
                raise ValueError("an unknown wire type")
    except ValueError:
        return []
    return out


def wire_fields(b: bytes) -> List[Tuple[int, str]]:
    """(field number, UTF-8 string) of a protobuf message's top-level length-delimited fields, in order."""
    out: List[Tuple[int, str]] = []
    for field, raw in _wire_raw_fields(b):
        try:
            out.append((field, raw.decode("utf-8")))
        except UnicodeDecodeError:
            pass
    return out


def wire_strings(b: bytes) -> List[str]:
    return [s for _, s in wire_fields(b)]


def link_text_parts(prop: bytes) -> Tuple[str, str]:
    """An anchor element's (href, label) as written."""
    f: Dict[int, str] = {}
    for n, s in wire_fields(prop):
        if s.strip() and n not in f:
            f[n] = s.strip()
    return f.get(ANCHOR_HREF) or f.get(ANCHOR_PC_HREF) or "", f.get(ANCHOR_TEXT) or f.get(ANCHOR_CONTENT) or ""


def emotion_text(prop: bytes) -> str:
    """An inline emoji property decoded to '[表情:KEY]' or '[表情]'."""
    key = next((w for n, w in wire_fields(prop or b"") if n == 1), "")
    return format_emotion_key(key)


def code_block_words(tag: int, prop: bytes) -> str:
    """Extract code block text using pure stdlib wire decoding, falling back to protobuf descriptors if loaded."""
    if not prop:
        return ""
    try:
        import sys
        pb = sys.modules.get("larkx.proto.lark_all_pb2")
        if pb is not None:
            E = pb.entities.RichTextElement
            if tag == 31:
                cb = E.CodeBlockProperty()
                cb.ParseFromString(prop)
                return cb.content
            v2 = E.CodeBlockV2Property()
            v2.ParseFromString(prop)
            return "\n".join("".join(c.content for c in line.contents) for line in v2.contents)
    except Exception:
        pass
    # Pure stdlib fallback for CodeBlockProperty (content in field 2) and CodeBlockV2Property (lines in field 1)
    if tag == 31:
        for n, s in wire_fields(prop):
            if n == 2:
                return s
        return ""
    lines: List[str] = []
    for n, raw in _wire_raw_fields(prop):
        if n == 1:
            chunks = [s for cn, s in wire_fields(raw) if cn in (1, 2)]
            if chunks:
                lines.append("".join(chunks))
            else:
                sub = []
                for _, item in _wire_raw_fields(raw):
                    for sn, s in wire_fields(item):
                        if sn in (1, 2):
                            sub.append(s)
                lines.append("".join(sub))
    return "\n".join(lines)


# ---- neutral parts[] renderer (for ExternalBackend / protocol v1) ----

@dataclasses.dataclass
class RenderedParts:
    text: str = ""
    markdown: str = ""
    mention_ids: List[str] = dataclasses.field(default_factory=list)
    at_me: bool = False
    at_all: bool = False
    text_after_mentions: Optional[str] = None
    starts_quoted: bool = False
    starts_code: bool = False
    has_code: bool = False


def render_parts(parts: List[dict], *, bound_user_id: str = "", title: str = "") -> RenderedParts:
    """Render protocol v1 structured parts[] into plain text, safe Markdown, real mentions, and structure flags."""
    if not isinstance(parts, list) or not parts:
        return RenderedParts()
    plain_pieces: List[str] = []
    md_pieces: List[str] = []
    formatted = False
    mention_ids: List[str] = []
    at_me = False
    at_all = False
    leading_mentions = True
    after_mentions_pieces: List[str] = []
    first_non_at_seen = False
    starts_quoted = False
    starts_code = False
    has_code = False

    def _add(plain: str, md: str, *, is_at: bool = False, is_code: bool = False, is_quote: bool = False) -> None:
        nonlocal leading_mentions, first_non_at_seen, starts_quoted, starts_code, has_code
        if is_code:
            has_code = True
        if not is_at and plain.strip():
            leading_mentions = False
            if not first_non_at_seen:
                first_non_at_seen = True
                if is_quote:
                    starts_quoted = True
                if is_code:
                    starts_code = True
        elif not is_at and not first_non_at_seen and is_code:
            first_non_at_seen = True
            starts_code = True
        plain_pieces.append(plain)
        md_pieces.append(md)
        if not leading_mentions:
            after_mentions_pieces.append(plain)

    for part in parts:
        if not isinstance(part, dict):
            continue
        kind = str(part.get("kind") or part.get("type") or "text").strip().lower()
        meta = part.get("metadata") if isinstance(part.get("metadata"), dict) else {}
        text = str(part.get("text") or part.get("content") or "")
        quoted = bool(meta.get("quoted") or meta.get("block_type") == "quote" or meta.get("blockType") == "quote")
        if kind == "at":
            uid = str(part.get("user_id") or part.get("ref_id") or part.get("refId")
                      or meta.get("user_id") or meta.get("userId") or "").strip()
            label = text or ("@" + str(part.get("name") or meta.get("name") or ""))
            if not label.startswith("@"):
                label = "@" + label
            if uid.lower() == "all" or bool(part.get("is_all")):
                at_all = True
            elif uid:
                if uid not in mention_ids:
                    mention_ids.append(uid)
                if bound_user_id and uid == bound_user_id:
                    at_me = True
            _add(label, escape(label), is_at=True, is_quote=quoted)
            continue
        if kind == "link":
            href = str(part.get("url") or part.get("href") or meta.get("url") or meta.get("href") or "").strip()
            label = text or href
            formatted = True
            _add(label if not href or label == href else "%s (%s)" % (label, href),
                 link(href, text), is_quote=quoted)
            continue
        if kind in ("code", "code_inline", "code_span"):
            formatted = True
            _add(text, code_span(text), is_code=True, is_quote=quoted)
            continue
        if kind in ("code_block", "codeblock"):
            lang = str(part.get("lang") or meta.get("lang") or meta.get("language") or "")
            formatted = True
            block_md = "\n" + code_block(text, lang) + "\n"
            _add(text, block_md, is_code=True, is_quote=quoted)
            continue
        if kind == "quote":
            formatted = True
            q_md = "\n".join("> " + escape(line) if line.strip() else ">" for line in text.splitlines()) + "\n"
            _add(text, q_md, is_quote=True)
            continue
        if kind == "heading":
            raw_level = part.get("level") if part.get("level") is not None else meta.get("level")
            try:
                level = int(raw_level) if raw_level is not None and not isinstance(raw_level, bool) else 1
            except (TypeError, ValueError):
                level = 1
            level = max(1, min(6, level))
            formatted = True
            _add(text, "\n" + "#" * level + " " + escape(text.strip()) + "\n", is_quote=quoted)
            continue
        if kind == "emotion":
            key = str(part.get("key") or part.get("ref_id") or part.get("refId") or meta.get("key") or "")
            em = format_emotion_key(key)
            _add(em, escape(em), is_quote=quoted)
            continue
        if kind in ("image", "img"):
            _add("[图片]", escape("[图片]"), is_quote=quoted)
            continue
        if kind == "video":
            _add("[视频]", escape("[视频]"), is_quote=quoted)
            continue
        if kind == "file":
            fname = str(part.get("name") or meta.get("name") or text or "")
            tok = ("[文件] " + fname).strip() if fname else "[文件]"
            _add(tok, escape(tok), is_quote=quoted)
            continue
        bold = bool(part.get("bold") or meta.get("bold"))
        italic = bool(part.get("italic") or meta.get("italic"))
        esc = escape(text)
        if bold or italic:
            formatted = True
            core = esc.strip()
            if core:
                lead = esc[:len(esc) - len(esc.lstrip())]
                tail = esc[len(esc.rstrip()):]
                mark = "**" if bold else ""
                core = mark + ("*%s*" % core if italic else core) + mark
                esc = lead + core + tail
        _add(text, esc, is_quote=quoted)

    plain = "".join(plain_pieces).strip()
    md = ""
    if formatted:
        prefix = ("**%s**\n\n" % escape(title.strip()).replace("\n", " ")) if title.strip() else ""
        md = (prefix + join_runs(md_pieces)).strip()
    after = "".join(after_mentions_pieces).lstrip() if not title.strip() else None
    return RenderedParts(
        text=plain,
        markdown=md,
        mention_ids=mention_ids,
        at_me=at_me,
        at_all=at_all,
        text_after_mentions=after,
        starts_quoted=starts_quoted,
        starts_code=starts_code,
        has_code=has_code,
    )
