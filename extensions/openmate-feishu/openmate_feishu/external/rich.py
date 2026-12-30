"""A text in the Markdown subset (openmate_core.markup) as protocol v1's `rich`: neutral blocks the external service
turns into its own rich text. Nothing of the markup is in them, only what each piece is:

{"blocks": [{"kind": "paragraph" | "quote" | "bullets", "lines": [[run, …], …]}, {"kind": "numbers", "start": 1,
"lines": …}, {"kind": "code", "lang": "go", "body": "…"}, {"kind": "blank"}, …]}

A list with items inside others also has "levels": how deep each line is (0 first), and a numbered one "numbers": each
line's own number. A service that does not know them shows the list flat.

A run is {"text": words} (with "bold": true where bold), {"text": words, "href": address} or {"code": words}. A heading
is a paragraph of bold runs. An "@name" stays in a run's words: the mentions sent beside it say who it is.
"""

from __future__ import annotations

import re
from typing import Any, Dict, List, Sequence

from openmate_core import cards, markup
from openmate_core.backend import SendRejected


_BREAKS = re.compile("[\r\u2028\u2029]")  # a line break of another kind inside a line: a blank there


def _pieces(words: str, bold: bool) -> List[Dict[str, Any]]:
    """Words as runs: "`x`" the subset leaves as written (in an image's Markdown) is code to the services all the same."""
    look = {"bold": True} if bold else {}
    return [{"code": w[1:-1]} if i % 2 else {"text": w, **look}
            for i, w in enumerate(re.split("(" + markup.CODE_SPAN.pattern + ")", words)) if w]


def _line(runs: List[markup.Run]) -> List[Dict[str, Any]]:
    out: List[Dict[str, Any]] = []
    before = ""  # the brackets so far: the words', and what closes one (a "]" in code does, a "[" in it opens none)
    for r in runs:
        words = _BREAKS.sub(" ", r.words)
        if r.kind == "link":
            # after a "[" of the words that nothing closes ("[0, 1) see [this](…)") a service may start the link there,
            # and the bracket is lost: its words and address are written out then
            apart = before.rfind("[") > before.rfind("]")
            pieces = _pieces("%s (%s)" % (words, r.url), r.bold) if apart else [{"text": words, "href": r.url}]
            before += words if apart else "[]"
        else:
            pieces = [{"code": words}] if r.kind == "code" else _pieces(words, r.bold)
            before += words.replace("[", "") if r.kind == "code" else words
        for run in pieces:
            last = out[-1] if out else None
            # words side by side that look the same are one piece (a bare address is words too)
            if (last is not None and "text" in run and "href" not in run and "text" in last and "href" not in last
                    and last.get("bold") == run.get("bold")):
                last["text"] += run["text"]
            else:
                out.append(run)
    return out


def rich_text(text: str, mentions: Sequence[Dict[str, Any]] = ()) -> Dict[str, Any]:
    """The text's blocks; mentions as write_guard.validate_mentions returns them. SendRejected when it has no words, or
    an @ is where none can be made (in code, a link's words, or across markup): never sent as words that tell nobody."""
    text = text or ""
    # a name is one piece, whatever it is made of ("**Ops**" is a name): the blocks are read with the names masked
    blocks = markup.blocks(markup.without_names(text, [m["name"] for m in mentions]))
    left = {(m["offset"], m["offset"] + len("@" + m["name"])) for m in mentions}
    out: List[Dict[str, Any]] = []
    end = None
    nesting = cards.list_levels(text, blocks)
    for i, b in enumerate(blocks):
        items = nesting[i][1] if i in nesting else []
        inside = bool(items and items[0][0])  # in an item of the list before it: an empty line would end that list
        if end is not None and text.count("\n", end, b.start) > 1 and not inside:
            out.append({"kind": "blank"})  # an empty line stays one, as in the text it was written in
        end = b.end
        if b.kind == "code":
            body = text[b["body_at"]:b["body_end"]] if b["body"] else ""  # (as written: a name in it too)
            body = "\n".join(line[:-1] if line.endswith("\r") else line for line in body.split("\n"))
            out.append({"kind": "code", "lang": b.get("lang") or "", "body": body})
            continue
        lines = b.runs(text)
        for r in (r for line in lines for r in line if r.kind == "text"):
            left -= {(a, z) for a, z in left if r.at <= a and z <= r.at + len(r.words)}
        block: Dict[str, Any] = {"kind": "paragraph" if b.kind == "heading" else b.kind}
        if b.kind == "numbers":
            block["start"] = b.number
        if any(level for level, _ in items):
            block["levels"] = [level for level, _ in items]
            if b.kind == "numbers":
                block["numbers"] = [number for _, number in items]
        block["lines"] = [_line(line) for line in lines]
        out.append(block)
    if left:
        raise SendRejected("要 @ 的人写在了代码、链接或格式符号中间，@ 不会生效，未发出", status=400,
                           code="RICH_MENTION_PLACE")
    rich = {"blocks": out}
    if not rich_words(rich):  # only markup (a ">" alone, an empty code block)
        raise SendRejected("消息正文不能为空或包含非法字符，未发出", status=400, code="INVALID_TEXT")
    return rich


def rich_words(rich: Dict[str, Any]) -> str:
    """The words of such a text as the service reads its own message back: a line for each of its lines, a link's words
    without the address, no list marks and no empty lines (but code's own)."""
    out = ""
    for b in rich["blocks"]:
        lines = [b["body"]] if b["kind"] == "code" else [
            "".join(r["code"] if "code" in r else r["text"] for r in line) for line in b.get("lines") or ()]
        for words in lines:
            out += ("\n" if out and not out.endswith("\n") else "") + words
    return out.strip()
