"""Structured /agent replies for platforms that send pictures and plain text."""

import json
import logging
import stat
import subprocess
import sys
import tempfile
import threading
from contextlib import ExitStack, contextmanager
from hashlib import sha256
from pathlib import Path
from typing import List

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


def _should_render(text: str, blocks: List[markup.Block]) -> bool:
    """The caller has already checked that the answer uses the Markdown subset."""
    return (len(text) > 200 or any(b.kind in ("heading", "quote", "code") for b in blocks)
            or sum(len(b.lines) for b in blocks if b.kind in LISTS) >= 3
            or sum(b.kind == "paragraph" for b in blocks) >= 3)


def _words(run: markup.Run) -> str:
    return run.words + " " + run.url if run.kind == "link" else run.words


def _plain_block(text: str, block: markup.Block) -> str:
    if block.kind == "code":
        return block["body"]
    lines = ["".join(_words(r) for r in line) for line in block.runs()]
    if block.kind == "bullets":
        lines = ["• " + line for line in lines]
    elif block.kind == "numbers":
        source = text[block.start:block.end].split("\n")
        lines = [original.split(maxsplit=1)[0] + " " + line for original, line in zip(source, lines)]
    return "\n".join(lines)


def _plain_gap(gap: str) -> str:
    # A lone > has no words and is omitted by the block parser.
    return "\n".join(line for line in gap.split("\n") if not markup.QUOTE.fullmatch(line))


def plain_text(text: str, blocks: List[markup.Block]) -> str:
    parts, end = [], 0
    for block in blocks:
        parts.extend((_plain_gap(text[end:block.start]), _plain_block(text, block)))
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
    """The renderer receives plain text and explicit styles for each block and run."""
    out = []
    for block in blocks:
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
            items = [{"marker": "•" if kind == "bullets" else str(block.number + i), "runs": runs}
                     for i, runs in enumerate(lines)]
            out.append({"kind": kind, "items": items})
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
let white = color(0xffffff)
let ink = color(0x1f2433)
let accent = color(0x2f4fd8)
let accentGradient = [color(0x4c6ef5), color(0x3b5bdb)]
let paleAccent = color(0xeef2ff)
let quoteInk = color(0x374151)
let codeInk = color(0xe9edf8)
let inlineBackground = color(0xf0f2f6)
let urlInk = color(0x52617c)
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
    table.layoutAlgorithm = .fixed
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
    case section
    case bullet
    case number(String, CGFloat)
    case inlineCode
    case footer
}

struct PosterText {
    let text = NSMutableAttributedString(string: "")
    var decorations: [(NSRange, Decoration)] = []

    mutating func appendLines(_ lines: [[Run]], font: NSFont = body, baseInk: NSColor = ink,
                              heading: Bool = false, banner: Bool = false) {
        for (index, line) in lines.enumerated() {
            if index > 0 {
                text.append(styled(lineBreak, font: font, ink: baseInk))
            }
            for run in line {
                let start = text.length
                let heavy = heading || run.bold
                let face = run.code ? (heavy ? codeStrong : codeFont) : (run.bold && !heading ? bodyStrong : font)
                let runInk = banner ? (run.code ? accent : white) : (run.url != nil || run.bold && !heading ? accent : baseInk)
                text.append(styled(run.text, font: face, ink: runInk))
                if run.code {
                    decorations.append((NSRange(location: start, length: text.length - start), .inlineCode))
                }
                if let url = run.url, url != run.text {
                    text.append(styled(" " + url, font: urlFont, ink: banner ? paleAccent : urlInk))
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
        let badgeWidth = max(24, ceil(items.map { ($0.marker as NSString).size(withAttributes: markerAttributes).width }
            .max() ?? 0) + 10)
        for (index, item) in items.enumerated() {
            let start = text.length
            appendLines([item.runs])
            let gap = index == items.count - 1 ? after : 4
            let range = finishParagraph(from: start, after: gap, indent: ordered ? badgeWidth + 10 : 20)
            decorations.append((range, ordered ? .number(item.marker, badgeWidth) : .bullet))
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
                let font = bodyFont([26, 22, 19][level - 1], weight: .bold)
                let banner = block.kind == .title
                appendLines([runs], font: font, baseInk: level == 1 ? ink : accent, heading: true, banner: banner)
                if banner {
                    let cell = paddedBlock(horizontal: 20, vertical: 14, after: hasNext ? 20 : 0)
                    let range = finishParagraph(from: start, font: font, cell: cell)
                    decorations.insert((range, .panel(cell, .title)), at: 0)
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
                    text.append(styled(words.replacingOccurrences(of: "\n", with: lineBreak), font: font, ink: codeInk))
                } else {
                    guard let lines = block.lines else { exit(2) }
                    appendLines(lines, baseInk: quoteInk)
                }
                let cell = paddedBlock(horizontal: 18, vertical: 12, after: after)
                let range = finishParagraph(from: start, font: font, cell: cell)
                decorations.insert((range, .panel(cell, block.kind)), at: decorationIndex)
            }
        }
        if !document.mark.isEmpty {
            let font = bodyFont(13)
            let start = text.length
            text.append(styled(document.mark, font: font, ink: urlInk))
            decorations.append((finishParagraph(from: start, font: font, before: 16, alignment: .center), .footer))
        }
    }
}

func rounded(_ rect: CGRect, radius: CGFloat) -> CGPath {
    return CGPath(roundedRect: rect, cornerWidth: radius, cornerHeight: radius, transform: nil)
}

func fill(_ cg: CGContext, _ rect: CGRect, radius: CGFloat, ink: NSColor) {
    cg.setFillColor(ink.cgColor)
    cg.addPath(rounded(rect, radius: radius))
    cg.fillPath()
}

func gradient(_ cg: CGContext, colors: [NSColor], from: CGPoint, to: CGPoint) {
    let gradient = CGGradient(colorsSpace: sRGB, colors: colors.map(\.cgColor) as CFArray, locations: nil)!
    cg.drawLinearGradient(gradient, start: from, end: to, options: [])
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
            if kind == .title {
                cg.saveGState()
                cg.addPath(rounded(rect, radius: 14))
                cg.clip()
                gradient(cg, colors: accentGradient, from: CGPoint(x: rect.minX, y: rect.midY),
                         to: CGPoint(x: rect.maxX, y: rect.midY))
                cg.restoreGState()
            } else {
                fill(cg, rect, radius: 12, ink: kind == .code ? ink : paleAccent)
                if kind == .quote {
                    let rule = CGRect(x: rect.minX + 4, y: rect.minY + 8, width: 4, height: rect.height - 16)
                    fill(cg, rule, radius: 2, ink: accent)
                }
            }
        case .section:
            let bounds = layout.boundingRect(forGlyphRange: glyphs, in: container)
            let rule = CGRect(x: origin.x, y: origin.y + bounds.minY + 4, width: 4, height: max(4, bounds.height - 8))
            fill(cg, rule, radius: 2, ink: accent)
        case .bullet, .number:
            let firstLine = layout.lineFragmentUsedRect(forGlyphAt: glyphs.location, effectiveRange: nil)
            let middle = origin.y + firstLine.midY
            if case let .number(marker, width) = decoration {
                fill(cg, CGRect(x: origin.x, y: middle - 12, width: width, height: 24), radius: 12, ink: accent)
                let label = styled(marker, font: badgeFont, ink: white)
                let size = label.size()
                label.draw(at: CGPoint(x: origin.x + (width - size.width) / 2, y: middle - size.height / 2))
            } else {
                fill(cg, CGRect(x: origin.x + 3, y: middle - 3, width: 6, height: 6), radius: 3, ink: accent)
            }
        case .inlineCode:
            layout.enumerateEnclosingRects(forGlyphRange: glyphs, withinSelectedGlyphRange: NSRange(location: NSNotFound, length: 0),
                                           in: container) { rect, _ in
                let background = rect.offsetBy(dx: origin.x, dy: origin.y).insetBy(dx: -2, dy: 3)
                fill(cg, background, radius: 4, ink: inlineBackground)
            }
        case .footer:
            let usedLine = layout.lineFragmentUsedRect(forGlyphAt: glyphs.location, effectiveRange: nil)
            cg.setFillColor(color(0xdce2ed).cgColor)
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

gradient(cg, colors: [paleAccent, color(0xf8f9fb)], from: .zero, to: CGPoint(x: 0, y: height))
let card = CGRect(x: gutter, y: gutter, width: width - 2 * gutter, height: height - 2 * gutter)
let cardPath = rounded(card, radius: 24)
let (topBar, cardBody) = card.divided(atDistance: 6, from: .minYEdge)
cg.saveGState()
cg.setShadow(offset: CGSize(width: 0, height: -4), blur: 14, color: color(0x283c72).withAlphaComponent(0.16).cgColor)
// Composite the bar and the body together so one shadow follows the full outline.
cg.beginTransparencyLayer(auxiliaryInfo: nil)
cg.saveGState()
cg.addPath(cardPath)
cg.clip()
cg.setFillColor(white.cgColor)
cg.fill(cardBody)
cg.clip(to: topBar)
gradient(cg, colors: accentGradient, from: CGPoint(x: card.minX, y: card.minY),
         to: CGPoint(x: card.maxX, y: card.minY))
cg.restoreGState()
cg.endTransparencyLayer()
cg.restoreGState()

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
