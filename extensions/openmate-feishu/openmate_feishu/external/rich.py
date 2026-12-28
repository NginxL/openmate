"""A text in the Markdown subset (openmate_core.markup) as protocol v1's `rich`: neutral blocks the external service
turns into its own rich text. Nothing of the markup is in them, only what each piece is:

{"blocks": [{"kind": "paragraph" | "quote" | "bullets", "lines": [[run, …], …]}, {"kind": "numbers", "start": 1,
"lines": …}, {"kind": "code", "lang": "go", "body": "…"}, {"kind": "blank"}, …]}

A run is {"text": words} (with "bold": true where bold), {"text": words, "href": address} or {"code": words}. A heading
is a paragraph of bold runs. An "@name" stays in a run's words: the mentions sent beside it say who it is.
"""

from __future__ import annotations

from typing import Any, Dict, List, Sequence

from openmate_core import markup
from openmate_core.backend import SendRejected


def _run(r: markup.Run) -> Dict[str, Any]:
    if r.kind == "link":
        return {"text": r.words, "href": r.url}
    if r.kind == "code":
        return {"code": r.words}
    return {"text": r.words, "bold": True} if r.bold else {"text": r.words}


def _line(runs: List[markup.Run]) -> List[Dict[str, Any]]:
    out: List[Dict[str, Any]] = []
    for run in map(_run, runs):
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
    for b in blocks:
        if end is not None and text.count("\n", end, b.start) > 1:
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
