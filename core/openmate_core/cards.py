"""Structured /agent replies for platforms that send pictures and plain text."""

import json
import logging
import re
import stat
import subprocess
import sys
import tempfile
import threading
from contextlib import ExitStack, contextmanager
from hashlib import sha256
from pathlib import Path
from typing import Dict, List, Tuple

from . import images, markup
from .wire import RPCError

log = logging.getLogger("openmate.cards")

REPLY_WORDS = ("要回复的内容。可以用 Markdown 排版：**粗体**、[文字](https://地址)、列表（- 或 1.）、"
               "行内代码、围栏代码块、# 标题和 > 引用，空一行另起一段。有结构的长内容会排成一张图片，"
               "先发摘要；短内容按纯文字发。进度、自动代答和已带 image 的回复请用纯文字。")


def enabled(app) -> bool:
    return (getattr(app.platform, "render_cards", False)
            and getattr(app.backend, "can_send_images", False)
            and not getattr(app.backend, "can_format", False))


LISTS = ("bullets", "numbers")
LIST_LEVELS = 4  # a nested list is drawn this many levels deep at most (deeper items as the deepest)
_WRITTEN_NUMBER = re.compile(r"[ \t]*(\d{1,9})([.)])")
_WRITTEN_BULLET = re.compile(r"[ \t]*([-*+•])")


def _lead(text: str, at: int) -> str:
    """The whitespace a list item's line starts with (at: where the item's words start in the text)."""
    line = text[text.rfind("\n", 0, at) + 1:at]
    return line[:len(line) - len(line.lstrip(" \t"))]


def _list_levels(text: str, blocks: List[markup.Block]) -> Dict[int, Tuple[int, List[Tuple[int, int]]]]:
    """The list blocks' items nested by indentation: {block's index: (its list, [(level, number), …] per item)}; its
    list: the index of the list's first block; number: an ordered item's, as written for the first item of a block
    (the parser's own numbering), counted on within it (0 for a bullet). The parser makes an indented item one more
    item of its list, and an indented item of the other kind a list of its own: adjacent list blocks are one list here
    (only line breaks between them; a blank line too when the later one is indented as far as the words of the list's
    latest first-level item, so it is inside that item, or the list so far nests and the later one goes on at its first
    level with that level's kind and marks: the same bullet, or the same mark after its numbers), each item as deep as its indentation
    among those above it. Each depth counts on its own, also past LIST_LEVELS (drawn as the deepest)."""
    out: Dict[int, Tuple[int, List[Tuple[int, int]]]] = {}
    prev, nested, head = -1, False, -1
    inside = 0  # where the words of the list's latest first-level item start: an item indented as far is inside it
    mark = ""  # how the list's first level is marked: what follows its numbers ("." or ")"), or its bullet

    def delimiter(at: int) -> str:
        start = text.rfind("\n", 0, at) + 1
        written = _WRITTEN_NUMBER.match(text, start)
        if written:
            return written.group(2)
        bullet = _WRITTEN_BULLET.match(text, start)
        return bullet.group(1) if bullet else ""
    stack: List[int] = []  # the indentation of each level open
    lists: Dict[int, Tuple[bool, int]] = {}  # level → (ordered, the next number) of the list open there
    for i, block in enumerate(blocks):
        if block.kind not in LISTS:
            continue
        ordered = block.kind == "numbers"
        gap = text[blocks[prev].end:block.start] if prev == i - 1 and prev >= 0 else "x"
        first = len(_lead(text, block.lines[0][1]).expandtabs(4)) if block.lines else 0
        top = stack[0] if stack else 0
        same = lists.get(0, (None,))[0] == ordered and delimiter(block.lines[0][1]) == mark
        if gap.strip() or (gap.count("\n") > 1 and first < inside and not (nested and first <= top and same)):
            stack, lists, nested, head, inside, mark = [], {}, False, i, 0, ""  # a list of its own
        prev = i
        levels: List[Tuple[int, int]] = []
        out[i] = (head, levels)
        for j, (words, at) in enumerate(block.lines):
            indent = len(_lead(text, at).expandtabs(4))
            while stack and indent < stack[-1]:
                stack.pop()
            if not stack or indent > stack[-1]:
                stack.append(indent)
            depth = len(stack) - 1
            nested = nested or depth > 0
            if not depth:
                inside = len(text[text.rfind("\n", 0, at) + 1:at].expandtabs(4))
                mark = delimiter(at)
            for deeper in [k for k in lists if k > depth]:
                del lists[deeper]
            number = 0
            if ordered:
                going = depth in lists and lists[depth][0]
                written = None if going and j else _WRITTEN_NUMBER.match(text, text.rfind("\n", 0, at) + 1)
                if written:
                    number = int(written.group(1))
                else:
                    number = lists[depth][1] if going else block.number
            lists[depth] = (ordered, number + 1)
            levels.append((min(depth, LIST_LEVELS - 1), number))
    return out


def _should_render(text: str, blocks: List[markup.Block]) -> bool:
    """The caller has already checked that the answer uses the Markdown subset."""
    return (len(text) > 200 or any(b.kind in ("heading", "quote", "code") for b in blocks)
            or sum(len(b.lines) for b in blocks if b.kind in LISTS) >= 3
            or sum(b.kind == "paragraph" for b in blocks) >= 3)


def _words(run: markup.Run) -> str:
    return run.words + " " + run.url if run.kind == "link" else run.words


def _plain_block(text: str, block: markup.Block, levels: List[Tuple[int, int]] = ()) -> str:
    if block.kind == "code":
        return block["body"]
    lines = ["".join(_words(r) for r in line) for line in block.runs()]
    if block.kind == "bullets":
        lines = ["• " + line for line in lines]
    elif block.kind == "numbers":
        source = text[block.start:block.end].split("\n")
        lines = [original.split(maxsplit=1)[0] + " " + line for original, line in zip(source, lines)]
    if levels:  # a nested item indented, two spaces a level
        lines = ["  " * level + line for line, (level, _) in zip(lines, levels)]
    return "\n".join(lines)


def _plain_gap(gap: str) -> str:
    # A lone > has no words and is omitted by the block parser.
    return "\n".join(line for line in gap.split("\n") if not markup.QUOTE.fullmatch(line))


def plain_text(text: str, blocks: List[markup.Block]) -> str:
    parts, end = [], 0
    nesting = _list_levels(text, blocks)
    for i, block in enumerate(blocks):
        levels = nesting[i][1] if i in nesting else []
        parts.extend((_plain_gap(text[end:block.start]), _plain_block(text, block, levels)))
        end = block.end
    parts.append(_plain_gap(text[end:]))
    return "".join(parts)


def _summary(text: str, blocks: List[markup.Block]) -> str:
    first = next((b for b in blocks if b.kind == "paragraph"), blocks[0])
    words = " ".join(_plain_block(text, first).split())
    if len(words) > 80:
        words = words[:79] + "…"
    return words + "（全文见下图）"


WIDTH = 600


def to_document(text: str, blocks: List[markup.Block], mark: str = "") -> dict:
    """The renderer receives plain text and explicit styles for each block and run. Adjacent list blocks are one list
    (_list_levels): its items say how deep they are (level, when nested) and whether they are numbered (ordered, when
    not as the list's first item)."""
    out = []
    nesting = _list_levels(text, blocks)
    lists: Dict[int, dict] = {}  # a list (its first block's index) → its block in the document
    for i, block in enumerate(blocks):
        kind = block.kind
        if kind == "code":
            out.append({"kind": kind, "text": block["body"]})
            continue
        lines = [[{"text": run.words, "bold": run.bold, "code": run.kind == "code",
                   **({"url": run.url} if run.url else {})} for run in line]
                 for line in block.runs()]
        if kind == "heading":
            level = min(3, len(text[block.start:block.lines[0][1]].strip()))
            out.append({"kind": "title" if not out and level <= 2 else kind, "level": level, "runs": lines[0]})
        elif kind == "paragraph" and len(lines) == 1:
            runs = lines[0]
            words = "".join(run["text"] for run in runs).strip()
            if 0 < len(words) <= 30 and len(words.splitlines()) == 1 and all(
                run["bold"] or not run["text"].strip() for run in runs
            ):
                out.append({"kind": "heading", "level": 3, "runs": runs})
            else:
                out.append({"kind": kind, "lines": lines})
        elif kind in LISTS:
            head, levels = nesting[i]
            if head not in lists:
                lists[head] = {"kind": kind, "items": []}
                out.append(lists[head])
            target = lists[head]
            ordered = kind == "numbers"
            for runs, (level, number) in zip(lines, levels):
                item = {"marker": str(number) if ordered else "•", "runs": runs}
                if level:
                    item["level"] = level
                if ordered != (target["kind"] == "numbers"):
                    item["ordered"] = ordered
                target["items"].append(item)
        else:
            out.append({"kind": kind, "lines": lines})
    return {"width": WIDTH, "mark": mark, "blocks": out}


XCRUN = "/usr/bin/xcrun"
_COMPILE_LOCK = threading.Lock()
_SWIFT = r"""
import AppKit

struct CardDocument: Decodable {
    let width: Int
    let mark: String
    let blocks: [Block]
}

struct Block: Decodable {
    enum Kind: String, Decodable { case title, heading, paragraph, bullets, numbers, quote, code }

    let kind: Kind
    let level: Int?
    let runs: [Run]?
    let lines: [[Run]]?
    let items: [ListItem]?
    let text: String?
}

struct Run: Decodable {
    let text: String
    let bold: Bool
    let code: Bool
    let url: String?
}

struct ListItem: Decodable {
    let marker: String
    let runs: [Run]
    let level: Int?  // nested this deep (0: the list's own level)
    let ordered: Bool?  // numbered or not, when not as the list's kind says
}

func color(_ rgb: UInt32) -> NSColor {
    return NSColor(srgbRed: CGFloat((rgb >> 16) & 255) / 255, green: CGFloat((rgb >> 8) & 255) / 255,
                   blue: CGFloat(rgb & 255) / 255, alpha: 1)
}

func bodyFont(_ size: CGFloat, weight: NSFont.Weight = .regular) -> NSFont {
    if weight == .bold, let bold = NSFont(name: "PingFangSC-Bold", size: size) {
        return bold
    }
    let face = weight == .regular ? "PingFangSC-Regular" : "PingFangSC-Semibold"
    return NSFont(name: face, size: size) ?? .systemFont(ofSize: size, weight: weight)
}

let sRGB = CGColorSpace(name: CGColorSpace.sRGB)!
let canvas = color(0xF0EEE6)
let cardBackground = color(0xFAF9F5)
let border = color(0xE3E1D8)
let ink = color(0x141413)
let secondary = color(0x3D3D3A)
let urlInk = color(0x5E5D59)
let footerInk = color(0x87867F)
let accentText = color(0xB85432)
let accent = color(0xD97757)
let badgeBackground = color(0xFAF0ED)
let badgeBorder = color(0xF2C4B3)
let inlineBackground = color(0xEDEBE3)
let titleFace = "STSongti-SC-Black"  // a serif display title over sans body, as on anthropic.com; falls back to bold PingFang
let body = bodyFont(18)
let bodyStrong = bodyFont(18, weight: .semibold)
let urlFont = bodyFont(16)
let codeFont = NSFont.monospacedSystemFont(ofSize: 16, weight: .regular)
let codeStrong = NSFont.monospacedSystemFont(ofSize: 16, weight: .semibold)
let badgeFont = NSFont.monospacedDigitSystemFont(ofSize: 13, weight: .semibold)
let paragraphGap: CGFloat = 12
// Keep manual line breaks in one TextKit paragraph, including inside padded blocks.
let lineBreak = "\u{2028}"

func styled(_ words: String, font: NSFont, ink: NSColor) -> NSAttributedString {
    return NSAttributedString(string: words, attributes: [.font: font, .foregroundColor: ink])
}

func paddedBlock(horizontal: CGFloat, vertical: CGFloat, after: CGFloat) -> NSTextBlock {
    let table = NSTextTable()
    table.numberOfColumns = 1
    // not .fixed: the macOS 27 SDK's new name, which Xcode 26 (SDK 26) cannot compile; SDK 27 still takes this one
    table.layoutAlgorithm = .fixedLayoutAlgorithm
    table.setValue(100, type: .percentageValueType, for: .width)
    let cell = NSTextTableBlock(table: table, startingRow: 0, rowSpan: 1, startingColumn: 0, columnSpan: 1)
    for edge: NSRectEdge in [.minX, .maxX] {
        cell.setWidth(horizontal, type: .absoluteValueType, for: .padding, edge: edge)
    }
    for edge: NSRectEdge in [.minY, .maxY] {
        cell.setWidth(vertical, type: .absoluteValueType, for: .padding, edge: edge)
    }
    // TextKit absorbs paragraphSpacing inside cells. Reserve the gap outside the panel.
    cell.setWidth(after, type: .absoluteValueType, for: .margin, edge: .maxY)
    return cell
}

enum Decoration {
    case panel(NSTextBlock, Block.Kind)
    case titleRule
    case section
    case bullet(Int, CGFloat)  // its level, where its marker starts
    case number(String, CGFloat, CGFloat)  // its marker, the badge's width, where it starts
    case inlineCode
    case footer
}

struct PosterText {
    let text = NSMutableAttributedString(string: "")
    var decorations: [(NSRange, Decoration)] = []

    mutating func appendLines(_ lines: [[Run]], font: NSFont = body, baseInk: NSColor = ink,
                              heading: Bool = false, isTitle: Bool = false) {
        for (index, line) in lines.enumerated() {
            if index > 0 {
                text.append(styled(lineBreak, font: font, ink: baseInk))
            }
            for run in line {
                let start = text.length
                let heavy = heading || run.bold
                let face = run.code ? (heavy ? codeStrong : codeFont) : (run.bold && !heading ? bodyStrong : font)
                let runInk = run.url != nil || (isTitle && run.code) ? accentText : baseInk
                text.append(styled(run.text, font: face, ink: runInk))
                if run.code {
                    decorations.append((NSRange(location: start, length: text.length - start), .inlineCode))
                }
                if let url = run.url, url != run.text {
                    text.append(styled(" " + url, font: urlFont, ink: urlInk))
                }
            }
        }
    }

    func finishParagraph(from start: Int, font: NSFont = body, after: CGFloat = 0, before: CGFloat = 0,
                         indent: CGFloat = 0, cell: NSTextBlock? = nil,
                         alignment: NSTextAlignment = .natural) -> NSRange {
        text.append(NSAttributedString(string: "\n", attributes: [.font: font]))
        let style = NSMutableParagraphStyle()
        style.minimumLineHeight = ceil(font.pointSize * 1.45)
        style.paragraphSpacing = after
        style.paragraphSpacingBefore = before
        style.firstLineHeadIndent = indent
        style.headIndent = indent
        style.alignment = alignment
        if let cell = cell {
            style.textBlocks = [cell]
        }
        let range = NSRange(location: start, length: text.length - start)
        text.addAttribute(.paragraphStyle, value: style, range: range)
        return range
    }

    mutating func appendList(_ items: [ListItem], ordered: Bool, after: CGFloat) {
        let markerAttributes: [NSAttributedString.Key: Any] = [.font: badgeFont]
        let badgeWidth = max(24, ceil(items.filter { $0.ordered ?? ordered }
            .map { ($0.marker as NSString).size(withAttributes: markerAttributes).width }.max() ?? 0) + 10)
        // A nested item's marker starts where the words of the item above it at the level above start.
        var wordsAt: [CGFloat] = []  // per level open: where the latest item's words start
        for (index, item) in items.enumerated() {
            let level = min(max(item.level ?? 0, 0), wordsAt.count)
            let isOrdered = item.ordered ?? ordered
            let markerAt: CGFloat = level == 0 ? 0 : wordsAt[level - 1]
            let indent = markerAt + (isOrdered ? badgeWidth + 10 : 20)
            wordsAt.removeSubrange(level...)
            wordsAt.append(indent)
            let start = text.length
            appendLines([item.runs])
            let gap = index == items.count - 1 ? after : 4
            let range = finishParagraph(from: start, after: gap, indent: indent)
            decorations.append((range, isOrdered ? .number(item.marker, badgeWidth, markerAt) : .bullet(level, markerAt)))
        }
    }

    init(_ document: CardDocument) {
        for (index, block) in document.blocks.enumerated() {
            let hasNext = index < document.blocks.count - 1 || !document.mark.isEmpty
            let after = hasNext ? paragraphGap : 0
            let start = text.length
            switch block.kind {
            case .title, .heading:
                guard let level = block.level, (1...3).contains(level), let runs = block.runs else { exit(2) }
                let size: CGFloat = [26, 22, 19][level - 1]
                let isTitle = block.kind == .title
                let font = (isTitle ? NSFont(name: titleFace, size: size) : nil) ?? bodyFont(size, weight: .bold)
                appendLines([runs], font: font, heading: true, isTitle: isTitle)
                if isTitle {
                    let range = finishParagraph(from: start, font: font, after: hasNext ? 36 : 16)
                    decorations.append((range, .titleRule))
                } else {
                    let range = finishParagraph(from: start, font: font, after: hasNext ? 8 : 0,
                                                before: index > 0 ? 6 : 0, indent: level == 1 ? 0 : 14)
                    if level >= 2 {
                        decorations.append((range, .section))
                    }
                }
            case .paragraph:
                guard let lines = block.lines else { exit(2) }
                appendLines(lines)
                _ = finishParagraph(from: start, after: after)
            case .bullets, .numbers:
                guard let items = block.items else { exit(2) }
                appendList(items, ordered: block.kind == .numbers, after: after)
            case .quote, .code:
                // Record the background before any inline-code backgrounds in this panel.
                let decorationIndex = decorations.count
                let isCode = block.kind == .code
                let font = isCode ? codeFont : body
                if isCode {
                    guard let words = block.text else { exit(2) }
                    text.append(styled(words.replacingOccurrences(of: "\n", with: lineBreak), font: font, ink: ink))
                } else {
                    guard let lines = block.lines else { exit(2) }
                    appendLines(lines, baseInk: secondary)
                }
                let cell = paddedBlock(horizontal: 18, vertical: 12, after: after)
                let range = finishParagraph(from: start, font: font, cell: cell)
                decorations.insert((range, .panel(cell, block.kind)), at: decorationIndex)
            }
        }
        if !document.mark.isEmpty {
            let font = bodyFont(13)
            let start = text.length
            text.append(styled(document.mark, font: font, ink: footerInk))
            decorations.append((finishParagraph(from: start, font: font, before: 16, alignment: .center), .footer))
        }
    }
}

func rounded(_ rect: CGRect, radius: CGFloat) -> CGPath {
    return CGPath(roundedRect: rect, cornerWidth: radius, cornerHeight: radius, transform: nil)
}

func fill(_ cg: CGContext, _ rect: CGRect, radius: CGFloat, ink: NSColor, border: NSColor? = nil) {
    cg.setFillColor(ink.cgColor)
    cg.addPath(rounded(rect, radius: radius))
    cg.fillPath()
    if let border = border {
        cg.setStrokeColor(border.cgColor)
        cg.setLineWidth(1)
        cg.addPath(rounded(rect.insetBy(dx: 0.5, dy: 0.5), radius: radius - 0.5))
        cg.strokePath()
    }
}

func drawDecorations(_ decorations: [(NSRange, Decoration)], layout: NSLayoutManager, container: NSTextContainer,
                     cg: CGContext, origin: CGPoint) {
    let width = container.containerSize.width
    for (characters, decoration) in decorations {
        let glyphs = layout.glyphRange(forCharacterRange: characters, actualCharacterRange: nil)
        guard glyphs.length > 0 else { continue }
        switch decoration {
        case let .panel(cell, kind):
            var rect = layout.boundsRect(for: cell, at: glyphs.location, effectiveRange: nil)
                .offsetBy(dx: origin.x, dy: origin.y)
            rect.size.height -= cell.width(for: .margin, edge: .maxY)
            fill(cg, rect, radius: 12, ink: canvas, border: kind == .code ? border : nil)
            if kind == .quote {
                let rule = CGRect(x: rect.minX + 4, y: rect.minY + 8, width: 4, height: rect.height - 16)
                fill(cg, rule, radius: 2, ink: accent)
            }
        case .titleRule:
            let lastLine = layout.lineFragmentUsedRect(forGlyphAt: NSMaxRange(glyphs) - 1, effectiveRange: nil)
            let rule = CGRect(x: origin.x, y: origin.y + lastLine.maxY + 8, width: 36, height: 4)
            fill(cg, rule, radius: 2, ink: accent)
        case .section:
            let bounds = layout.boundingRect(forGlyphRange: glyphs, in: container)
            let rule = CGRect(x: origin.x, y: origin.y + bounds.minY + 4, width: 4, height: max(4, bounds.height - 8))
            fill(cg, rule, radius: 2, ink: accent)
        case .bullet, .number:
            let firstLine = layout.lineFragmentUsedRect(forGlyphAt: glyphs.location, effectiveRange: nil)
            let middle = origin.y + firstLine.midY
            if case let .number(marker, width, at) = decoration {
                let x = origin.x + at
                let badge = CGRect(x: x, y: middle - 12, width: width, height: 24)
                fill(cg, badge, radius: 12, ink: badgeBackground, border: badgeBorder)
                let label = styled(marker, font: badgeFont, ink: accentText)
                let size = label.size()
                label.draw(at: CGPoint(x: x + (width - size.width) / 2, y: middle - size.height / 2))
            } else if case let .bullet(level, at) = decoration {
                // a dot, then a ring, then a small square, as a level goes deeper
                let x = origin.x + at
                switch level {
                case 0:
                    fill(cg, CGRect(x: x + 3, y: middle - 3, width: 6, height: 6), radius: 3, ink: accent)
                case 1:
                    cg.saveGState()
                    cg.setStrokeColor(accent.cgColor)
                    cg.setLineWidth(1.5)
                    cg.strokeEllipse(in: CGRect(x: x + 3.75, y: middle - 2.25, width: 4.5, height: 4.5))
                    cg.restoreGState()
                default:
                    fill(cg, CGRect(x: x + 3.5, y: middle - 2.5, width: 5, height: 5), radius: 1, ink: accent)
                }
            }
        case .inlineCode:
            layout.enumerateEnclosingRects(forGlyphRange: glyphs, withinSelectedGlyphRange: NSRange(location: NSNotFound, length: 0),
                                           in: container) { rect, _ in
                let background = rect.offsetBy(dx: origin.x, dy: origin.y).insetBy(dx: -2, dy: 3)
                fill(cg, background, radius: 4, ink: inlineBackground)
            }
        case .footer:
            let usedLine = layout.lineFragmentUsedRect(forGlyphAt: glyphs.location, effectiveRange: nil)
            cg.setFillColor(border.cgColor)
            cg.fill(CGRect(x: origin.x, y: origin.y + usedLine.minY - 9, width: width, height: 1))
        }
    }
}

let gutter: CGFloat = 20
let inset = gutter + 28
let maxSide = 8192
let maxPixels = 16_777_216
guard CommandLine.arguments.count == 2,
      let document = try? JSONDecoder().decode(CardDocument.self, from: FileHandle.standardInput.readDataToEndOfFile()),
      document.width > Int(2 * inset), document.width <= maxSide / 2 else { exit(2) }

let poster = PosterText(document)
guard !poster.text.string.trimmingCharacters(in: .whitespacesAndNewlines).isEmpty else { exit(2) }
let storage = NSTextStorage(attributedString: poster.text)
let layout = NSLayoutManager()
let width = CGFloat(document.width)
let container = NSTextContainer(containerSize: NSSize(width: width - 2 * inset, height: .greatestFiniteMagnitude))
container.lineFragmentPadding = 0
layout.addTextContainer(container)
storage.addLayoutManager(layout)
layout.ensureLayout(for: container)
let glyphs = layout.glyphRange(for: container)
// The final paragraph terminator creates a blank TextKit line that needs no space on the poster.
let bottom = layout.extraLineFragmentTextContainer === container
    ? layout.extraLineFragmentRect.minY : layout.usedRect(for: container).maxY
let height = ceil(bottom + 2 * inset)
guard height.isFinite, let scale = [3, 2].first(where: { scale in
    let pixelWidth = document.width * scale
    let pixelHeight = height * CGFloat(scale)
    return pixelWidth <= maxSide && pixelHeight <= CGFloat(min(maxSide, maxPixels / pixelWidth))
}) else { exit(3) }

guard let cg = CGContext(data: nil, width: document.width * scale, height: Int(height) * scale,
                         bitsPerComponent: 8, bytesPerRow: 0, space: sRGB,
                         bitmapInfo: CGImageAlphaInfo.noneSkipLast.rawValue) else { exit(2) }
NSGraphicsContext.saveGraphicsState()
NSGraphicsContext.current = NSGraphicsContext(cgContext: cg, flipped: true)
cg.translateBy(x: 0, y: height * CGFloat(scale))
cg.scaleBy(x: CGFloat(scale), y: -CGFloat(scale))

cg.setFillColor(canvas.cgColor)
cg.fill(CGRect(x: 0, y: 0, width: width, height: height))
let card = CGRect(x: gutter, y: gutter, width: width - 2 * gutter, height: height - 2 * gutter)
fill(cg, card, radius: 24, ink: cardBackground, border: border)

let origin = CGPoint(x: inset, y: inset)
drawDecorations(poster.decorations, layout: layout, container: container, cg: cg, origin: origin)
layout.drawGlyphs(forGlyphRange: glyphs, at: origin)
NSGraphicsContext.restoreGraphicsState()

guard let image = cg.makeImage(),
      let png = NSBitmapImageRep(cgImage: image).representation(using: .png, properties: [:]) else { exit(2) }
guard png.count <= 10 * 1024 * 1024 else { exit(3) }
do {
    try png.write(to: URL(fileURLWithPath: CommandLine.arguments[1]))
} catch {
    exit(2)
}
"""


class RenderError(Exception):
    pass


def _run(argv: list, folder: Path, timeout: int, data: bytes = b"") -> int:
    return subprocess.run(argv, input=data, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL,
                          cwd=folder, env={"PATH": "/usr/bin:/bin", "TMPDIR": str(folder)},
                          timeout=timeout).returncode


def _renderer(cache: Path) -> Path:
    src = _SWIFT.encode("utf-8")
    binary = cache / ("render-" + sha256(src).hexdigest())
    with _COMPILE_LOCK:
        if binary.is_symlink():
            raise RenderError("renderer cache entry is a symbolic link")
        if binary.is_file():
            return binary
        # Only publish a complete binary. Another process can read the cache while this one builds.
        with tempfile.TemporaryDirectory(prefix="build-", dir=cache) as work:
            work = Path(work)
            source = work / "render.swift"
            source.write_bytes(src)
            built = work / "render"
            try:
                status = _run([XCRUN, "--no-cache", "swiftc", "-O", "-module-cache-path", str(work / "modules"),
                               str(source), "-o", str(built)], work, 120)
            except subprocess.TimeoutExpired:
                raise RenderError("Swift compilation timed out") from None
            if status != 0:
                raise RenderError("Swift compilation failed (exit %d)" % status)
            built.replace(binary)
    return binary


def render(document: dict, path: Path, cache: Path) -> None:
    binary = _renderer(cache)
    data = json.dumps(document, ensure_ascii=False).encode("utf-8")
    try:
        status = _run([str(binary), str(path)], path.parent, 20, data)
    except subprocess.TimeoutExpired:
        raise RenderError("rendering timed out") from None
    if status == 3:
        raise RenderError("image exceeds the height or size limit")
    if status != 0:
        raise RenderError("renderer failed (exit %d)" % status)


@contextmanager
def reply(text: str, data_dir: str, mark: str = ""):
    """Text to send first, an optional checked picture, and its full text for a rejected image send."""
    if not markup.formatted(text):
        yield text, None, ""
        return
    blocks = markup.blocks(text)
    fulltext = plain_text(text, blocks)
    if not _should_render(text, blocks):
        yield fulltext, None, ""
        return

    with ExitStack() as files:
        try:
            if sys.platform != "darwin":
                raise RenderError("macOS is required")
            if not data_dir:
                raise RenderError("extension data directory is unavailable")
            cache = Path(data_dir).resolve() / "agent-cards"
            cache.mkdir(mode=0o700, exist_ok=True)
            mode = cache.lstat().st_mode
            if not stat.S_ISDIR(mode) or stat.S_IMODE(mode) != 0o700:
                raise RenderError("renderer cache is not private")
            work = files.enter_context(tempfile.TemporaryDirectory(prefix="reply-", dir=cache))
            path = Path(work) / "reply.png"
            render(to_document(text, blocks, mark), path, cache)
            if path.lstat().st_size > images.IMAGE_MOST:
                raise RenderError("PNG exceeds the size limit")
            picture = images.take(str(path), work, source_dir=work)
        except RenderError as e:
            log.warning("an /agent reply card fell back to text: %s", e)
        except RPCError:
            log.warning("an /agent reply card fell back to text: picture could not be validated")
        except Exception as e:
            log.warning("an /agent reply card fell back to text: %s", type(e).__name__)
        else:
            yield _summary(text, blocks), picture, fulltext
            return
    yield fulltext, None, ""
