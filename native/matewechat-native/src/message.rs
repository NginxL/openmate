//! One synced message, normalized for OpenMate: who said it in which chat, what it says, whom it @-mentions and what
//! it quotes. Pure functions, no network: the unit tests below cover them.
//!
//! The @-list rule follows agent-wechat's daemon (MIT): only the message's own top-level `<msgsource><atuserlist>`
//! counts (a quoted message's list does not), ids are comma-separated, `notify@all` is @everyone, and anything odd
//! makes the list unknown, which never counts as @me.

use serde_json::{json, Value};

pub const MENTION_SPACE: char = '\u{2005}';

/// What the protocol library decoded, reduced to the fields used here.
pub struct Raw<'a> {
    pub chat: &'a str,
    pub from: &'a str,
    pub outgoing: bool,
    pub server_id: &'a str,
    pub message_type: i32,
    pub content: &'a str,
    pub created_at: u32,
    pub msgsource: Option<&'a str>,
}

#[derive(Debug, Clone, PartialEq, Eq)]
pub struct Mentions {
    pub known: bool,
    pub ids: Vec<String>,
    pub all: bool,
}

/// What a later quote of this message needs (agent-wechat's QuoteReference fields, see quote_reference in main.rs).
#[allow(dead_code)]
#[derive(Debug, Clone)]
pub struct Quotable {
    pub message_type: i32,
    pub server_id: String,
    pub chat: String,
    pub sender: String,
    pub outgoing: bool,
    pub content: String,
    pub created_at: u32,
    pub msgsource: Option<String>,
}

/// A group: an ordinary one (…@chatroom), a WeCom interop one (…@im.chatroom) or a WeCom group (…@qy_g),
/// as agent-wechat's daemon classifies them.
pub fn is_group(chat: &str) -> bool {
    chat.contains("@chatroom") || chat.ends_with("@im.chatroom") || chat.ends_with("@qy_g")
}

/// The @-list of a message's own msgsource.
pub fn mentions(source: Option<&str>) -> Mentions {
    let unknown = Mentions { known: false, ids: vec![], all: false };
    let Some(source) = source.filter(|s| !s.trim().is_empty()) else {
        return Mentions { known: true, ids: vec![], all: false };
    };
    if source.len() > 64 * 1024 {
        return unknown;
    }
    let Ok(doc) = roxmltree::Document::parse(source) else {
        return unknown;
    };
    let root = doc.root_element();
    if root.tag_name().name() != "msgsource" || doc.descendants().count() > 4096 {
        return unknown;
    }
    let lists: Vec<_> = root
        .children()
        .filter(|n| n.is_element() && n.tag_name().name() == "atuserlist")
        .collect();
    if lists.len() > 1 || lists.iter().any(|n| n.children().any(|c| c.is_element())) {
        return unknown;
    }
    let raw = lists.first().and_then(|n| n.text()).unwrap_or("");
    let ids: Vec<&str> = raw.split(',').map(str::trim).filter(|s| !s.is_empty()).collect();
    if ids.len() > 128 || ids.iter().any(|s| s.len() > 256 || s.contains(['\0', '\n', '\r'])) {
        return unknown;
    }
    Mentions {
        known: true,
        all: ids.contains(&"notify@all"),
        ids: ids.into_iter().filter(|id| *id != "notify@all").map(str::to_owned).collect(),
    }
}

/// A group message from someone else starts with "<sender id>:\n"; returns (sender, rest).
pub fn split_sender(content: &str) -> Option<(&str, &str)> {
    let (head, rest) = content.split_once(":\n")?;
    let ok = !head.is_empty()
        && head.len() <= 128
        && head.bytes().all(|b| b.is_ascii_alphanumeric() || b"_-@.".contains(&b));
    ok.then_some((head, rest))
}

fn xml_text<'a>(node: roxmltree::Node<'a, 'a>, path: &[&str]) -> Option<String> {
    let mut cur = node;
    for name in path {
        cur = cur.children().find(|c| c.is_element() && c.tag_name().name() == *name)?;
    }
    let text: String = cur.descendants().filter(|n| n.is_text()).filter_map(|n| n.text()).collect();
    // ordinary whitespace only: a real @'s U+2005 at the end of a quote's text marks it for the @ parsing
    Some(text.trim_matches(|c: char| c.is_ascii_whitespace() || c == '\u{3000}').to_owned())
}

/// An app message (type 49): (OpenMate type, text, quoted server id, quoted sender, quoted text).
fn app_message(content: &str) -> (&'static str, String, String, String, String) {
    let trimmed = content.trim();
    if trimmed.len() > RECORD_XML_PARSE_MAX {
        if is_appmsg_type_19(trimmed) {
            let title = extract_appmsg_header_tag(trimmed, "title").unwrap_or_default();
            return ("CARD", format!("[聊天记录] {title}"), String::new(), String::new(), String::new());
        }
        return ("CARD", "[卡片消息]".into(), String::new(), String::new(), String::new());
    }
    let Ok(doc) = roxmltree::Document::parse(trimmed) else {
        if is_appmsg_type_19(trimmed) {
            let title = extract_appmsg_header_tag(trimmed, "title").unwrap_or_default();
            return ("CARD", format!("[聊天记录] {title}"), String::new(), String::new(), String::new());
        }
        return ("CARD", "[卡片消息]".into(), String::new(), String::new(), String::new());
    };
    let root = doc.root_element();
    let appmsg = if root.tag_name().name() == "appmsg" {
        Some(root)
    } else {
        root.children().find(|c| c.is_element() && c.tag_name().name() == "appmsg")
    };
    let Some(app) = appmsg else {
        return ("CARD", "[卡片消息]".into(), String::new(), String::new(), String::new());
    };
    let title = xml_text(app, &["title"]).unwrap_or_default();
    let kind = xml_text(app, &["type"]).unwrap_or_default();
    match kind.as_str() {
        "57" => {
            let id = xml_text(app, &["refermsg", "svrid"]).unwrap_or_default();
            let who = xml_text(app, &["refermsg", "displayname"]).unwrap_or_default();
            let said = xml_text(app, &["refermsg", "content"]).unwrap_or_default();
            ("TEXT", title, id, who, said)
        }
        "6" => ("FILE", format!("[文件] {title}"), String::new(), String::new(), String::new()),
        "19" => ("CARD", format!("[聊天记录] {title}"), String::new(), String::new(), String::new()),
        "53" => ("CARD", group_note(app), String::new(), String::new(), String::new()),
        "33" | "36" => ("CARD", format!("[小程序] {title}"), String::new(), String::new(), String::new()),
        _ if title.is_empty() => ("CARD", "[卡片消息]".into(), String::new(), String::new(), String::new()),
        _ => ("CARD", format!("[链接] {title}"), String::new(), String::new(), String::new()),
    }
}

const NOTE_TITLE_MOST: usize = 128 * 1024; // a note's <title> holds its whole list; a note written out is no longer
const NOTE_XML_MOST: usize = 256 * 1024;
const NOTE_PART_MOST: usize = 16 * 1024; // one part or entry
const NOTE_ENTRIES_MOST: usize = 200; // agent-wechat's MAX_ENTRIES: a note with more is shown as its <title>

/// A Group Note (群接龙, app message 53) as text: "[接龙] " and the whole note, its list included, as WeChat shows it.
///
/// The shape is the one thisnick/agent-wechat (MIT) reads from the official client's messages
/// (packages/native-client-rust/crates/wechat-core/src/group_notes.rs at aba33f7c4534813d78181cad9c2229db22c1bff3):
/// the note's visible text is the app message's `<title>` (its title, the example line, the numbered entries and any
/// text after them), and `<extinfo><solitaire_info>` holds the same note as XML: `<solitaire>` with the ranges `tt`
/// (title), `ex` (example line), `tl` (text after the entries) and each entry's `<i><r>`, which are `offset-length`
/// spans of the `<title>` text in UTF-16 code units (`0-0`: the part is absent), and each entry's own text in `<c>`.
/// Every new entry posts a new message with the whole list again. The note is written out from its parts when all of
/// them can be read and it stays within bounds (at most NOTE_ENTRIES_MOST entries, NOTE_TITLE_MOST bytes in all: a
/// range of a few bytes may select a whole part of the title, so a crafted note could otherwise grow a hundredfold);
/// otherwise the `<title>` as it is.
///
/// The first line says how many entries there are ("[接龙] 共 N 条"): a reader that gets the text cut short (the
/// /agent prompt keeps 2000 characters of a message) still knows the list is longer.
fn group_note(app: roxmltree::Node) -> String {
    let title: String = app
        .children()
        .find(|c| c.is_element() && c.tag_name().name() == "title")
        .map(|t| t.descendants().filter(|n| n.is_text()).filter_map(|n| n.text()).collect())
        .unwrap_or_default();
    let (shown, count) = solitaire(app, &title).unwrap_or_else(|| {
        let t = title.trim_matches(|c: char| c.is_ascii_whitespace() || c == '\u{3000}').to_owned();
        let n = numbered_lines(&t);
        (t, n)
    });
    match (shown.is_empty(), count) {
        (true, _) => "[接龙]".into(),
        (false, 0) => format!("[接龙] {shown}"),
        (false, n) => format!("[接龙] 共 {n} 条\n{shown}"),
    }
}

/// The entries a note's text shows: its lines that start "N. " (or are just "N."), as the official clients number
/// them.
fn numbered_lines(text: &str) -> usize {
    text.lines()
        .filter(|line| {
            let digits = line.bytes().take_while(u8::is_ascii_digit).count();
            (1..=4).contains(&digits) && matches!(&line.as_bytes()[digits..], [b'.'] | [b'.', b' ', ..])
        })
        .count()
}

/// The note its `solitaire_info` describes, written the way the official clients write the `<title>`, and how many
/// entries it has; None when it is missing, malformed, too big (more than NOTE_ENTRIES_MOST entries, or more than
/// NOTE_TITLE_MOST bytes written out), or any part or entry of it cannot be read.
fn solitaire(app: roxmltree::Node, title: &str) -> Option<(String, usize)> {
    if title.len() > NOTE_TITLE_MOST {
        return None;
    }
    let xml = xml_text(app, &["extinfo", "solitaire_info"])?;
    if xml.is_empty() || xml.len() > NOTE_XML_MOST {
        return None;
    }
    let doc = roxmltree::Document::parse(&xml).ok()?; // a DTD is refused (roxmltree's default)
    let root = doc.root_element();
    if root.tag_name().name() != "solitaire" {
        return None;
    }
    let units: Vec<u16> = title.encode_utf16().collect();
    // an absent part is left out; one that is there but cannot be read gives up on the whole note
    let part = |name: &str| match child(root, name) {
        None => Some(None),
        Some(n) => span(&units, &xml_text(n, &[])?),
    };
    let (head, example, tail) = (part("tt")?, part("ex")?, part("tl")?);
    let items: Vec<_> =
        child(root, "content")?.children().filter(|n| n.is_element() && n.tag_name().name() == "i").collect();
    if items.len() > NOTE_ENTRIES_MOST || (head.is_none() && items.is_empty()) {
        return None;
    }
    let mut text = head.unwrap_or_default();
    if let Some(example) = example {
        text.push('\n');
        text.push_str(&example);
    }
    text.push_str("\n\n");
    for (n, item) in items.iter().enumerate() {
        // the entry's own text, else the part of the title its range selects
        let entry = match child(*item, "c").and_then(|c| xml_text(c, &[])).filter(|t| !t.is_empty()) {
            Some(t) => shown(&t)?,
            None => span(&units, &xml_text(child(*item, "r")?, &[])?)??,
        };
        if n > 0 {
            text.push('\n');
        }
        text.push_str(&format!("{}. {entry}", n + 1));
        if text.len() > NOTE_TITLE_MOST {
            return None; // written out it would be bigger than any title: the title as it is
        }
    }
    if let Some(tail) = tail {
        text.push_str("\n\n");
        text.push_str(&tail);
    }
    (text.len() <= NOTE_TITLE_MOST).then(|| (text.trim().to_owned(), items.len()))
}

fn child<'a, 'input>(node: roxmltree::Node<'a, 'input>, name: &str) -> Option<roxmltree::Node<'a, 'input>> {
    node.children().find(|c| c.is_element() && c.tag_name().name() == name)
}

/// The text an `offset-length` range (UTF-16 code units) selects in the title: Some(None) for an absent part (`0-0`),
/// None when it is malformed, falls outside the title or inside a surrogate pair, or is not text to show.
fn span(units: &[u16], range: &str) -> Option<Option<String>> {
    let (offset, length) = range.trim().split_once('-')?;
    let (offset, length) = (offset.parse::<usize>().ok()?, length.parse::<usize>().ok()?);
    if length == 0 {
        return (offset == 0).then_some(None);
    }
    let text = String::from_utf16(units.get(offset..offset.checked_add(length)?)?).ok()?;
    Some(Some(shown(&text)?))
}

/// A part of a note as shown: bounded, no control characters but line breaks and tabs, trimmed.
fn shown(text: &str) -> Option<String> {
    let ok = text.len() <= NOTE_PART_MOST && !text.chars().any(|c| c.is_control() && !matches!(c, '\n' | '\r' | '\t'));
    ok.then(|| text.trim().to_owned()).filter(|t| !t.is_empty())
}

/// The identity a DelContact sync command removes: field 1 holds it as a nested string (field 1), as the daemon
/// reads it; fields 2 and 3, when there, are small numbers.
pub fn deleted_contact(payload: &[u8]) -> anyhow::Result<String> {
    use wechat_protocol::protobuf as p;
    let fields = p::decode(payload)?;
    let nested = p::decode(p::data(&fields, 1)?)?;
    let id = std::str::from_utf8(p::data(&nested, 1)?)?.to_string();
    anyhow::ensure!(
        !id.is_empty() && id.len() <= 512 && !id.chars().any(|c| c.is_control() || c.is_whitespace()),
        "not an identity"
    );
    for n in [2, 3] {
        if let Some(v) = p::optional(&fields, n)? {
            anyhow::ensure!(matches!(v, p::Value::Varint(x) if *x <= u32::MAX as u64), "not a removal");
        }
    }
    Ok(id)
}

/// A read the account made on another device (the phone): WeChat syncs it as the account's own type-51 control
/// `<msg><op id="1|2|5"><username>chat</username><name>lastMessage</name><arg>…</arg></op></msg>` (1 read up to a message, 2 opened, 5 left the chat; the
/// shapes agent-wechat's daemon reads). The chat and when; None for anything else.
pub fn read_control(raw: &Raw, own: &str) -> Option<(String, u32)> {
    if raw.message_type != 51 || !raw.outgoing || own.is_empty() || raw.from != own || raw.created_at == 0 {
        return None;
    }
    let body = raw.content.trim();
    if body.len() > 64 * 1024 {
        return None;
    }
    let doc = roxmltree::Document::parse(body).ok()?;
    let root = doc.root_element();
    if root.tag_name().name() != "msg" {
        return None;
    }
    let ops: Vec<_> = root.children().filter(|n| n.is_element()).collect();
    if ops.len() != 1 || ops[0].tag_name().name() != "op" {
        return None; // exactly one operation, as the daemon requires
    }
    let op = ops[0];
    if !matches!(op.attribute("id"), Some("1") | Some("2") | Some("5")) {
        return None;
    }
    if xml_text(op, &["name"]).as_deref() != Some("lastMessage") || xml_text(op, &["arg"]).is_none() {
        return None; // the read controls name the last message read, as the daemon requires
    }
    let chat = xml_text(op, &["username"])?;
    // the control is the account's own message to that very chat: one naming another chat is not taken
    let ok = chat == raw.chat && !chat.is_empty() && chat.len() <= 512 && chat != own && chat != "fmessage"
        && !chat.chars().any(|c| c.is_control() || c.is_whitespace());
    ok.then_some((chat, raw.created_at))
}

/// A CDN AES key as WeChat writes it in a media message (32 hex digits), checked.
fn aes_key(v: Option<&str>) -> Option<String> {
    let v = v?.trim();
    (v.len() == 32 && v.bytes().all(|b| b.is_ascii_hexdigit())).then(|| v.to_ascii_lowercase())
}

/// A CDN file id (or URL) safe to hand back: not empty, bounded, no control characters.
fn file_id(v: Option<&str>) -> Option<String> {
    let v = v?.trim();
    (!v.is_empty() && v.len() <= 8192 && !v.chars().any(char::is_control)).then(|| v.to_owned())
}

fn number(v: Option<&str>) -> Option<u64> {
    v?.trim().parse::<u64>().ok()
}

fn put(o: &mut serde_json::Map<String, Value>, k: &str, v: Option<impl Into<Value>>) {
    if let Some(v) = v {
        o.insert(k.to_owned(), v.into());
    }
}

/// The first element called `name` under the document's root (or the root itself).
fn element<'a>(doc: &'a roxmltree::Document<'a>, name: &str) -> Option<roxmltree::Node<'a, 'a>> {
    doc.descendants().find(|n| n.is_element() && n.tag_name().name() == name)
}

/// What a later download of a media message needs (the CDN file ids and keys, sizes), and for a forwarded chat record
/// its lines; None for anything else or anything unreadable. It stays in the extension's own database: the keys
/// open only these files, and never go to the hub or a log.
pub fn media_info(message_type: i32, body: &str) -> Option<Value> {
    let body = body.trim();
    let max_body = if message_type == 49 { RECORD_XML_PARSE_MAX } else { 256 * 1024 };
    if body.is_empty() {
        return None;
    }
    if body.len() > max_body {
        if message_type == 49 && is_appmsg_type_19(body) {
            return Some(build_oversized_record_media(body));
        }
        return None;
    }
    let Ok(doc) = roxmltree::Document::parse(body) else {
        if message_type == 49 && is_appmsg_type_19(body) {
            return Some(build_oversized_record_media(body));
        }
        return None;
    };
    if doc.descendants().count() > XML_MAX_NODES {
        if message_type == 49 && is_appmsg_type_19(body) {
            return Some(build_oversized_record_media(body));
        }
        return None;
    }
    let mut o = serde_json::Map::new();
    match message_type {
        3 => {
            let img = element(&doc, "img")?;
            let a = |k: &str| img.attribute(k);
            o.insert("kind".into(), "image".into());
            put(&mut o, "aes_key", aes_key(a("aeskey")));
            put(&mut o, "mid", file_id(a("cdnmidimgurl")));
            put(&mut o, "big", file_id(a("cdnbigimgurl")));
            put(&mut o, "thumb", file_id(a("cdnthumburl")));
            put(&mut o, "thumb_aes_key", aes_key(a("cdnthumbaeskey")));
            put(&mut o, "size", number(a("length")));
            put(&mut o, "hd_size", number(a("hdlength")));
            put(&mut o, "width", number(a("cdnmidwidth")).or(number(a("cdnhdwidth"))));
            put(&mut o, "height", number(a("cdnmidheight")).or(number(a("cdnhdheight"))));
        }
        34 => {
            let v = element(&doc, "voicemsg")?;
            o.insert("kind".into(), "voice".into());
            put(&mut o, "length", number(v.attribute("length")));
            put(&mut o, "ms", number(v.attribute("voicelength")));
        }
        43 | 62 => {
            let v = element(&doc, "videomsg")?;
            let a = |k: &str| v.attribute(k);
            o.insert("kind".into(), "video".into());
            put(&mut o, "aes_key", aes_key(a("aeskey")));
            put(&mut o, "url", file_id(a("cdnvideourl")));
            put(&mut o, "thumb", file_id(a("cdnthumburl")));
            put(&mut o, "thumb_aes_key", aes_key(a("cdnthumbaeskey")));
            put(&mut o, "size", number(a("length")));
            put(&mut o, "seconds", number(a("playlength")));
            put(&mut o, "md5", a("md5").filter(|m| m.len() == 32 && m.bytes().all(|b| b.is_ascii_hexdigit())).map(str::to_ascii_lowercase));
            put(&mut o, "width", number(a("cdnthumbwidth")));
            put(&mut o, "height", number(a("cdnthumbheight")));
        }
        49 => {
            let app = element(&doc, "appmsg")?;
            match xml_text(app, &["type"]).as_deref() {
                Some("6") => {
                    o.insert("kind".into(), "file".into());
                    put(&mut o, "name", xml_text(app, &["title"]).filter(|t| !t.is_empty()));
                    put(&mut o, "ext", xml_text(app, &["appattach", "fileext"]).filter(|t| !t.is_empty()));
                    put(&mut o, "size", number(xml_text(app, &["appattach", "totallen"]).as_deref()));
                    put(&mut o, "url", file_id(xml_text(app, &["appattach", "cdnattachurl"]).as_deref()));
                    put(&mut o, "aes_key", aes_key(xml_text(app, &["appattach", "aeskey"]).as_deref()));
                    // the file's own MD5 (of the plain bytes): the download is checked against it
                    put(&mut o, "md5", xml_text(app, &["md5"])
                        .filter(|m| m.len() == 32 && m.bytes().all(|b| b.is_ascii_hexdigit()))
                        .map(|m| m.to_ascii_lowercase()));
                }
                Some("19") => {
                    o.insert("kind".into(), "record".into());
                    put(&mut o, "title", xml_text(app, &["title"]).filter(|t| !t.is_empty()));
                    put(&mut o, "desc", xml_text(app, &["des"]).filter(|t| !t.is_empty()));
                    let (items, truncated) = xml_text(app, &["recorditem"])
                        .map(|r| record_items_checked(&r))
                        .unwrap_or_else(|| (vec![], false));
                    o.insert("items".into(), Value::Array(items));
                    if truncated {
                        o.insert("truncated".into(), Value::Bool(true));
                    }
                }
                _ => return None,
            }
        }
        _ => return None,
    }
    Some(Value::Object(o))
}

/// What a message carries inline that is worth keeping: a voice note's SILK stream (WeChat sends short notes whole),
/// or a picture's thumbnail (JPEG or PNG). None for anything else, or anything too big or not of that shape.
pub fn inline_media(message_type: i32, data: &[u8]) -> Option<&[u8]> {
    match message_type {
        34 if data.len() >= 12 && data.len() <= 512 * 1024 && data[0] <= 3 && &data[1..10] == b"#!SILK_V3" => Some(data),
        3 if data.len() <= 256 * 1024 && (data.starts_with(&[0xff, 0xd8, 0xff]) || data.starts_with(b"\x89PNG")) => Some(data),
        _ => None,
    }
}

const RECORD_XML_PARSE_MAX: usize = 4 * 1024 * 1024; // 4 MiB full-DOM parse bound
const XML_MAX_NODES: usize = 20_000;
const RECORD_MAX_ITEMS: usize = 200;
const APPMSG_HEADER_SCAN_MAX: usize = 64 * 1024;

fn trim_xml_ws(s: &str) -> &str {
    s.trim_matches(|c: char| c.is_ascii_whitespace() || c == '\u{3000}')
}

/// Strip surrounding whitespace and an optional `<![CDATA[...]]>` wrapper (with inner whitespace).
fn unwrap_xml_text_value(raw: &str) -> String {
    let t = trim_xml_ws(raw);
    if let Some(rest) = t.strip_prefix("<![CDATA[") {
        if let Some(inner) = rest.strip_suffix("]]>") {
            return trim_xml_ws(inner).to_owned();
        }
    }
    t.to_owned()
}

/// Bounded scan for `<tag ...>value</tag>` within `slice`, supporting attributes, whitespace, newlines, and CDATA.
fn find_tag_value(slice: &str, tag: &str) -> Option<String> {
    let open_pat = format!("<{tag}");
    let close_pat = format!("</{tag}>");
    let mut rest = slice;
    while let Some(pos) = rest.find(&open_pat) {
        let after_name = &rest[pos + open_pat.len()..];
        let mut chars = after_name.chars();
        let Some(next_ch) = chars.next() else {
            return None;
        };
        if next_ch != '>' && !next_ch.is_ascii_whitespace() && next_ch != '/' {
            rest = after_name;
            continue;
        }
        let Some(gt_rel) = after_name.find('>') else {
            return None;
        };
        let open_tail = &after_name[..gt_rel];
        let body_start = &after_name[gt_rel + 1..];
        if open_tail.trim_end().ends_with('/') {
            rest = body_start;
            continue;
        }
        let Some(close_rel) = body_start.find(&close_pat) else {
            return None;
        };
        return Some(unwrap_xml_text_value(&body_start[..close_rel]));
    }
    None
}

/// Return the longest UTF-8 prefix of `s` whose byte length is at most `max_bytes`.
fn slice_prefix_utf8(s: &str, max_bytes: usize) -> &str {
    let mut end = s.len().min(max_bytes);
    while end > 0 && !s.is_char_boundary(end) {
        end -= 1;
    }
    &s[..end]
}

/// Extract an `<appmsg>` child tag outside `<recorditem>...</recorditem>` with bounded header/footer windows.
fn extract_appmsg_header_tag(body: &str, tag: &str) -> Option<String> {
    let app_start = body.find("<appmsg")?;
    let app = &body[app_start..];
    if let Some(ri_start) = app.find("<recorditem") {
        let head = slice_prefix_utf8(&app[..ri_start], APPMSG_HEADER_SCAN_MAX);
        if let Some(v) = find_tag_value(head, tag) {
            return Some(v);
        }
        if let Some(ri_end_rel) = app[ri_start..].rfind("</recorditem>") {
            let tail_start = ri_start + ri_end_rel + "</recorditem>".len();
            let tail = &app[tail_start..];
            let bounded_tail = slice_prefix_utf8(tail, APPMSG_HEADER_SCAN_MAX);
            return find_tag_value(bounded_tail, tag);
        }
        return None;
    }
    let bounded = slice_prefix_utf8(app, APPMSG_HEADER_SCAN_MAX);
    find_tag_value(bounded, tag)
}

/// Bounded detection of `<appmsg><type>19</type>` tolerant of whitespace, newlines, attributes, and `<![CDATA[19]]>`.
/// Ignores any `<type>` tags nested inside `<recorditem>...</recorditem>`.
fn is_appmsg_type_19(body: &str) -> bool {
    extract_appmsg_header_tag(body, "type").as_deref() == Some("19")
}

/// Single-pass XML entity unescape for bounded escaped `<dataitem>` slices inside `<recorditem>`.
fn unescape_xml_entities(input: &str) -> String {
    let mut out = String::with_capacity(input.len());
    let mut rest = input;
    while let Some(amp) = rest.find('&') {
        out.push_str(&rest[..amp]);
        let after = &rest[amp..];
        if let Some(semi) = after.find(';') {
            if semi <= 10 {
                let ent = &after[1..semi];
                let decoded = match ent {
                    "lt" => Some('<'),
                    "gt" => Some('>'),
                    "amp" => Some('&'),
                    "quot" => Some('"'),
                    "apos" => Some('\''),
                    _ => None,
                };
                if let Some(ch) = decoded {
                    out.push(ch);
                    rest = &after[semi + 1..];
                    continue;
                }
            }
        }
        out.push('&');
        rest = &after[1..];
    }
    out.push_str(rest);
    out
}

fn build_oversized_record_media(body: &str) -> Value {
    let (items, _) = scan_oversized_record_items(body);
    let mut o = serde_json::Map::new();
    o.insert("kind".into(), "record".into());
    put(&mut o, "title", extract_appmsg_header_tag(body, "title").filter(|t| !t.is_empty()));
    put(&mut o, "desc", extract_appmsg_header_tag(body, "des").filter(|t| !t.is_empty()));
    o.insert("items".into(), Value::Array(items));
    o.insert("truncated".into(), Value::Bool(true));
    Value::Object(o)
}
const RECORD_ITEMS_TEXT_BUDGET: usize = 512 * 1024; // 512 KiB extracted JSON budget

fn extract_record_item(item: roxmltree::Node) -> (Value, usize) {
    let get = |k: &str| xml_text(item, &[k]).filter(|t| !t.is_empty());
    let kind = item.attribute("datatype").unwrap_or("").to_owned();
    let mut o = serde_json::Map::new();
    let mut bytes = kind.len() + 16;
    o.insert("type".into(), kind.into());
    for (out_key, xml_key) in [
        ("who", "sourcename"),
        ("when", "sourcetime"),
        ("text", "datadesc"),
        ("title", "datatitle"),
        ("ext", "datafmt"),
    ] {
        if let Some(val) = get(xml_key) {
            bytes += val.len() + out_key.len() + 6;
            o.insert(out_key.into(), Value::String(val));
        }
    }
    (Value::Object(o), bytes)
}

/// Extract prefix `<dataitem>…</dataitem>` slices when a merged forward XML exceeds `RECORD_XML_PARSE_MAX` or `XML_MAX_NODES`.
/// Supports both unescaped CDATA `<dataitem>` blocks and XML-escaped `&lt;dataitem&gt;` blocks.
fn scan_oversized_record_items(record: &str) -> (Vec<Value>, bool) {
    let mut out = vec![];
    let mut used_bytes = 0usize;
    let mut rest = record;
    while let Some(start) = rest.find("<dataitem") {
        let from_start = &rest[start..];
        let Some(end_rel) = from_start.find("</dataitem>") else {
            break;
        };
        let end = end_rel + "</dataitem>".len();
        let slice = &from_start[..end];
        rest = &from_start[end..];
        if slice.len() > 256 * 1024 {
            continue;
        }
        let Ok(doc) = roxmltree::Document::parse(slice) else {
            continue;
        };
        let node = doc.root_element();
        if node.tag_name().name() != "dataitem" {
            continue;
        }
        let (val, item_bytes) = extract_record_item(node);
        if out.len() >= RECORD_MAX_ITEMS || (!out.is_empty() && used_bytes + item_bytes > RECORD_ITEMS_TEXT_BUDGET) {
            return (out, true);
        }
        used_bytes += item_bytes;
        out.push(val);
    }
    if out.is_empty() && record.contains("&lt;dataitem") {
        let mut erest = record;
        while let Some(start) = erest.find("&lt;dataitem") {
            let from_start = &erest[start..];
            let Some(end_rel) = from_start.find("&lt;/dataitem&gt;") else {
                break;
            };
            let end = end_rel + "&lt;/dataitem&gt;".len();
            let raw_slice = &from_start[..end];
            erest = &from_start[end..];
            if raw_slice.len() > 512 * 1024 {
                continue;
            }
            let decoded = unescape_xml_entities(raw_slice);
            if decoded.len() > 256 * 1024 {
                continue;
            }
            let Ok(doc) = roxmltree::Document::parse(&decoded) else {
                continue;
            };
            let node = doc.root_element();
            if node.tag_name().name() != "dataitem" {
                continue;
            }
            let (val, item_bytes) = extract_record_item(node);
            if out.len() >= RECORD_MAX_ITEMS || (!out.is_empty() && used_bytes + item_bytes > RECORD_ITEMS_TEXT_BUDGET) {
                return (out, true);
            }
            used_bytes += item_bytes;
            out.push(val);
        }
    }
    (out, true)
}

/// A forwarded chat record's lines (`<recordinfo><datalist><dataitem datatype=…>`), keeping parsed entries up to
/// bounded item/byte/node limits and returning `(items, truncated)` so oversized forwards are never silently dropped.
pub fn record_items_checked(record: &str) -> (Vec<Value>, bool) {
    let record = record.trim();
    if record.is_empty() {
        return (vec![], false);
    }
    if record.len() > RECORD_XML_PARSE_MAX {
        return scan_oversized_record_items(record);
    }
    let Ok(doc) = roxmltree::Document::parse(record) else {
        if record.contains("<dataitem") || record.contains("&lt;dataitem") {
            return scan_oversized_record_items(record);
        }
        return (vec![], false);
    };
    if doc.descendants().count() > XML_MAX_NODES {
        return scan_oversized_record_items(record);
    }
    let Some(list) = element(&doc, "datalist") else {
        return (vec![], false);
    };
    let mut out = vec![];
    let mut used_bytes = 0usize;
    let mut truncated = false;
    for item in list.children().filter(|n| n.is_element() && n.tag_name().name() == "dataitem") {
        if out.len() >= RECORD_MAX_ITEMS {
            truncated = true;
            break;
        }
        let (val, item_bytes) = extract_record_item(item);
        if !out.is_empty() && used_bytes + item_bytes > RECORD_ITEMS_TEXT_BUDGET {
            truncated = true;
            break;
        }
        used_bytes += item_bytes;
        out.push(val);
    }
    (out, truncated)
}

/// A forwarded chat record's lines (`<recordinfo><datalist><dataitem datatype=…>`), at most 200, nested records
/// as their title.
#[allow(dead_code)]
pub fn record_items(record: &str) -> Vec<Value> {
    record_items_checked(record).0
}

/// Extract the recalled target message server id from a wire_type=10002 `<revokemsg>` XML body.
/// Prefers `<newmsgid>` over `<msgid>`; returns None when absent, zero, or invalid.
pub fn revoked_id(body: &str) -> Option<String> {
    let trimmed = body.trim();
    if trimmed.is_empty() || trimmed.len() > 64 * 1024 {
        return None;
    }
    let xml = match trimmed.find('<') {
        Some(idx) => &trimmed[idx..],
        None => return None,
    };
    let doc = roxmltree::Document::parse(xml).ok()?;
    let revoke = element(&doc, "revokemsg")?;
    for tag in ["newmsgid", "msgid"] {
        if let Some(val) = xml_text(revoke, &[tag]) {
            let clean = val.trim();
            if !clean.is_empty()
                && clean != "0"
                && clean.len() <= 64
                && !clean.chars().any(|c| c.is_control() || c.is_whitespace())
            {
                return Some(clean.to_owned());
            }
        }
    }
    None
}

/// The message event for OpenMate, and what a quote of it needs (text messages only).
pub fn normalize(raw: &Raw, own: &str, origin: &str) -> (Value, Option<Quotable>) {
    let group = is_group(raw.chat);
    let (sender, body) = if raw.outgoing {
        (own.to_owned(), raw.content.to_owned())
    } else if group {
        match split_sender(raw.content) {
            Some((s, rest)) => (s.to_owned(), rest.to_owned()),
            None => (String::new(), raw.content.to_owned()),
        }
    } else {
        (raw.from.to_owned(), raw.content.to_owned())
    };
    let m = mentions(raw.msgsource);
    let at_me = !raw.outgoing && m.known && !own.is_empty() && m.ids.iter().any(|id| id == own);
    let at_all = !raw.outgoing && m.known && m.all;
    let (kind, text, parent, quoted_who, quoted_text) = match raw.message_type {
        1 => ("TEXT", body.clone(), String::new(), String::new(), String::new()),
        3 => ("IMAGE", "[图片]".into(), String::new(), String::new(), String::new()),
        34 => ("AUDIO", "[语音]".into(), String::new(), String::new(), String::new()),
        42 => ("CARD", "[名片]".into(), String::new(), String::new(), String::new()),
        43 | 62 => ("VIDEO", "[视频]".into(), String::new(), String::new(), String::new()), // 62: a short video
        47 => ("STICKER", "[表情]".into(), String::new(), String::new(), String::new()),
        48 => ("CARD", "[位置]".into(), String::new(), String::new(), String::new()),
        49 => app_message(&body),
        50 => ("SYSTEM", "[通话]".into(), String::new(), String::new(), String::new()),
        10000 => ("SYSTEM", body.clone(), String::new(), String::new(), String::new()),
        10002 => ("SYSTEM", "[撤回了一条消息]".into(), String::new(), String::new(), String::new()),
        _ => ("SYSTEM", "[暂不支持的消息]".into(), String::new(), String::new(), String::new()),
    };
    let mut event = json!({
        "event": "message",
        "origin": origin,
        "id": raw.server_id,
        "chat": raw.chat,
        "group": group,
        "sender": sender,
        "mine": raw.outgoing,
        "type": kind,
        "wire_type": raw.message_type,
        "text": text,
        "at": raw.created_at,
        "at_me": at_me,
        "at_all": at_all,
        "mentions_known": m.known,
        "parent": parent,
        "quoted_sender": quoted_who,
        "quoted_text": quoted_text,
        // for a later quote of this message (text only): its body without the group envelope, and its own source
        "quotable": raw.message_type == 1 && !raw.server_id.is_empty() && (raw.outgoing || !sender.is_empty()),
        "content": if raw.message_type == 1 { body.as_str() } else { "" },
        "msgsource": if raw.message_type == 1 { raw.msgsource.unwrap_or("") } else { "" },
    });
    if raw.message_type == 10002 {
        if let Some(target_id) = revoked_id(&body) {
            event["recalled_id"] = Value::String(target_id);
        }
    }
    if let Some(media) = media_info(raw.message_type, &body) {
        event["media"] = media;
    }
    let quotable = (raw.message_type == 1 && !raw.server_id.is_empty() && (raw.outgoing || !sender.is_empty())).then(|| {
        Quotable {
            message_type: 1,
            server_id: raw.server_id.to_owned(),
            chat: raw.chat.to_owned(),
            sender: sender.clone(),
            outgoing: raw.outgoing,
            content: body,
            created_at: raw.created_at,
            msgsource: raw.msgsource.map(str::to_owned).filter(|s| !s.is_empty()),
        }
    });
    (event, quotable)
}

/// A name safe to put after "@" on the wire (agent-wechat's rule): not blank, no control characters, no U+2005.
pub fn safe_mention_name(name: &str) -> bool {
    !name.trim().is_empty() && name.len() <= 1024 && !name.chars().any(|c| c.is_control() || c == MENTION_SPACE)
}

/// A member id that may go into an atuserlist.
pub fn safe_member_id(id: &str) -> bool {
    !id.is_empty()
        && id.len() <= 256
        && id != "notify@all"
        && id.bytes().all(|b| b.is_ascii_alphanumeric() || b"_-@.".contains(&b))
}

/// "@name␣" before the text for each mentioned member, and the msgsource that makes them real @s.
pub fn render_mentions(text: &str, members: &[(String, String)]) -> anyhow::Result<(String, Option<String>)> {
    if members.is_empty() {
        return Ok((text.to_owned(), None));
    }
    anyhow::ensure!(members.len() <= 20, "too many mentions");
    let mut rendered = String::new();
    let mut ids = Vec::new();
    for (id, name) in members {
        anyhow::ensure!(safe_member_id(id), "invalid mention id");
        let shown = if safe_mention_name(name) { name.as_str() } else { id.as_str() };
        rendered.push('@');
        rendered.push_str(shown);
        rendered.push(MENTION_SPACE);
        if !ids.contains(id) {
            ids.push(id.clone());
        }
    }
    rendered.push_str(text);
    let source = format!("<msgsource><atuserlist>{}</atuserlist><alnode><fr>1</fr></alnode></msgsource>", ids.join(","));
    Ok((rendered, Some(source)))
}

#[cfg(test)]
mod tests {
    use super::*;

    fn raw<'a>(chat: &'a str, from: &'a str, out: bool, ty: i32, content: &'a str, src: Option<&'a str>) -> Raw<'a> {
        Raw { chat, from, outgoing: out, server_id: "123", message_type: ty, content, created_at: 1_700_000_000, msgsource: src }
    }

    #[test]
    fn mention_list() {
        assert_eq!(mentions(None), Mentions { known: true, ids: vec![], all: false });
        let m = mentions(Some("<msgsource><atuserlist><![CDATA[me,other]]></atuserlist></msgsource>"));
        assert!(m.known && m.ids == vec!["me", "other"] && !m.all);
        let m = mentions(Some("<msgsource><atuserlist>notify@all,x</atuserlist></msgsource>"));
        assert!(m.all && m.ids == vec!["x"]);
        // a quoted message's list does not count
        let m = mentions(Some("<msgsource><quote><atuserlist>me</atuserlist></quote></msgsource>"));
        assert!(m.known && m.ids.is_empty());
        // two lists, or markup inside the list: unknown
        assert!(!mentions(Some("<msgsource><atuserlist>me</atuserlist><atuserlist>x</atuserlist></msgsource>")).known);
        assert!(!mentions(Some("<msgsource><atuserlist>me<x/></atuserlist></msgsource>")).known);
        assert!(!mentions(Some("not xml")).known);
    }

    #[test]
    fn group_message_from_someone_else() {
        let src = "<msgsource><atuserlist>wxid_me</atuserlist></msgsource>";
        let (e, q) = normalize(&raw("1@chatroom", "1@chatroom", false, 1, "wxid_bob:\n@我 在吗", Some(src)), "wxid_me", "live");
        assert_eq!(e["sender"], "wxid_bob");
        assert_eq!(e["text"], "@我 在吗");
        assert_eq!(e["at_me"], true);
        assert_eq!(e["at_all"], false);
        assert_eq!(e["mine"], false);
        let q = q.unwrap();
        assert_eq!(q.sender, "wxid_bob");
        assert_eq!(q.content, "@我 在吗");
    }

    #[test]
    fn typed_name_is_not_a_mention() {
        let (v, _) = normalize(&raw("wxid_bob", "wxid_bob", false, 62, "<msg><videomsg cdnvideourl=\"v\"/></msg>", None), "wxid_me", "live");
        assert_eq!(v["type"], "VIDEO", "a short video (62) is a video, not a system line");
        let (e, _) = normalize(&raw("1@chatroom", "1@chatroom", false, 1, "wxid_bob:\n@法正 你好", None), "wxid_me", "live");
        assert_eq!(e["at_me"], false);
    }

    #[test]
    fn at_all_alone_is_not_at_me() {
        let src = "<msgsource><atuserlist>notify@all</atuserlist></msgsource>";
        let (e, _) = normalize(&raw("1@chatroom", "1@chatroom", false, 1, "wxid_bob:\n通知", Some(src)), "wxid_me", "live");
        assert_eq!(e["at_me"], false);
        assert_eq!(e["at_all"], true);
    }

    #[test]
    fn my_own_message_from_the_phone() {
        let (e, q) = normalize(&raw("1@chatroom", "wxid_me", true, 1, "/agent 总结一下", None), "wxid_me", "live");
        assert_eq!(e["mine"], true);
        assert_eq!(e["sender"], "wxid_me");
        assert_eq!(e["text"], "/agent 总结一下");
        assert_eq!(e["at_me"], false);
        assert!(q.unwrap().outgoing);
        let (e, _) = normalize(&raw("wxid_bob", "wxid_me", true, 1, "/agent hi", None), "wxid_me", "live");
        assert_eq!(e["chat"], "wxid_bob");
        assert_eq!(e["mine"], true);
    }

    #[test]
    fn direct_message() {
        let (e, _) = normalize(&raw("wxid_bob", "wxid_bob", false, 1, "hello", None), "wxid_me", "live");
        assert_eq!(e["sender"], "wxid_bob");
        assert_eq!(e["group"], false);
    }

    #[test]
    fn quote_reply_keeps_a_real_mention_end() {
        let xml = "<msg><appmsg><title>@我\u{2005}</title><type>57</type><refermsg><svrid>1</svrid></refermsg></appmsg></msg>";
        let (e, _) = normalize(&raw("1@chatroom", "1@chatroom", false, 49, &format!("wxid_bob:\n{xml}"), None), "wxid_me", "live");
        assert_eq!(e["text"], "@我\u{2005}");
    }

    #[test]
    fn quote_reply() {
        let xml = "<msg><appmsg appid=\"\" sdkver=\"0\"><title>/agent 看看这个</title><type>57</type><refermsg><type>1</type><svrid>987</svrid><fromusr>1@chatroom</fromusr><chatusr>wxid_bob</chatusr><displayname>Bob</displayname><content>原话</content></refermsg></appmsg><fromusername>wxid_me</fromusername></msg>";
        let (e, q) = normalize(&raw("1@chatroom", "wxid_me", true, 49, xml, None), "wxid_me", "live");
        assert_eq!(e["type"], "TEXT");
        assert_eq!(e["text"], "/agent 看看这个");
        assert_eq!(e["parent"], "987");
        assert_eq!(e["quoted_sender"], "Bob");
        assert!(q.is_none());
    }

    #[test]
    fn placeholders() {
        let (e, _) = normalize(&raw("wxid_bob", "wxid_bob", false, 3, "<msg/>", None), "wxid_me", "live");
        assert_eq!(e["type"], "IMAGE");
        assert_eq!(e["text"], "[图片]");
    }

    #[test]
    fn image_media() {
        let xml = "<?xml version=\"1.0\"?>\n<msg><img aeskey=\"0123456789ABCDEF0123456789abcdef\" cdnthumburl=\"3057thumb\" cdnthumbaeskey=\"fedcba9876543210fedcba9876543210\" cdnmidimgurl=\"3057mid\" length=\"123456\" hdlength=\"0\" cdnmidwidth=\"800\" cdnmidheight=\"600\" md5=\"x\" /></msg>";
        let (e, _) = normalize(&raw("1@chatroom", "1@chatroom", false, 3, &format!("wxid_bob:\n{xml}"), None), "wxid_me", "live");
        assert_eq!(e["text"], "[图片]");
        let m = &e["media"];
        assert_eq!(m["kind"], "image");
        assert_eq!(m["aes_key"], "0123456789abcdef0123456789abcdef");
        assert_eq!(m["mid"], "3057mid");
        assert_eq!(m["thumb"], "3057thumb");
        assert_eq!(m["thumb_aes_key"], "fedcba9876543210fedcba9876543210");
        assert_eq!(m["size"], 123456);
        assert_eq!(m["width"], 800);
        assert!(m.get("big").is_none());
        // a bad key is left out, never passed on half-read
        let (e, _) = normalize(&raw("wxid_bob", "wxid_bob", false, 3, "<msg><img aeskey=\"xyz\" cdnmidimgurl=\"a\"/></msg>", None), "wxid_me", "live");
        assert!(e["media"].get("aes_key").is_none());
        // not XML: no media at all
        let (e, _) = normalize(&raw("wxid_bob", "wxid_bob", false, 3, "<msg/>", None), "wxid_me", "live");
        assert!(e.get("media").is_none());
    }

    #[test]
    fn voice_video_file_media() {
        let v = media_info(34, "<msg><voicemsg endflag=\"1\" voicelength=\"2340\" length=\"3842\" bufid=\"0\"/></msg>").unwrap();
        assert_eq!(v["kind"], "voice");
        assert_eq!(v["length"], 3842);
        assert_eq!(v["ms"], 2340);
        let v = media_info(43, "<msg><videomsg aeskey=\"0123456789abcdef0123456789abcdef\" cdnvideourl=\"vid\" cdnthumburl=\"th\" length=\"900\" playlength=\"12\" md5=\"0123456789abcdef0123456789ABCDEF\"/></msg>").unwrap();
        assert_eq!(v["kind"], "video");
        assert_eq!(v["url"], "vid");
        assert_eq!(v["seconds"], 12);
        assert_eq!(v["md5"], "0123456789abcdef0123456789abcdef");
        let f = media_info(49, "<msg><appmsg><title>报告.pdf</title><type>6</type><appattach><totallen>2048</totallen><fileext>pdf</fileext><cdnattachurl>fid</cdnattachurl><aeskey>0123456789abcdef0123456789abcdef</aeskey></appattach></appmsg></msg>").unwrap();
        assert_eq!(f["kind"], "file");
        assert_eq!(f["name"], "报告.pdf");
        assert_eq!(f["size"], 2048);
        assert_eq!(f["url"], "fid");
        // a link card is no media
        assert!(media_info(49, "<msg><appmsg><title>t</title><type>5</type></appmsg></msg>").is_none());
        assert!(media_info(1, "hello").is_none());
    }

    #[test]
    fn chat_record() {
        let record = "<recordinfo><title>群聊的聊天记录</title><datalist count=\"3\"><dataitem datatype=\"1\" dataid=\"a\"><sourcename>Bob</sourcename><sourcetime>2026-11-17 20:01</sourcetime><datadesc>今晚打本</datadesc></dataitem><dataitem datatype=\"2\" dataid=\"b\"><sourcename>Ann</sourcename><sourcetime>2026-11-17 20:02</sourcetime></dataitem><dataitem datatype=\"8\"><sourcename>Ann</sourcename><datatitle>攻略.pdf</datatitle></dataitem></datalist></recordinfo>";
        let esc = record.replace('&', "&amp;").replace('<', "&lt;").replace('>', "&gt;");
        let xml = format!("<msg><appmsg><title>群聊的聊天记录</title><des>Bob: 今晚打本</des><type>19</type><recorditem>{esc}</recorditem></appmsg></msg>");
        let (e, _) = normalize(&raw("wxid_bob", "wxid_bob", false, 49, &xml, None), "wxid_me", "live");
        assert_eq!(e["text"], "[聊天记录] 群聊的聊天记录");
        let m = &e["media"];
        assert_eq!(m["kind"], "record");
        let items = m["items"].as_array().unwrap();
        assert_eq!(items.len(), 3);
        assert_eq!(items[0]["who"], "Bob");
        assert_eq!(items[0]["text"], "今晚打本");
        assert_eq!(items[1]["type"], "2");
        assert_eq!(items[2]["title"], "攻略.pdf");
        // CDATA works the same
        let cdata = format!("<msg><appmsg><title>t</title><type>19</type><recorditem><![CDATA[{record}]]></recorditem></appmsg></msg>");
        assert_eq!(media_info(49, &cdata).unwrap()["items"].as_array().unwrap().len(), 3);
    }

    /// A received Group Note (49/53) after the group sender prefix, in the shape of agent-wechat's
    /// group_notes_tests.rs at aba33f7c4534813d78181cad9c2229db22c1bff3 (the official Linux client's rows: a tab-indented
    /// `<msg>`, self-closed empty elements, the note as CDATA in `<solitaire_info>`). Every value is made up.
    fn note_xml(title: &str, solitaire: &str) -> String {
        format!("<?xml version=\"1.0\"?>\n<msg>\n\t<appmsg appid=\"\" sdkver=\"0\">\n\t\t<title>{title}</title>\n\t\t<des />\n\t\t<action />\n\t\t<type>53</type>\n\t\t<showtype>0</showtype>\n\t\t<content />\n\t\t<url />\n\t\t<appattach>\n\t\t\t<totallen>0</totallen>\n\t\t\t<attachid />\n\t\t\t<emoticonmd5 />\n\t\t\t<fileext />\n\t\t\t<aeskey />\n\t\t</appattach>\n\t\t<extinfo>\n\t\t\t<solitaire_info><![CDATA[{solitaire}]]></solitaire_info>\n\t\t</extinfo>\n\t\t<sourceusername />\n\t\t<md5 />\n\t</appmsg>\n\t<fromusername>wxid_author</fromusername>\n\t<scene>0</scene>\n\t<appinfo>\n\t\t<version>1</version>\n\t\t<appname></appname>\n\t</appinfo>\n\t<commenturl></commenturl>\n</msg>")
    }

    fn note_item(range: &str, text: Option<&str>) -> String {
        let c = text.map(|t| format!("<c>{t}</c>")).unwrap_or_default();
        format!("<i><u>wxid_member</u><h>0</h><s>.</s><t>1796400000</t><r>{range}</r>{c}</i>")
    }

    fn solitaire(tt: &str, ex: &str, tl: &str, items: &[String]) -> String {
        format!("<solitaire><tt>{tt}</tt><ex>{ex}</ex><tl>{tl}</tl><s>.</s><au>wxid_author</au><hrt>1</hrt><loss>0</loss><sid>1796400000000_4321</sid><content><s>{}</s>{}</content></solitaire>",
                items.len(), items.concat())
    }

    /// `offset-length` of part's first appearance in title, in UTF-16 code units.
    fn range(title: &str, part: &str) -> String {
        let at = title.find(part).unwrap();
        format!("{}-{}", title[..at].encode_utf16().count(), part.encode_utf16().count())
    }

    fn note_text(xml: &str) -> String {
        let (e, _) = normalize(&raw("1@chatroom", "1@chatroom", false, 49, &format!("wxid_bob:\n{xml}"), None), "wxid_me", "live");
        assert_eq!(e["type"], "CARD");
        assert_eq!(e["sender"], "wxid_bob");
        e["text"].as_str().unwrap().to_owned()
    }

    #[test]
    fn group_note_shows_the_whole_list() {
        // agent-wechat's own case, ranges counted by hand in UTF-16 code units: title 0..11, "Daniel 拉面" 16..25,
        // "Alex 饺子 🥟" 29..39, the text after the list 41..58 (code points would put it at 39)
        let title = "周末 lunch 🍜\n\n1. Daniel 拉面\n2. Alex 饺子 🥟\n\nReply by Friday ✅";
        let items = [note_item("16-9", Some("Daniel 拉面")), note_item("29-10", Some("Alex 饺子 🥟"))];
        let text = note_text(&note_xml(title, &solitaire("0-11", "0-0", "41-17", &items)));
        assert_eq!(text, format!("[接龙] 共 2 条\n{title}"));
        // a range that ends inside the noodle emoji's surrogate pair (10-1: its low half) gives up on the parts: the
        // title as it is (here the same text)
        let half = note_xml(title, &solitaire("0-11", "0-0", "10-1", &items));
        assert_eq!(solitaire_of(&half, title), None);
        assert_eq!(note_text(&half), format!("[接龙] 共 2 条\n{title}"), "the count of the title's numbered lines");
    }

    fn solitaire_of(xml: &str, title: &str) -> Option<(String, usize)> {
        let doc = roxmltree::Document::parse(xml).unwrap();
        super::solitaire(element(&doc, "appmsg").unwrap(), title)
    }

    #[test]
    fn group_note_with_an_example_line_and_entries_by_range() {
        let title = "#接龙\n周六羽毛球，写名字和几点到\n\n1. 张三 9点\n2. 李四 10点 🏸\n3. 王五";
        let items: Vec<String> = ["张三 9点", "李四 10点 🏸", "王五"].iter().map(|e| note_item(&range(title, e), None)).collect();
        let sol = solitaire(&range(title, "#接龙"), &range(title, "周六羽毛球，写名字和几点到"), "0-0", &items);
        assert_eq!(note_text(&note_xml(title, &sol)), format!("[接龙] 共 3 条\n{title}"));
    }

    #[test]
    fn group_note_list_comes_from_the_note_when_the_title_lacks_it() {
        let title = "#接龙 周六羽毛球";
        let items = [note_item("0-0", Some("张三")), note_item("0-0", Some("李四"))];
        let text = note_text(&note_xml(title, &solitaire(&range(title, title), "0-0", "0-0", &items)));
        assert_eq!(text, "[接龙] 共 2 条\n#接龙 周六羽毛球\n\n1. 张三\n2. 李四");
    }

    #[test]
    fn group_note_that_cannot_be_read_shows_its_title() {
        let title = "#接龙 晚饭\n\n1. 张三\n2. 李四";
        let good = note_item(&range(title, "张三"), None);
        for xml in [
            format!("<msg><appmsg><title>{title}</title><type>53</type><extinfo /></appmsg></msg>"),
            note_xml(title, "not a note"),
            note_xml(title, "<other><tt>0-2</tt></other>"),
            note_xml(title, "<!DOCTYPE s [<!ENTITY x \"y\">]><solitaire><tt>0-2</tt><content/></solitaire>"),
            note_xml(title, &solitaire("0-200", "0-0", "0-0", std::slice::from_ref(&good))), // past the end
            note_xml(title, &solitaire("0-6", "3-0", "0-0", std::slice::from_ref(&good))), // an offset with no length
            note_xml(title, &solitaire("0-6", "0-0", "0-0", &[good.clone(), note_item("x", None)])), // an entry unread
            note_xml(title, &solitaire("0-6", "0-0", "0-0", &[good]).replace("<content>", "<other>").replace("</content>", "</other>")),
        ] {
            assert_eq!(note_text(&xml), format!("[接龙] 共 2 条\n{title}"), "{xml}");
        }
        assert_eq!(note_text("<msg><appmsg><title></title><type>53</type></appmsg></msg>"), "[接龙]");
        // a title with no numbered lines and nothing else to go by: no count
        assert_eq!(note_text("<msg><appmsg><title>#接龙 周六</title><type>53</type></appmsg></msg>"), "[接龙] #接龙 周六");
        // a link card is still a link
        assert_eq!(note_text("<msg><appmsg><title>t</title><type>5</type></appmsg></msg>"), "[链接] t");
    }

    #[test]
    fn group_note_too_many_entries_shows_its_title() {
        let names: Vec<String> = (1..=201).map(|n| format!("成员{n}")).collect();
        let list = |k: usize| names[..k].iter().enumerate().map(|(i, e)| format!("{}. {e}", i + 1)).collect::<Vec<_>>().join("\n");
        let items = |k: usize| names[..k].iter().map(|e| note_item("0-0", Some(e))).collect::<Vec<_>>();
        // 200 entries (agent-wechat's MAX_ENTRIES) are written out from the note
        let title = format!("#接龙\n\n{}", list(200));
        let xml = note_xml(&title, &solitaire("0-3", "0-0", "0-0", &items(200)));
        assert_eq!(solitaire_of(&xml, &title).map(|(_, n)| n), Some(200));
        assert_eq!(note_text(&xml), format!("[接龙] 共 200 条\n{title}"));
        // 201: the title as it is, counted by its numbered lines
        let title = format!("#接龙\n\n{}", list(201));
        let xml = note_xml(&title, &solitaire("0-3", "0-0", "0-0", &items(201)));
        assert_eq!(solitaire_of(&xml, &title), None);
        assert_eq!(note_text(&xml), format!("[接龙] 共 201 条\n{title}"));
    }

    #[test]
    fn group_note_cannot_grow_past_a_title() {
        // a 16 KB title and entries that each select all of it: 200 of them would make 3.2 MB of one message
        let title = "x".repeat(16 * 1024);
        let whole = format!("0-{}", 16 * 1024);
        let xml = note_xml(&title, &solitaire("0-0", "0-0", "0-0", &vec![note_item(&whole, None); 200]));
        assert_eq!(solitaire_of(&xml, &title), None);
        let text = note_text(&xml);
        assert_eq!(text, format!("[接龙] {title}"), "the title as it is");
        // the bound is NOTE_TITLE_MOST written out: 7 such entries fit (114,717 bytes), 8 do not (131,105)
        let seven = solitaire_of(&note_xml(&title, &solitaire("0-0", "0-0", "0-0", &vec![note_item(&whole, None); 7])), &title);
        assert_eq!(seven.map(|(t, n)| (t.len() <= NOTE_TITLE_MOST, n)), Some((true, 7)));
        let eight = note_xml(&title, &solitaire("0-0", "0-0", "0-0", &vec![note_item(&whole, None); 8]));
        assert_eq!(solitaire_of(&eight, &title), None);
    }

    #[test]
    fn numbered_lines_of_a_note() {
        assert_eq!(numbered_lines("#接龙 晚饭\n\n1. 张三\n2.\n10. 李四\n说明 3. 王五\n12345. 太长\n4.x\n5、赵六"), 3);
        assert_eq!(numbered_lines("1. a\r\n2. b"), 2);
        assert_eq!(numbered_lines(""), 0);
    }

    #[test]
    fn inline_data() {
        let mut silk = vec![2u8];
        silk.extend_from_slice(b"#!SILK_V3");
        silk.extend_from_slice(&[1, 0, 9]);
        assert!(inline_media(34, &silk).is_some());
        assert!(inline_media(34, b"not silk at all").is_none());
        assert!(inline_media(3, &[0xff, 0xd8, 0xff, 0xe0]).is_some());
        assert!(inline_media(3, b"wxgf....").is_none());
        assert!(inline_media(1, &[0xff, 0xd8, 0xff]).is_none());
    }

    #[test]
    fn group_ids() {
        assert!(is_group("1@chatroom") && is_group("2@im.chatroom") && is_group("3@qy_g"));
        assert!(!is_group("wxid_bob") && !is_group("x@openim"));
    }

    #[test]
    fn a_read_on_the_phone() {
        let xml = "<msg><op id='2'><username>1@chatroom</username><name>lastMessage</name><arg>x</arg></op></msg>";
        let r = Raw { chat: "1@chatroom", from: "wxid_me", outgoing: true, server_id: "9", message_type: 51, content: xml, created_at: 1_700_000_100, msgsource: None };
        assert_eq!(read_control(&r, "wxid_me"), Some(("1@chatroom".to_string(), 1_700_000_100)));
        let elsewhere = Raw { chat: "2@chatroom", ..r };
        assert_eq!(read_control(&elsewhere, "wxid_me"), None, "the outer chat must be the one it names");
        let other = Raw { from: "wxid_bob", outgoing: false, ..r };
        assert_eq!(read_control(&other, "wxid_me"), None);
        // DelContact: {1: {1: "id"}, 2: 0}
        let id = b"123@chatroom";
        let mut inner = vec![0x0a, id.len() as u8];
        inner.extend_from_slice(id);
        let mut payload = vec![0x0a, inner.len() as u8];
        payload.extend_from_slice(&inner);
        payload.extend_from_slice(&[0x10, 0x00]);
        assert_eq!(deleted_contact(&payload).unwrap(), "123@chatroom");
        assert!(deleted_contact(&[0x0a, 0x02, 0x0a, 0x00]).is_err(), "an empty identity");
        let unnamed = Raw { content: "<msg><op id='2'><username>1@chatroom</username></op></msg>", ..r };
        assert_eq!(read_control(&unnamed, "wxid_me"), None, "only the lastMessage controls");
        let op9 = Raw { content: "<msg><op id='9'><username>x</username></op></msg>", ..r };
        assert_eq!(read_control(&op9, "wxid_me"), None);
    }

    #[test]
    fn rendered_mentions() {
        let (t, s) = render_mentions("你好", &[("wxid_bob".into(), "Bob".into())]).unwrap();
        assert_eq!(t, "@Bob\u{2005}你好");
        assert_eq!(s.unwrap(), "<msgsource><atuserlist>wxid_bob</atuserlist><alnode><fr>1</fr></alnode></msgsource>");
        assert!(render_mentions("x", &[("notify@all".into(), "all".into())]).is_err());
        assert!(render_mentions("x", &[("a,b".into(), "x".into())]).is_err());
        let (t, _) = render_mentions("x", &[("wxid_b".into(), "bad\nname".into())]).unwrap();
        assert_eq!(t, "@wxid_b\u{2005}x");
    }

    #[test]
    fn recall_10002_extracts_newmsgid_and_keeps_content_empty() {
        let xml = "<sysmsg type=\"revokemsg\"><revokemsg><session>wxid_bob</session><msgid>11111</msgid><newmsgid>888888999999</newmsgid><replacemsg><![CDATA[\"Bob\"撤回了一条消息]]></replacemsg></revokemsg></sysmsg>";
        let (e, q) = normalize(&raw("wxid_bob", "wxid_bob", false, 10002, xml, None), "wxid_me", "live");
        assert_eq!(e["type"], "SYSTEM");
        assert_eq!(e["wire_type"], 10002);
        assert_eq!(e["text"], "[撤回了一条消息]");
        assert_eq!(e["recalled_id"], "888888999999");
        assert_eq!(e["content"], "", "raw XML must never leak into content");
        assert!(q.is_none());
    }

    #[test]
    fn recall_10002_group_envelope_and_msgid_fallback() {
        let group_xml = "wxid_bob:\n<sysmsg type=\"revokemsg\"><revokemsg><session>1@chatroom</session><msgid>555666</msgid><newmsgid>0</newmsgid></revokemsg></sysmsg>";
        let (e, _) = normalize(&raw("1@chatroom", "1@chatroom", false, 10002, group_xml, None), "wxid_me", "live");
        assert_eq!(e["sender"], "wxid_bob");
        assert_eq!(e["recalled_id"], "555666", "falls back to <msgid> when <newmsgid> is 0");
        assert_eq!(e["content"], "");

        let only_msgid = "<revokemsg><msgid>777888</msgid></revokemsg>";
        assert_eq!(revoked_id(only_msgid).as_deref(), Some("777888"));

        // Non-revoke or malformed 10002 payload: omitted cleanly, never panics or leaks content.
        let other = "<sysmsg type=\"pat\"><pat><fromusername>wxid_bob</fromusername></pat></sysmsg>";
        let (e2, _) = normalize(&raw("wxid_bob", "wxid_bob", false, 10002, other, None), "wxid_me", "live");
        assert!(e2.get("recalled_id").is_none());
        assert_eq!(e2["content"], "");

        let malformed = "<revokemsg><newmsgid>not closed";
        let (e3, _) = normalize(&raw("wxid_bob", "wxid_bob", false, 10002, malformed, None), "wxid_me", "live");
        assert!(e3.get("recalled_id").is_none());
        assert_eq!(e3["content"], "");
    }

    #[test]
    fn recall_10002_with_empty_server_id_still_emits_recalled_id() {
        let xml = "<sysmsg type=\"revokemsg\"><revokemsg><session>wxid_bob</session><newmsgid>9900112233</newmsgid></revokemsg></sysmsg>";
        let r = Raw {
            chat: "wxid_bob",
            from: "wxid_bob",
            outgoing: false,
            server_id: "",
            message_type: 10002,
            content: xml,
            created_at: 1_700_000_000,
            msgsource: None,
        };
        let (e, q) = normalize(&r, "wxid_me", "live");
        assert_eq!(e["id"], "");
        assert_eq!(e["wire_type"], 10002);
        assert_eq!(e["recalled_id"], "9900112233");
        assert!(q.is_none());
    }

    #[test]
    fn oversized_chat_record_over_256kib_preserves_items_and_marks_truncated() {
        // 1) >256 KiB XML (e.g. 30 entries x 10 KiB = ~300 KiB): no longer returns empty list!
        let big_line = "长内容".repeat(1200); // ~10.8 KiB UTF-8 each
        let mut inner = String::from("<recordinfo><title>超长合并转发</title><datalist>");
        for i in 0..30 {
            inner.push_str(&format!(
                "<dataitem datatype=\"1\" dataid=\"d{i}\"><sourcename>Bob</sourcename><datadesc>第{i}条-{big_line}</datadesc></dataitem>"
            ));
        }
        inner.push_str("</datalist></recordinfo>");
        assert!(inner.len() > 256 * 1024, "test payload must exceed legacy 256 KiB limit");
        let xml = format!(
            "<msg><appmsg><title>超长合并转发</title><type>19</type><recorditem><![CDATA[{inner}]]></recorditem></appmsg></msg>"
        );
        let (e, _) = normalize(&raw("wxid_bob", "wxid_bob", false, 49, &xml, None), "wxid_me", "live");
        let m = &e["media"];
        assert_eq!(m["kind"], "record");
        let items = m["items"].as_array().unwrap();
        assert_eq!(items.len(), 30);
        assert!(m.get("truncated").is_none());

        // 2) >200 items: retains first 200 items AND sets media.truncated = true.
        let mut many = String::from("<recordinfo><title>超多条</title><datalist>");
        for i in 0..205 {
            many.push_str(&format!(
                "<dataitem datatype=\"1\" dataid=\"m{i}\"><sourcename>Ann</sourcename><datadesc>消息{i}</datadesc></dataitem>"
            ));
        }
        many.push_str("</datalist></recordinfo>");
        let xml_many = format!(
            "<msg><appmsg><title>超多条</title><type>19</type><recorditem><![CDATA[{many}]]></recorditem></appmsg></msg>"
        );
        let m_many = media_info(49, &xml_many).unwrap();
        assert_eq!(m_many["items"].as_array().unwrap().len(), 200);
        assert_eq!(m_many["truncated"], Value::Bool(true));

        // 3) Exceeding 512 KiB extracted budget: retains parsed prefix AND sets media.truncated = true.
        let huge_line = "B".repeat(20_000);
        let mut huge = String::from("<recordinfo><title>超字节预算</title><datalist>");
        for i in 0..40 {
            huge.push_str(&format!(
                "<dataitem datatype=\"1\" dataid=\"h{i}\"><sourcename>Caro</sourcename><datadesc>{huge_line}</datadesc></dataitem>"
            ));
        }
        huge.push_str("</datalist></recordinfo>");
        let xml_huge = format!(
            "<msg><appmsg><title>超字节预算</title><type>19</type><recorditem><![CDATA[{huge}]]></recorditem></appmsg></msg>"
        );
        let m_huge = media_info(49, &xml_huge).unwrap();
        let huge_items = m_huge["items"].as_array().unwrap();
        assert!(!huge_items.is_empty() && huge_items.len() < 40);
        assert_eq!(m_huge["truncated"], Value::Bool(true));
    }

    #[test]
    fn oversized_forward_handles_whitespace_newlines_cdata_and_node_limit() {
        let item_xml = "<dataitem datatype=\"1\"><sourcename>Alice</sourcename><sourcetime>2026-12-24 10:00</sourcetime><datadesc>hello</datadesc></dataitem>";
        let filler = "x".repeat(RECORD_XML_PARSE_MAX + 1024);

        // 1) >4 MiB with whitespace + newlines around <type>19</type> and CDATA recorditem
        let ws_xml = format!(
            "<msg><appmsg><title>超长转发</title><type>\n  19 \t\n</type><recorditem><![CDATA[<recordinfo><datalist>{item_xml}</datalist><pad>{filler}</pad></recordinfo>]]></recorditem></appmsg></msg>"
        );
        let m1 = media_info(49, &ws_xml).expect("oversized whitespace <type> 19 must be recognized");
        assert_eq!(m1["kind"], "record");
        assert_eq!(m1["title"], "超长转发");
        assert_eq!(m1["truncated"], Value::Bool(true));
        assert_eq!(m1["items"].as_array().unwrap().len(), 1);
        assert_eq!(m1["items"][0]["who"], "Alice");
        assert_eq!(m1["items"][0]["text"], "hello");

        // 2) >4 MiB with <![CDATA[19]]> wrapped <type> and XML-escaped <recorditem>
        let esc_item = item_xml.replace('&', "&amp;").replace('<', "&lt;").replace('>', "&gt;");
        let cdata_xml = format!(
            "<msg><appmsg><title><![CDATA[CDATA转发]]></title><type>\n <![CDATA[ 19 ]]>\n</type><recorditem>&lt;recordinfo&gt;&lt;datalist&gt;{esc_item}&lt;/datalist&gt;&lt;pad&gt;{filler}&lt;/pad&gt;&lt;/recordinfo&gt;</recorditem></appmsg></msg>"
        );
        let m2 = media_info(49, &cdata_xml).expect("oversized CDATA <type> 19 must be recognized");
        assert_eq!(m2["kind"], "record");
        assert_eq!(m2["title"], "CDATA转发");
        assert_eq!(m2["truncated"], Value::Bool(true));
        assert_eq!(m2["items"].as_array().unwrap().len(), 1);
        assert_eq!(m2["items"][0]["who"], "Alice");
        let (norm_ev, _) = normalize(&raw("wxid_alice", "wxid_alice", false, 49, &cdata_xml, None), "wxid_me", "live");
        assert_eq!(norm_ev["type"], "CARD");
        assert_eq!(norm_ev["text"], "[聊天记录] CDATA转发");
        assert_eq!(norm_ev["media"]["truncated"], Value::Bool(true));

        // 3) <=4 MiB but >20,000 XML nodes hits node limit and STILL emits truncated: true instead of dropping to None
        let many_items = "<dataitem datatype=\"1\"><sourcename>Bob</sourcename><datadesc>hi</datadesc></dataitem>".repeat(5_500);
        let node_heavy_record = format!("<recordinfo><datalist>{many_items}</datalist></recordinfo>");
        assert!(node_heavy_record.len() < RECORD_XML_PARSE_MAX);
        let (rec_items, rec_trunc) = record_items_checked(&node_heavy_record);
        assert!(rec_trunc, "record_items_checked must flag truncated when node count exceeds XML_MAX_NODES");
        assert!(!rec_items.is_empty());
        assert!(rec_items.len() <= RECORD_MAX_ITEMS);

        let node_heavy_outer = format!(
            "<msg><appmsg><title>多节点转发</title><type><![CDATA[19]]></type><recorditem>{node_heavy_record}</recorditem></appmsg></msg>"
        );
        assert!(node_heavy_outer.len() < RECORD_XML_PARSE_MAX);
        let m3 = media_info(49, &node_heavy_outer).expect("node-limit forward must emit truncated record, not None");
        assert_eq!(m3["kind"], "record");
        assert_eq!(m3["truncated"], Value::Bool(true));
        assert!(!m3["items"].as_array().unwrap().is_empty());

        // 4) Non-19 oversized XML with nested <type>19</type> inside <recorditem> must NOT be misclassified as type 19
        let non19 = format!(
            "<msg><appmsg><title>普通链接</title><type>5</type><recorditem><![CDATA[<type>19</type>{filler}]]></recorditem></appmsg></msg>"
        );
        assert!(media_info(49, &non19).is_none());
    }

    fn pad_crossing_scan_max(prefix_len: usize) -> String {
        assert!(prefix_len < APPMSG_HEADER_SCAN_MAX);
        let rem = APPMSG_HEADER_SCAN_MAX - prefix_len;
        let align = if rem % 3 == 0 { "a" } else { "" };
        let count = (rem / 3) + 10;
        format!("{align}{}", "中".repeat(count))
    }

    #[test]
    fn slice_prefix_utf8_aligns_multibyte_boundaries() {
        assert_eq!(slice_prefix_utf8("", 0), "");
        assert_eq!(slice_prefix_utf8("", 10), "");
        // 'a' (1B) + 'é' (2B) + '中' (3B) + '😀' (4B) = 10B
        let s = "aé中😀";
        assert_eq!(slice_prefix_utf8(s, 0), "");
        assert_eq!(slice_prefix_utf8(s, 1), "a");
        assert_eq!(slice_prefix_utf8(s, 2), "a");
        assert_eq!(slice_prefix_utf8(s, 3), "aé");
        assert_eq!(slice_prefix_utf8(s, 4), "aé");
        assert_eq!(slice_prefix_utf8(s, 5), "aé");
        assert_eq!(slice_prefix_utf8(s, 6), "aé中");
        assert_eq!(slice_prefix_utf8(s, 7), "aé中");
        assert_eq!(slice_prefix_utf8(s, 8), "aé中");
        assert_eq!(slice_prefix_utf8(s, 9), "aé中");
        assert_eq!(slice_prefix_utf8(s, 10), "aé中😀");
        assert_eq!(slice_prefix_utf8(s, 99), "aé中😀");
    }

    #[test]
    fn extract_appmsg_header_tag_head_branch_utf8_boundary_64kib() {
        let app_prefix = "<appmsg><title>中文头部标题</title><type>19</type><des>";
        let pad = pad_crossing_scan_max(app_prefix.len());
        let xml = format!(
            "<msg>{app_prefix}{pad}</des><recorditem><![CDATA[<recordinfo><datalist><dataitem datatype=\"1\"><sourcename>张三</sourcename><datadesc>内容</datadesc></dataitem></datalist></recordinfo>]]></recorditem></appmsg></msg>"
        );
        let app_start = xml.find("<appmsg").unwrap();
        let app = &xml[app_start..];
        let ri_start = app.find("<recorditem").unwrap();
        assert!(ri_start > APPMSG_HEADER_SCAN_MAX);
        assert!(!app.is_char_boundary(APPMSG_HEADER_SCAN_MAX), "65536 must land inside a 3-byte Chinese char");

        assert_eq!(extract_appmsg_header_tag(&xml, "title").as_deref(), Some("中文头部标题"));
        assert_eq!(extract_appmsg_header_tag(&xml, "type").as_deref(), Some("19"));
        assert!(is_appmsg_type_19(&xml));
        assert_eq!(extract_appmsg_header_tag(&xml, "des"), None);

        // Malformed outer XML forces the fallback header-tag scan path in both normalize() and media_info().
        let malformed = format!("{xml}<unclosed");
        let (ev, _) = normalize(&raw("wxid_alice", "wxid_alice", false, 49, &malformed, None), "wxid_me", "live");
        assert_eq!(ev["type"], "CARD");
        assert_eq!(ev["text"], "[聊天记录] 中文头部标题");
        assert_eq!(ev["media"]["kind"], "record");
        assert_eq!(ev["media"]["title"], "中文头部标题");
        assert_eq!(ev["media"]["truncated"], Value::Bool(true));
        assert_eq!(ev["media"]["items"].as_array().unwrap().len(), 1);
    }

    #[test]
    fn extract_appmsg_header_tag_tail_branch_utf8_boundary_64kib() {
        let tail_prefix = "<title>中文尾部标题</title><type>19</type><ext>";
        let pad = pad_crossing_scan_max(tail_prefix.len());
        let xml = format!(
            "<msg><appmsg><recorditem><![CDATA[<recordinfo><datalist><dataitem datatype=\"1\"><sourcename>李四</sourcename><datadesc>尾部测试</datadesc></dataitem></datalist></recordinfo>]]></recorditem>{tail_prefix}{pad}</ext></appmsg></msg>"
        );
        let ri_end = xml.rfind("</recorditem>").unwrap() + "</recorditem>".len();
        let tail = &xml[ri_end..];
        assert!(tail.len() > APPMSG_HEADER_SCAN_MAX);
        assert!(!tail.is_char_boundary(APPMSG_HEADER_SCAN_MAX), "65536 must land inside a 3-byte Chinese char");

        assert_eq!(extract_appmsg_header_tag(&xml, "title").as_deref(), Some("中文尾部标题"));
        assert_eq!(extract_appmsg_header_tag(&xml, "type").as_deref(), Some("19"));
        assert!(is_appmsg_type_19(&xml));
        assert_eq!(extract_appmsg_header_tag(&xml, "ext"), None);

        let malformed = format!("{xml}<unclosed");
        let (ev, _) = normalize(&raw("wxid_bob", "wxid_bob", false, 49, &malformed, None), "wxid_me", "live");
        assert_eq!(ev["type"], "CARD");
        assert_eq!(ev["text"], "[聊天记录] 中文尾部标题");
        assert_eq!(ev["media"]["kind"], "record");
        assert_eq!(ev["media"]["title"], "中文尾部标题");
        assert_eq!(ev["media"]["truncated"], Value::Bool(true));
        assert_eq!(ev["media"]["items"].as_array().unwrap().len(), 1);
    }

    #[test]
    fn extract_appmsg_header_tag_no_recorditem_branch_utf8_boundary_64kib() {
        let app_prefix = "<appmsg><title>无记录项中文标题</title><type>19</type><des>";
        let pad = pad_crossing_scan_max(app_prefix.len());
        let xml = format!("<msg>{app_prefix}{pad}</des></appmsg></msg>");
        let app_start = xml.find("<appmsg").unwrap();
        let app = &xml[app_start..];
        assert!(!app.contains("<recorditem"));
        assert!(app.len() > APPMSG_HEADER_SCAN_MAX);
        assert!(!app.is_char_boundary(APPMSG_HEADER_SCAN_MAX), "65536 must land inside a 3-byte Chinese char");

        assert_eq!(extract_appmsg_header_tag(&xml, "title").as_deref(), Some("无记录项中文标题"));
        assert_eq!(extract_appmsg_header_tag(&xml, "type").as_deref(), Some("19"));
        assert!(is_appmsg_type_19(&xml));
        assert_eq!(extract_appmsg_header_tag(&xml, "des"), None);

        // Non-19 large Chinese XML without <recorditem> must not panic and must not be misclassified.
        let non19_prefix = "<appmsg><title>普通中文超长卡片</title><type>5</type><des>";
        let non19_pad = pad_crossing_scan_max(non19_prefix.len());
        let non19_xml = format!("<msg>{non19_prefix}{non19_pad}</des></appmsg></msg><unclosed");
        let non19_app = &non19_xml[non19_xml.find("<appmsg").unwrap()..];
        assert!(!non19_app.is_char_boundary(APPMSG_HEADER_SCAN_MAX));
        assert!(!is_appmsg_type_19(&non19_xml));
        assert!(media_info(49, &non19_xml).is_none());
        let (ev, _) = normalize(&raw("wxid_bob", "wxid_bob", false, 49, &non19_xml, None), "wxid_me", "live");
        assert_eq!(ev["type"], "CARD");
        assert_eq!(ev["text"], "[卡片消息]");
    }
}
