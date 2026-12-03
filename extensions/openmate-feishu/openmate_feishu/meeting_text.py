"""Turn the mixed Markdown and DocxXML returned by lark-cli into meeting text."""

from __future__ import annotations

import re
from html.parser import HTMLParser

_HEADING = re.compile(r"^\s*#(?:[ \t]+(.*))?$")
_SECTIONS = {"总结", "待办", "相关链接"}
_TASK = re.compile(r"^\s*[-*+]\s+\[([ xX])\]\s+(.+)")
_OWNER = re.compile(r"^(.+?)\s*[（(]([^（）()]+)[）)]\s*$")
_LINK = re.compile(r"\]\((https://[^\s)]+)\)")
_TURN = re.compile(r"(?P<name>[^#>：:\s][^：:\n]*?)\s+(?P<stamp>\d{2,}:[0-5]\d:[0-5]\d)")
_UNTIMED_TURN = re.compile(r"(?P<name>[^#>：:\s][^：:\n]{0,59}?)[：:]\s*(?P<text>.+)")


class _Document(HTMLParser):
    def __init__(self):
        super().__init__(convert_charrefs=True)
        self.parts = []
        self.people = {}
        self._skip = []

    def handle_starttag(self, tag, attrs):
        if self._skip or tag in ("title", "whiteboard", "readonly-block", "script", "style"):
            if tag not in ("br", "img", "hr", "input"):
                self._skip.append(tag)
            return
        if tag == "cite":
            attrs = dict(attrs)
            if attrs.get("type") == "user":
                ident, name = attrs.get("user-id") or "", attrs.get("user-name") or ""
                if ident or name:
                    self.people[ident or name] = {"name": name, "open_id": ident}
                self.parts.append(name or ident)
        elif tag == "li":
            self.parts.append("\n- ")
        elif re.fullmatch(r"h[1-6]", tag):
            self.parts.append("\n" + "#" * int(tag[1]) + " ")
        elif tag in ("p", "div", "blockquote", "column", "br"):
            self.parts.append("\n")

    def handle_endtag(self, tag):
        if self._skip:
            if self._skip[-1] == tag:
                self._skip.pop()
            return
        if tag in ("p", "div", "li", "blockquote", "column", "grid", "td", "tr") or re.fullmatch(r"h[1-6]", tag):
            self.parts.append("\n")

    def handle_data(self, data):
        if not self._skip:
            self.parts.append(data)

    def text(self):
        return re.sub(r"\n[ \t]*\n(?:[ \t]*\n)+", "\n\n", "".join(self.parts)).strip()


def plain_text(raw):
    doc = _Document()
    doc.feed(raw)
    doc.close()
    return doc.text()


def parse_note(raw):
    doc = _Document()
    doc.feed(raw)
    doc.close()
    parts = {}
    current = ""
    for line in doc.text().splitlines():
        heading = _HEADING.fullmatch(line)
        if heading:
            title = (heading[1] or "").strip().rstrip("#").rstrip()
            current = title if title in _SECTIONS else ""
        elif current:
            parts.setdefault(current, []).append(line)
    todos = []
    for line in parts.get("待办", []):
        task = _TASK.match(line)
        if task:
            owner = _OWNER.fullmatch(task[2].strip())
            todos.append({"text": owner[1].strip() if owner else task[2].strip(),
                          "owner": owner[2].strip() if owner else "", "done": task[1].lower() == "x"})
    return dict(summary="\n".join(parts.get("总结", [])).strip(), todos=todos,
                people=list(doc.people.values()), links=_LINK.findall("\n".join(parts.get("相关链接", []))))


def _seconds(stamp):
    seconds = 0
    for part in stamp.split(":"):
        seconds = seconds * 60 + int(part)
    return seconds


def transcript_turns(text, *, allow_untimed=False):
    """Yield speaker, offset and text from timestamped turns, skipping the document preamble."""
    source = text.splitlines()
    pattern = _TURN
    # A raw Minutes download can carry speaker labels without timestamps.
    if allow_untimed and not any(_TURN.fullmatch(line.strip()) for line in source):
        pattern = _UNTIMED_TURN
    turn = None
    lines = []
    for line in source:
        stripped = line.strip()
        if not stripped:
            continue
        match = pattern.fullmatch(stripped)
        if match:
            if lines:
                yield (*turn, "\n".join(lines))
            parts = match.groupdict()
            turn = parts["name"], _seconds(parts["stamp"]) if "stamp" in parts else None
            lines = [parts["text"]] if "text" in parts else []
        elif turn is not None:
            lines.append(line)
    if lines:
        yield (*turn, "\n".join(lines))
