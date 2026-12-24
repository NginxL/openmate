"""Bounded spill-to-disk and line-numbered outline for oversized tool outputs.

Pure Python 3.9+ standard library.

When a formatted message listing or expanded forwarded record exceeds
SPILL_THRESHOLD_BYTES (UTF-8 bytes), the full text is written into a private
temporary directory (0700) as a neutral-named file (0600) and the tool returns
a compact summary containing counts, absolute path, a <=40-line outline grouped
by time / topic / speaker / forwarded blocks, and line-range reading hints.

Outputs at or below the threshold are returned verbatim, preserving 100%
compatibility with all existing short-message callers and tests.
"""

from __future__ import annotations

import collections
import datetime as _dt
import os
import stat
import tempfile
import time
from typing import Any, Dict, List, Optional, Sequence, Tuple

from .textutil import clip, local_stamp, one_line

SPILL_THRESHOLD_BYTES = 26_000  # ~8,000 tokens in UTF-8 mixed Chinese/ASCII
OUTLINE_MAX_LINES = 40
SPILL_TTL_SECONDS = 24 * 3600.0
_PRUNE_SCAN_MOST = 64


def _owner_uid() -> Optional[int]:
    getter = getattr(os, "getuid", None)
    return int(getter()) if callable(getter) else None


def private_spill_dir(base: Optional[str] = None) -> str:
    """Return a 0700 private directory under the system temp directory, rejecting symlinks or foreign owners."""
    root = base or tempfile.gettempdir()
    uid = _owner_uid()
    name = "openmate-spill-%d" % uid if uid is not None else "openmate-spill"
    candidate = os.path.join(root, name)
    try:
        os.mkdir(candidate, 0o700)
        os.chmod(candidate, 0o700)
        return os.path.abspath(candidate)
    except FileExistsError:
        try:
            st = os.lstat(candidate)
            if (stat.S_ISDIR(st.st_mode) and not stat.S_ISLNK(st.st_mode)
                    and (uid is None or st.st_uid == uid)):
                os.chmod(candidate, 0o700)
                return os.path.abspath(candidate)
        except OSError:
            pass
    # Symlink, wrong owner, or permission race: create a fresh guaranteed-private directory.
    fresh = tempfile.mkdtemp(prefix="openmate-spill-", dir=root)
    os.chmod(fresh, 0o700)
    return os.path.abspath(fresh)


def _prune_old_files(directory: str, ttl: float = SPILL_TTL_SECONDS, now: Optional[float] = None) -> None:
    cutoff = (time.time() if now is None else float(now)) - float(ttl)
    try:
        entries = os.listdir(directory)[:_PRUNE_SCAN_MOST]
    except OSError:
        return
    for name in entries:
        if not name.startswith("msg-") or not name.endswith(".txt"):
            continue
        full = os.path.join(directory, name)
        try:
            st = os.lstat(full)
            if stat.S_ISREG(st.st_mode) and st.st_mtime < cutoff:
                os.unlink(full)
        except OSError:
            pass


def write_spill_file(content: str, *, spill_dir: Optional[str] = None, ttl: float = SPILL_TTL_SECONDS) -> str:
    """Write content atomically to a 0600 file with a neutral name inside a 0700 private directory."""
    directory = private_spill_dir(spill_dir)
    _prune_old_files(directory, ttl=ttl)
    raw = content.encode("utf-8")
    ts = int(time.time())
    flags = os.O_WRONLY | os.O_CREAT | os.O_EXCL
    if hasattr(os, "O_NOFOLLOW"):
        flags |= os.O_NOFOLLOW
    for _ in range(16):
        name = "msg-%d-%s.txt" % (ts, os.urandom(8).hex())
        path = os.path.join(directory, name)
        try:
            fd = os.open(path, flags, 0o600)
        except FileExistsError:
            continue
        try:
            os.fchmod(fd, 0o600)
            view = memoryview(raw)
            written = 0
            while written < len(view):
                n = os.write(fd, view[written:])
                if n <= 0:
                    raise OSError("short write to spill file")
                written += n
        finally:
            os.close(fd)
        return os.path.abspath(path)
    raise OSError("could not allocate unique spill filename")


def _time_bucket(at: float, tz: Any) -> str:
    if not at or at <= 0:
        return "时间未知"
    dt = _dt.datetime.fromtimestamp(at, tz) if tz is not None else _dt.datetime.fromtimestamp(at)
    return dt.strftime("%m-%d %H:00")


def _stamp_short(at: float, tz: Any) -> str:
    if not at or at <= 0:
        return ""
    return local_stamp(at, tz)


def _format_speakers(counter: "collections.Counter[str]", top: int = 3) -> str:
    if not counter:
        return ""
    parts = ["%s×%d" % (who, cnt) for who, cnt in counter.most_common(top)]
    extra = len(counter) - len(parts)
    if extra > 0:
        parts.append("等%d人" % len(counter))
    return "、".join(parts)


def _merge_segments(segments: List[Dict[str, Any]], limit: int) -> List[Dict[str, Any]]:
    """Merge adjacent outline segments evenly so the total count is at most limit without gaps."""
    if len(segments) <= limit or limit <= 0:
        return segments[:max(0, limit)]
    out: List[Dict[str, Any]] = []
    n = len(segments)
    for idx in range(limit):
        lo = (idx * n) // limit
        hi = ((idx + 1) * n) // limit
        chunk = segments[lo:hi]
        if not chunk:
            continue
        speakers: "collections.Counter[str]" = collections.Counter()
        topics: List[str] = []
        has_forward = False
        first_at = 0.0
        last_at = 0.0
        preview = ""
        count = 0
        for seg in chunk:
            speakers.update(seg["speakers"])
            count += seg["count"]
            if seg["topic"] and seg["topic"] not in topics:
                topics.append(seg["topic"])
            if seg["is_forward"]:
                has_forward = True
            if seg["first_at"] and (not first_at or seg["first_at"] < first_at):
                first_at = seg["first_at"]
            if seg["last_at"] and seg["last_at"] > last_at:
                last_at = seg["last_at"]
            if not preview and seg["preview"]:
                preview = seg["preview"]
        out.append({
            "start_line": chunk[0]["start_line"],
            "end_line": chunk[-1]["end_line"],
            "first_at": first_at,
            "last_at": last_at,
            "topic": topics[0] if len(topics) == 1 else ("多话题(%d)" % len(topics) if topics else ""),
            "is_forward": has_forward,
            "speakers": speakers,
            "count": count,
            "preview": preview,
        })
    return out


def build_outline(
    entries: Sequence[Dict[str, Any]],
    *,
    tz: Any = None,
    max_lines: int = OUTLINE_MAX_LINES,
) -> List[str]:
    """Build a <=max_lines outline grouped by time bucket, topic, forwarded record blocks, and speakers."""
    cap = max(1, int(max_lines))
    if not entries:
        return []
    segments: List[Dict[str, Any]] = []
    cur: Optional[Dict[str, Any]] = None
    cur_key: Optional[Tuple[str, str, bool]] = None

    for item in entries:
        start_line = int(item.get("start_line") or 1)
        end_line = int(item.get("end_line") or start_line)
        at = float(item.get("at") or 0.0)
        sender = str(item.get("sender") or "").strip() or "未知"
        topic = str(item.get("topic") or "").strip()
        text = str(item.get("text") or "")
        is_forward = bool(item.get("is_forward")) or "[聊天记录]" in text
        # Isolate oversized multi-line entries (e.g. merged chat records) into their own outline entry.
        standalone = is_forward or (end_line - start_line + 1) >= 25
        bucket = _time_bucket(at, tz)
        key = (bucket, topic, standalone)
        preview = one_line(text, 44)

        if cur is not None and not standalone and cur_key == key and cur["count"] < 25:
            cur["end_line"] = max(cur["end_line"], end_line)
            if at and (not cur["first_at"] or at < cur["first_at"]):
                cur["first_at"] = at
            if at and at > cur["last_at"]:
                cur["last_at"] = at
            cur["speakers"][sender] += 1
            cur["count"] += 1
            if not cur["preview"] and preview:
                cur["preview"] = preview
        else:
            sp: "collections.Counter[str]" = collections.Counter()
            sp[sender] += 1
            cur = {
                "start_line": start_line,
                "end_line": end_line,
                "first_at": at,
                "last_at": at,
                "topic": topic,
                "is_forward": is_forward,
                "speakers": sp,
                "count": 1,
                "preview": preview,
            }
            cur_key = key
            segments.append(cur)

    merged = _merge_segments(segments, cap)
    lines: List[str] = []
    for seg in merged:
        bits: List[str] = ["L%d-L%d" % (seg["start_line"], seg["end_line"])]
        t1 = _stamp_short(seg["first_at"], tz)
        t2 = _stamp_short(seg["last_at"], tz)
        if t1 and t2 and t1 != t2:
            bits.append("%s~%s" % (t1, t2))
        elif t1:
            bits.append(t1)
        if seg["is_forward"]:
            bits.append("合并转发")
        if seg["topic"]:
            bits.append("话题=%s" % clip(seg["topic"], 24))
        bits.append("%d条" % seg["count"])
        who = _format_speakers(seg["speakers"])
        if who:
            bits.append("发言：%s" % who)
        if seg["preview"]:
            bits.append(seg["preview"])
        lines.append("- " + " | ".join(bits))
    return lines[:cap]


def _plain_line_outline(text_lines: Sequence[str], *, max_lines: int = OUTLINE_MAX_LINES) -> List[str]:
    """Fallback line-numbered outline when structured message entries are not supplied."""
    cap = max(1, int(max_lines))
    total = len(text_lines)
    if total == 0:
        return []
    chunks = min(cap, total)
    out: List[str] = []
    for idx in range(chunks):
        lo = (idx * total) // chunks
        hi = ((idx + 1) * total) // chunks
        if lo >= hi:
            continue
        sample = ""
        for raw in text_lines[lo:hi]:
            s = one_line(raw, 60)
            if s:
                sample = s
                break
        out.append("- L%d-L%d | %s" % (lo + 1, hi, sample or "（空行）"))
    return out[:cap]


def spill_if_large(
    text: str,
    *,
    header: str = "",
    entries: Optional[Sequence[Dict[str, Any]]] = None,
    item_count: Optional[int] = None,
    footer: str = "",
    tz: Any = None,
    threshold_bytes: int = SPILL_THRESHOLD_BYTES,
    max_outline_lines: int = OUTLINE_MAX_LINES,
    spill_dir: Optional[str] = None,
) -> str:
    """Return text verbatim when UTF-8 size <= threshold_bytes; otherwise spill to a 0600 file and return outline."""
    raw_bytes = len(text.encode("utf-8"))
    if raw_bytes <= int(threshold_bytes):
        return text
    path = write_spill_file(text, spill_dir=spill_dir)
    all_lines = text.splitlines()
    total_lines = len(all_lines)
    outline = (
        build_outline(entries, tz=tz, max_lines=max_outline_lines)
        if entries
        else _plain_line_outline(all_lines, max_lines=max_outline_lines)
    )
    cap = max(1, int(max_outline_lines))
    outline = outline[:cap]

    summary_head = header.strip() if header else (one_line(all_lines[0], 120) if all_lines else "消息输出")
    count_desc = "%d 条消息，" % int(item_count) if item_count is not None else ""
    out: List[str] = [
        "%s（结果较长已落盘：%s共 %d 行 / %d 字节，超过 %d 字节阈值）"
        % (summary_head, count_desc, total_lines, raw_bytes, int(threshold_bytes)),
        "完整文件：%s" % path,
        "大纲（共 %d 段，≤ %d 行）：" % (len(outline), cap),
    ]
    out.extend(outline)
    if footer.strip():
        out.append(footer.strip())
    out.append("按行读取提示：可用 sed -n '<起始行>,<结束行>p' %s 或按行号分段读取关注区间。" % path)
    return "\n".join(out)
