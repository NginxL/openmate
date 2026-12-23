#!/usr/bin/env python3
"""Public repository boundary check for OpenMate (pure Python 3.9+ stdlib).

Verifies that added/changed files (relative to origin/main by default) contain:
1. Zero private upstream, internal organization, or non-neutral product identifiers
   (matched via irreversible SHA-256 prefix fingerprints so this script itself stays 100% neutral).
2. Zero GPL / AGPL license headers or copied copyleft boilerplate.
3. Only Python 3.9+ standard library and in-repo imports for neutral external backend and core modules.
4. Optional git commit author conformance check (--check-author).
"""

from __future__ import annotations

import argparse
import ast
import hashlib
import os
import re
import subprocess
import sys
import sysconfig
from typing import Iterable, List, Optional, Sequence, Set, Tuple

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))

# Irreversible SHA-256[:16] fingerprints of disallowed private/upstream/internal identifiers.
_BLOCKED_FINGERPRINTS: Set[str] = {
    "6c9dbc69b68c2a10",
    "5535c0be02f21797",
    "e1e26c5e3eacf965",
    "ac7a5c1f5d6bf4a3",
    "19ad800315760919",
    "1d5649c4e9550b0b",
    "c288f88c6af4a748",
    "a7a292c25b00eb7b",
    "a62fe73630a1f771",
    "5388bc10736a0eff",
    "a94b3f46fca9d197",
    "ce131cf24cd41670",
    "70b68446a30da374",
    "400a1c03a837ef71",
    "47e643d171c1d7a8",
}

_GPL_RE = re.compile(
    r"(?:GPL-3\.0|GPLv3|GNU\s+General\s+Public\s+License|AGPL-3\.0|LGPL-3\.0)",
    re.IGNORECASE,
)
_WORD_SPAN_RE = re.compile(r"[A-Za-z0-9][A-Za-z0-9_-]*")
_CAMEL_RE = re.compile(r"[A-Z]+(?=[A-Z][a-z]|\b)|[A-Z]?[a-z]+|[0-9]+")

_STDLIB_ENFORCED_PREFIXES = (
    "core/openmate_core/",
    "extensions/openmate-feishu/openmate_feishu/external/",
    "extensions/openmate-feishu/openmate_feishu/backend_select.py",
    "extensions/openmate-feishu/openmate_feishu/rich_text.py",
)
_IN_REPO_TOP_LEVEL = frozenset(("openmate_core", "openmate_feishu", "openmate_wechat"))
_TEXT_EXTS = frozenset((
    ".py", ".json", ".md", ".txt", ".sh", ".yml", ".yaml", ".toml", ".cfg", ".ini", "",
))
_EXPECTED_AUTHOR = "NginxL <8777777+NginxL@users.noreply.github.com>"


def _digest(token: str) -> str:
    return hashlib.sha256(token.encode("utf-8")).hexdigest()[:16]


def _candidate_tokens(line: str) -> Iterable[str]:
    for span in _WORD_SPAN_RE.findall(line):
        low = span.lower()
        yield low
        compact = low.replace("-", "").replace("_", "")
        if compact != low:
            yield compact
        parts: List[str] = []
        for seg in re.split(r"[-_]+", span):
            if not seg:
                continue
            subs = _CAMEL_RE.findall(seg)
            parts.extend(s.lower() for s in (subs or [seg]))
        n = len(parts)
        for i in range(n):
            yield parts[i]
            for j in range(i + 2, min(n, i + 4) + 1):
                chunk = parts[i:j]
                yield "-".join(chunk)
                yield "_".join(chunk)
                yield "".join(chunk)


def scan_text(rel_path: str, text: str, *, extra_fingerprints: Optional[Set[str]] = None) -> List[str]:
    """Scan text content and return a list of boundary violation descriptions."""
    blocked = _BLOCKED_FINGERPRINTS | (extra_fingerprints or set())
    issues: List[str] = []
    # Skip GPL regex on this scanner file itself (it declares the GPL regex).
    is_self = rel_path.replace("\\", "/") == "scripts/check_public_boundary.py"
    for lineno, line in enumerate(text.splitlines(), 1):
        if not is_self and _GPL_RE.search(line):
            issues.append("%s:%d: disallowed copyleft/GPL marker detected" % (rel_path, lineno))
        seen_line: Set[str] = set()
        for tok in _candidate_tokens(line):
            if tok in seen_line:
                continue
            seen_line.add(tok)
            h = _digest(tok)
            if h in blocked:
                issues.append("%s:%d: disallowed private/upstream identifier (fp=%s)" % (rel_path, lineno, h))
                break
    return issues


def _stdlib_modules() -> Set[str]:
    """Return top-level Python stdlib module names (works on Python 3.9 as well as 3.10+)."""
    names: Set[str] = set(sys.builtin_module_names) | {"__future__"}
    if hasattr(sys, "stdlib_module_names"):
        names |= set(sys.stdlib_module_names)
        return names
    paths = sysconfig.get_paths()
    for key in ("stdlib", "platstdlib"):
        base = paths.get(key)
        if not base or not os.path.isdir(base):
            continue
        for entry in os.listdir(base):
            if entry in ("site-packages", "dist-packages", "__pycache__", "lib-dynload"):
                continue
            full = os.path.join(base, entry)
            if entry.endswith(".py"):
                names.add(entry[:-3])
            elif os.path.isdir(full) and os.path.isfile(os.path.join(full, "__init__.py")):
                names.add(entry)
        dyn = os.path.join(base, "lib-dynload")
        if os.path.isdir(dyn):
            for entry in os.listdir(dyn):
                mod = entry.split(".", 1)[0]
                if mod:
                    names.add(mod)
    return names


def check_stdlib_only(rel_path: str, text: str) -> List[str]:
    """Verify enforced Python modules import only Python stdlib or in-repo packages."""
    norm = rel_path.replace("\\", "/")
    if not norm.endswith(".py"):
        return []
    if not any(norm == p or norm.startswith(p) for p in _STDLIB_ENFORCED_PREFIXES):
        return []
    stdlib = _stdlib_modules()
    issues: List[str] = []
    try:
        tree = ast.parse(text, filename=rel_path)
    except SyntaxError as e:
        return ["%s:%s: syntax error (%s)" % (rel_path, e.lineno or 0, e.msg)]
    for node in ast.walk(tree):
        if isinstance(node, ast.Import):
            for alias in node.names:
                top = alias.name.split(".", 1)[0]
                if top not in stdlib and top not in _IN_REPO_TOP_LEVEL:
                    issues.append("%s:%d: non-stdlib import %r" % (rel_path, node.lineno, alias.name))
        elif isinstance(node, ast.ImportFrom):
            if node.level and node.level > 0:
                continue
            if not node.module:
                continue
            top = node.module.split(".", 1)[0]
            if top not in stdlib and top not in _IN_REPO_TOP_LEVEL:
                issues.append("%s:%d: non-stdlib import from %r" % (rel_path, node.lineno, node.module))
    return issues


def _git_lines(args: Sequence[str]) -> List[str]:
    res = subprocess.run(["git", "-C", ROOT, *args], capture_output=True, text=True, check=True)
    return [line.strip() for line in res.stdout.splitlines() if line.strip()]


def changed_files(base_ref: str) -> List[str]:
    tracked = _git_lines(["diff", "--name-only", "--diff-filter=ACMR", base_ref])
    untracked = _git_lines(["ls-files", "--others", "--exclude-standard"])
    return sorted(set(tracked) | set(untracked))


def check_commit_authors(base_ref: str) -> List[str]:
    issues: List[str] = []
    try:
        lines = _git_lines(["log", "--format=%H %an <%ae>", "%s..HEAD" % base_ref])
    except subprocess.CalledProcessError:
        return issues
    for line in lines:
        sha, _, author = line.partition(" ")
        if author != _EXPECTED_AUTHOR:
            issues.append("commit %s has unexpected author %r (expected %r)" % (sha[:8], author, _EXPECTED_AUTHOR))
    return issues


def main(argv: Sequence[str]) -> int:
    ap = argparse.ArgumentParser(description="Check public repository isolation boundary.")
    ap.add_argument("--base", default="origin/main", help="Git base ref to diff against (default: origin/main)")
    ap.add_argument("--check-author", action="store_true", help="Also verify commit authors since --base")
    ap.add_argument("--extra-terms-file", default="", help="Optional local file of extra forbidden terms (one per line)")
    ap.add_argument("files", nargs="*", help="Explicit repo-relative paths to scan (default: changed + untracked)")
    args = ap.parse_args(argv)

    extra_fp: Set[str] = set()
    if args.extra_terms_file:
        with open(args.extra_terms_file, encoding="utf-8") as f:
            for raw in f:
                term = raw.strip().lower()
                if term and not term.startswith("#"):
                    extra_fp.add(_digest(term))

    targets = list(args.files) if args.files else changed_files(args.base)
    issues: List[str] = []
    scanned = 0
    for rel in targets:
        full = os.path.join(ROOT, rel)
        if not os.path.isfile(full):
            continue
        _, ext = os.path.splitext(rel)
        if ext.lower() not in _TEXT_EXTS:
            continue
        try:
            with open(full, encoding="utf-8") as f:
                content = f.read()
        except UnicodeDecodeError:
            continue
        scanned += 1
        issues.extend(scan_text(rel, content, extra_fingerprints=extra_fp))
        issues.extend(check_stdlib_only(rel, content))

    if args.check_author:
        issues.extend(check_commit_authors(args.base))

    if issues:
        for item in issues:
            sys.stderr.write("BOUNDARY FAIL: %s\n" % item)
        sys.stderr.write("Checked %d file(s), found %d issue(s).\n" % (scanned, len(issues)))
        return 1

    print("Public boundary check passed: %d file(s) scanned, 0 violations." % scanned)
    return 0


if __name__ == "__main__":
    sys.exit(main(sys.argv[1:]))
