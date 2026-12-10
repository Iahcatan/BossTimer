# SKYNET V232 - Hive Manual Notice Link Input
# This module is intentionally isolated from Boss Timer, Firebase listeners,
# TTS, Voice, Attendance, and the existing Discord command callbacks.
from __future__ import annotations

import asyncio
import hashlib
import html
import json
import os
import re
import time
from datetime import datetime, timedelta
from html.parser import HTMLParser
from urllib.parse import parse_qs, urlencode, urljoin, urlsplit, urlunsplit
from zoneinfo import ZoneInfo

import aiohttp
import discord


HIVE_NOTICE_LIST_URL = "https://withhive.com/notice/game/32"
HIVE_NOTICE_FIREBASE_PATH = "website_monitor/twom"
HIVE_NOTICE_LOCAL_KEY = "hive_notice_monitor_twom"
HIVE_TZ = ZoneInfo("Asia/Bangkok")
HIVE_TRANSLATE_URL = "https://api.mymemory.translated.net/get"

# Conservative resource limits: one list request/week, at most three detail
# requests/week, and bounded translation requests only for newly discovered posts.
MAX_RESPONSE_BYTES = 1_500_000
MAX_NEW_NOTICES_PER_RUN = 3
MAX_KNOWN_IDS = 200
MAX_NOTICE_TEXT_CHARS = 1_050
MAX_TRANSLATION_CHUNK_BYTES = 450
HTTP_TIMEOUT_SECONDS = 12
FIREBASE_TIMEOUT_SECONDS = 8
MANUAL_CHECK_COOLDOWN_SECONDS = 15 * 60

DEFAULT_STATE = {
    "enabled": False,
    "translation_enabled": True,
    "notifications_enabled": True,
    "channel_id": None,
    "guild_id": None,
    "seeded": False,
    "known_ids": [],
    "etag": None,
    "last_modified": None,
    "last_attempt_week": None,
    "last_checked_at": None,
    "last_success_at": None,
    "last_error": None,
    "last_result": None,
    "last_manual_submit_at": None,
    "last_manual_url": None,
}


class HiveNoticeMonitorError(Exception):
    """Base error for safe monitor failures."""


class HiveNoticeAccessChallenge(HiveNoticeMonitorError):
    """The Hive page requires a human/security verification step."""


class HiveNoticeParseError(HiveNoticeMonitorError):
    """The response was reachable but did not contain a usable notice list."""


class _HiveHTMLParser(HTMLParser):
    """Bounded stdlib parser; reads static HTML only and never executes page scripts."""

    def __init__(self):
        super().__init__(convert_charrefs=True)
        self.visible_text = []
        self.anchors = []
        self.scripts = []
        self.blocks = []
        self._active_anchor = None
        self._active_script = None
        self._block_stack = []
        self._skip_depth = 0
        self._skip_tags = {"style", "noscript", "svg", "canvas"}
        self._offset = 0

    def handle_starttag(self, tag, attrs):
        tag = (tag or "").lower()
        attrs = {str(k).lower(): (v or "") for k, v in attrs}
        if tag in self._skip_tags:
            self._skip_depth += 1
            return
        if tag == "script":
            self._active_script = []
            return
        if tag in {"tr", "li", "article"}:
            self._block_stack.append({"tag": tag, "attrs": attrs, "text": [], "anchors": []})
        if tag == "a":
            self._active_anchor = {
                "href": attrs.get("href", ""),
                "attrs": attrs,
                "text": [],
                "start": self._offset,
                "block": self._block_stack[-1] if self._block_stack else None,
            }

    def handle_startendtag(self, tag, attrs):
        self.handle_starttag(tag, attrs)
        self.handle_endtag(tag)

    def handle_data(self, data):
        if self._skip_depth:
            return
        if self._active_script is not None:
            self._active_script.append(data)
            return
        if data:
            clean = data.strip()
            if clean:
                self.visible_text.append(clean)
                self._offset += len(clean) + 1
                for block in self._block_stack:
                    block["text"].append(clean)
            if self._active_anchor is not None:
                self._active_anchor["text"].append(data)

    def handle_entityref(self, name):
        self.handle_data(html.unescape(f"&{name};"))

    def handle_charref(self, name):
        self.handle_data(html.unescape(f"&#{name};"))

    def handle_endtag(self, tag):
        tag = (tag or "").lower()
        if tag in self._skip_tags:
            self._skip_depth = max(0, self._skip_depth - 1)
            return
        if tag == "script" and self._active_script is not None:
            self.scripts.append("".join(self._active_script))
            self._active_script = None
            return
        if tag == "a" and self._active_anchor is not None:
            item = self._active_anchor
            item["text"] = " ".join(" ".join(item["text"]).split())
            item["end"] = self._offset
            block = item.pop("block", None)
            if block is not None:
                block["anchors"].append(item)
            else:
                self.anchors.append(item)
            self._active_anchor = None
            return
        if tag in {"tr", "li", "article"}:
            for index in range(len(self._block_stack) - 1, -1, -1):
                if self._block_stack[index]["tag"] == tag:
                    block = self._block_stack.pop(index)
                    block_text = _clean_text("\n".join(block["text"]))
                    block["text"] = block_text
                    self.blocks.append(block)
                    for item in block["anchors"]:
                        item["block_text"] = block_text
                        self.anchors.append(item)
                    break


def _clean_text(value: str) -> str:
    value = html.unescape(str(value or ""))
    value = value.replace("\u200b", " ").replace("\xa0", " ")
    value = re.sub(r"[\t\r\f\v ]+", " ", value)
    value = re.sub(r"\n\s*\n+", "\n\n", value)
    return value.strip()


def _safe_hive_url(value: str, base: str = HIVE_NOTICE_LIST_URL) -> str:
    url = urljoin(base, str(value or "").strip())
    parsed = urlsplit(url)
    if parsed.scheme not in {"http", "https"}:
        return ""
    host = (parsed.hostname or "").lower()
    if host not in {"withhive.com", "www.withhive.com"}:
        return ""
    # Remove fragments only; preserve query parameters that may identify a notice.
    return urlunsplit((parsed.scheme, parsed.netloc, parsed.path, parsed.query, ""))


def _validate_manual_notice_url(value: str) -> str:
    """Validate a user-supplied Hive article URL; never accept arbitrary hosts."""
    raw = str(value or "").strip()
    if not raw or len(raw) > 1000:
        raise HiveNoticeMonitorError("กรุณาระบุลิงก์ประกาศ Hive ที่ถูกต้อง (ไม่เกิน 1,000 ตัวอักษร)")
    try:
        parsed = urlsplit(raw)
        port = parsed.port
    except ValueError as exc:
        raise HiveNoticeMonitorError("รูปแบบ URL ไม่ถูกต้อง") from exc
    host = (parsed.hostname or "").lower()
    if parsed.scheme.lower() != "https":
        raise HiveNoticeMonitorError("ลิงก์ประกาศต้องใช้ HTTPS เท่านั้น")
    if host not in {"withhive.com", "www.withhive.com"}:
        raise HiveNoticeMonitorError("อนุญาตเฉพาะลิงก์จาก withhive.com หรือ www.withhive.com เท่านั้น")
    if parsed.username or parsed.password or (port not in (None, 443)):
        raise HiveNoticeMonitorError("URL มีข้อมูลผู้ใช้หรือพอร์ตที่ไม่ได้รับอนุญาต")
    path = re.sub(r"/{2,}", "/", parsed.path or "/").rstrip("/")
    list_path = urlsplit(HIVE_NOTICE_LIST_URL).path.rstrip("/")
    query = parse_qs(parsed.query)
    record_keys = {"id", "no", "idx", "seq", "noticeid", "notice_id", "notice_idx", "noticeno", "notice_no"}
    has_record_query = any(str(key).lower() in record_keys for key in query)
    if not (path.lower().startswith("/notice/") or "/notice/" in path.lower()):
        raise HiveNoticeMonitorError("ลิงก์ต้องเป็นหน้าประกาศ Hive ภายใต้ /notice/ ไม่ใช่หน้าเว็บทั่วไป")
    if path.lower() == list_path.lower() and not has_record_query:
        raise HiveNoticeMonitorError("ลิงก์นี้เป็นหน้ารวมประกาศ ไม่ใช่ลิงก์ประกาศรายเรื่อง กรุณาเปิดประกาศแล้วคัดลอก URL จากหน้านั้น")
    return urlunsplit(("https", host, path or "/", parsed.query, ""))


def _date_from_context(value: str) -> str:
    match = re.search(r"\b(20\d{2})[-/.](\d{1,2})[-/.](\d{1,2})\b", value or "")
    if not match:
        return ""
    try:
        return f"{int(match.group(1)):04d}-{int(match.group(2)):02d}-{int(match.group(3)):02d}"
    except Exception:
        return ""


def _category_th(value: str) -> str:
    raw = str(value or "")
    lowered = raw.lower()
    if any(token in lowered for token in ("점검", "maintenance", "patch", "update")):
        return "ปิดปรับปรุง / อัปเดต"
    if any(token in lowered for token in ("이벤트", "event", "กิจกรรม")):
        return "กิจกรรม"
    return "ประกาศ"


def _explicit_notice_id(attrs: dict, url: str) -> str:
    for key in ("data-id", "data-no", "data-idx", "data-notice-id", "data-seq", "notice_id", "noticeid"):
        value = str(attrs.get(key, "")).strip()
        if value and len(value) < 100:
            return value
    # HTML element IDs are often static names such as "notice_list". Only use an
    # element ID when it looks like a real record identifier.
    element_id = str(attrs.get("id", "")).strip()
    if element_id and len(element_id) < 100 and re.fullmatch(r"[A-Za-z0-9_-]{3,80}", element_id):
        if re.search(r"\d", element_id):
            return element_id
    try:
        params = parse_qs(urlsplit(url).query)
        for key in ("id", "no", "idx", "seq", "noticeid", "notice_id", "notice_idx", "noticeNo", "notice_no"):
            values = params.get(key) or params.get(key.lower())
            if values and str(values[0]).strip():
                return str(values[0]).strip()
    except Exception:
        pass
    onclick = str(attrs.get("onclick", ""))
    for pattern in (
        r"(?:notice|idx|seq|no|id)[^0-9]{0,12}(\d{2,})",
        r"(?:view|detail|read|go)[A-Za-z_]*\s*\(\s*['\"]?(\d{2,})",
    ):
        match = re.search(pattern, onclick, re.I)
        if match:
            return match.group(1)
    return ""


def _anchor_target_url(attrs: dict, href: str) -> str:
    """Return only a same-site URL explicitly present in the markup/handler."""
    raw_values = [href]
    for key in ("data-href", "data-url", "data-link", "data-detail-url", "data-target-url"):
        if attrs.get(key):
            raw_values.append(str(attrs[key]))
    onclick = str(attrs.get("onclick", ""))
    # Extract a literal same-site path from common navigation handlers; do not run JS.
    for match in re.findall(r"['\"]((?:https?://withhive\.com)?/[^'\"]{1,500})['\"]", onclick, re.I):
        raw_values.append(match)
    for raw in raw_values:
        raw = str(raw or "").strip()
        if not raw or raw.lower().startswith(("javascript:", "data:")):
            continue
        safe = _safe_hive_url(raw)
        if safe:
            parsed_safe = urlsplit(safe)
            is_list_path = parsed_safe.path.rstrip("/") == urlsplit(HIVE_NOTICE_LIST_URL).path.rstrip("/")
            query = parse_qs(parsed_safe.query)
            has_record_query = any(
                key.lower() in {"id", "no", "idx", "seq", "noticeid", "notice_id", "notice_idx", "noticeno", "notice_no"}
                for key in query
            )
            if not is_list_path or has_record_query:
                return safe
    return ""


def _has_security_challenge(body: str, visible_text: str = "") -> bool:
    # Inspect raw HTML as well as visible text. Hive/edge verification text can be
    # placed inside <noscript>, iframes, or hidden markup which the text parser skips.
    sample = html.unescape((body or "") + "\n" + (visible_text or "")).lower()
    markers = (
        "please select the checkbox for security procedures",
        "verify you are human",
        "security verification",
        "captcha",
        "cf-chl-",
        "cf_clearance",
        "challenge-platform",
        "recaptcha",
        "hcaptcha",
    )
    return any(marker in sample for marker in markers)


def _candidate_from_parts(title: str, context: str, url: str, attrs: dict | None = None) -> dict | None:
    title = _clean_text(title)
    context = _clean_text(context)
    if len(title) < 5 or len(title) > 250:
        return None
    if title.lower() in {"more", "read more", "검색", "search", "x", "공지사항", "점검", "이벤트", "notice", "event"}:
        return None
    attrs = attrs or {}
    date_text = _date_from_context(context)
    explicit_id = _explicit_notice_id(attrs, url)
    # Require notice-specific evidence: a detail route, a row date, or a record ID.
    path = urlsplit(url).path.lower() if url else ""
    list_path = urlsplit(HIVE_NOTICE_LIST_URL).path.lower().rstrip("/")
    route_marker = "" if path.rstrip("/") == list_path else path
    marker = " ".join([route_marker, str(attrs.get("class", "")), str(attrs.get("onclick", ""))]).lower()
    if not ("notice" in marker or "board" in marker or "news" in marker or date_text or explicit_id):
        return None
    safe_url = _safe_hive_url(url) if url else ""
    if not safe_url:
        # If an article row is genuine but its JS click route is opaque, link back to
        # the public list page rather than inventing a detail URL.
        safe_url = HIVE_NOTICE_LIST_URL
    identity_source = explicit_id or f"{title}|{date_text}|{safe_url}"
    item_id = hashlib.sha256(identity_source.encode("utf-8", errors="replace")).hexdigest()[:24]
    return {
        "id": item_id,
        "title": title[:250],
        "date": date_text,
        "category": _category_th(context),
        "url": safe_url,
        "context": context[:500],
    }


def _extract_items_from_html(body: str) -> tuple[list[dict], str, dict]:
    parser = _HiveHTMLParser()
    parser.feed(body or "")
    full_text = _clean_text("\n".join(parser.visible_text))
    candidates = []
    seen = set()

    for anchor in parser.anchors:
        title = _clean_text(anchor.get("text", ""))
        attrs = anchor.get("attrs") or {}
        context = _clean_text(anchor.get("block_text") or "")
        if not context:
            start = max(0, int(anchor.get("start", 0)) - 120)
            end = min(len(full_text), int(anchor.get("end", 0)) + 220)
            context = _clean_text(full_text[start:end])
        url = _anchor_target_url(attrs, str(anchor.get("href") or ""))
        if not url:
            # An href="#" or an onclick-only row may still identify a notice.
            date_or_id = _date_from_context(context) or _explicit_notice_id(attrs, str(anchor.get("href") or ""))
            if date_or_id:
                url = HIVE_NOTICE_LIST_URL
        item = _candidate_from_parts(title, context, url, attrs)
        if item and item["id"] not in seen:
            candidates.append(item)
            seen.add(item["id"])

    # Some page revisions render clickable-free table rows. Accept only rows that
    # contain a real date and a plausible title; this avoids treating menu text as news.
    generic_labels = {"공지사항", "점검", "이벤트", "notice", "event", "subject", "title", "registration date"}
    for block in parser.blocks:
        context = str(block.get("text") or "")
        date_text = _date_from_context(context)
        if not date_text:
            continue
        row_anchors = block.get("anchors") or []
        if row_anchors:
            # Anchored rows were already handled above, including opaque JS hrefs.
            continue
        title_candidates = []
        if not title_candidates:
            title_candidates = [
                _clean_text(line) for line in re.split(r"[\n|]+", context)
                if _clean_text(line) and not _date_from_context(_clean_text(line))
            ]
        title = next((x for x in title_candidates if len(x) >= 5 and x.lower() not in generic_labels), "")
        if not title:
            continue
        block_attrs = block.get("attrs") or {}
        record_url = ""
        for row_anchor in row_anchors:
            row_attrs = row_anchor.get("attrs") or {}
            record_url = _anchor_target_url(row_attrs, str(row_anchor.get("href") or ""))
            if record_url:
                break
        if not record_url:
            record_url = HIVE_NOTICE_LIST_URL
        item = _candidate_from_parts(title, context, record_url, block_attrs)
        if item and item["id"] not in seen:
            candidates.append(item)
            seen.add(item["id"])

    diagnostics = {
        "anchors": len(parser.anchors),
        "scripts": len(parser.scripts),
        "rows": len(parser.blocks),
        "visible_chars": len(full_text),
        "body_bytes": len((body or "").encode("utf-8", errors="replace")),
        "has_notice_detail_path": "notice_detail" in (body or "").lower(),
        "has_security_marker": _has_security_challenge(body or "", full_text),
    }
    return candidates, full_text, diagnostics


def _extract_detail_text(body: str) -> str:
    parser = _HiveHTMLParser()
    parser.feed(body or "")
    text = _clean_text("\n".join(parser.visible_text))
    # Remove common page chrome strings; keep notice copy and dates intact.
    lines = []
    for line in text.splitlines():
        s = line.strip()
        if not s:
            continue
        if s.lower() in {"notice/event", "notice event", "the world of magic", "search", "검색"}:
            continue
        if "please select the checkbox for security procedures" in s.lower():
            continue
        lines.append(s)
    result = _clean_text("\n".join(lines))
    # Cap downstream translation/network volume. Full source remains linked.
    return result[:MAX_NOTICE_TEXT_CHARS]


def _extract_manual_notice_fields(body: str) -> tuple[str, str]:
    """Extract a human-readable title/body from a directly supplied article page.

    Reads static HTML metadata, headings, visible text, and inert embedded JSON only.
    It never executes JavaScript or launches a browser.
    """
    raw = str(body or "")
    title_candidates = []

    # Read Open Graph/title metadata regardless of attribute order.
    for tag in re.findall(r"<meta\b[^>]*>", raw, flags=re.I | re.S)[:300]:
        attrs = {}
        for match in re.finditer(r"([\w:-]+)\s*=\s*(?:\"([^\"]*)\"|'([^']*)'|([^\s/>]+))", tag):
            attrs[match.group(1).lower()] = next((x for x in match.groups()[1:] if x is not None), "")
        key = (attrs.get("property") or attrs.get("name") or "").strip().lower()
        if key in {"og:title", "twitter:title", "title"} and attrs.get("content"):
            title_candidates.append(_clean_text(attrs["content"]))

    for tag in ("h1", "h2", "title"):
        for match in re.findall(rf"<{tag}\b[^>]*>(.*?)</{tag}\s*>", raw, flags=re.I | re.S)[:20]:
            candidate = _clean_text(re.sub(r"<[^>]+>", " ", match))
            if candidate:
                title_candidates.append(candidate)

    source_text = _extract_detail_text(raw)
    json_title = ""
    json_content = ""
    script_parser = _HiveHTMLParser()
    try:
        script_parser.feed(raw)
        inspected = 0
        for script_text in script_parser.scripts:
            for payload in _iter_embedded_json(script_text, max_fragments=10, max_fragment_chars=250_000):
                stack = [payload]
                while stack and inspected < 5000:
                    node = stack.pop()
                    inspected += 1
                    if isinstance(node, dict):
                        title_value = next((node.get(k) for k in ("title", "subject", "noticeTitle", "notice_title", "sj") if isinstance(node.get(k), str) and node.get(k).strip()), "")
                        content_value = next((node.get(k) for k in ("content", "contents", "body", "description", "desc", "noticeContent", "notice_content", "htmlContent") if isinstance(node.get(k), str) and node.get(k).strip()), "")
                        if title_value and not json_title:
                            json_title = _clean_text(title_value)
                        if content_value and len(_clean_text(content_value)) > len(json_content):
                            json_content = _clean_text(re.sub(r"<[^>]+>", " ", content_value))
                        stack.extend(list(node.values())[:200])
                    elif isinstance(node, list):
                        stack.extend(node[:200])
            if json_content:
                break
    except Exception:
        pass

    if json_title:
        title_candidates.insert(0, json_title)
    if json_content and len(json_content) > len(source_text):
        source_text = json_content[:MAX_NOTICE_TEXT_CHARS]

    boilerplate = {
        "the world of magic", "notice/event", "notice event", "notice", "event",
        "withhive", "hive", "home", "search", "검색", "공지사항",
    }
    title = ""
    for candidate in title_candidates:
        candidate = re.sub(r"\s*[|｜-]\s*(withhive|hive|the world of magic).*?$", "", candidate, flags=re.I).strip()
        if 5 <= len(candidate) <= 250 and candidate.lower() not in boilerplate:
            title = candidate
            break

    lines = [line.strip() for line in source_text.splitlines() if line.strip()]
    if not title:
        title = next((line[:250] for line in lines if 5 <= len(line) <= 250 and line.lower() not in boilerplate and not _date_from_context(line)), "")
    if not source_text:
        source_text = "\n".join(lines)
    if title and source_text:
        # Avoid showing the page title twice in the same Discord embed.
        cleaned_lines = [line for line in source_text.splitlines() if _clean_text(line).casefold() != title.casefold()]
        if cleaned_lines:
            source_text = _clean_text("\n".join(cleaned_lines))
    return title[:250], _clean_text(source_text)[:MAX_NOTICE_TEXT_CHARS]


def _detect_source_language(text: str) -> str:
    sample = str(text or "")
    if re.search(r"[\u0E00-\u0E7F]", sample):
        return "th"
    if re.search(r"[\uAC00-\uD7AF]", sample):
        return "ko"
    if re.search(r"[\u3040-\u30FF]", sample):
        return "ja"
    if re.search(r"[\u4E00-\u9FFF]", sample):
        return "zh-CN"
    return "en"


def _split_utf8_chunks(text: str, max_bytes: int = MAX_TRANSLATION_CHUNK_BYTES) -> list[str]:
    text = str(text or "").strip()
    if not text:
        return []
    chunks = []
    current = ""
    for char in text:
        if len((current + char).encode("utf-8")) > max_bytes and current:
            chunks.append(current)
            current = char
        else:
            current += char
    if current:
        chunks.append(current)
    return chunks


def _iter_embedded_json(script_text: str, *, max_fragments: int = 30, max_fragment_chars: int = 500_000):
    """Yield bounded outermost JSON objects/arrays from inert inline script text."""
    text_value = str(script_text or "")
    index = 0
    yielded = 0
    while index < len(text_value) and yielded < max_fragments:
        if text_value[index] not in "[{":
            index += 1
            continue
        start_index = index
        depth = 0
        quote = None
        escaped = False
        parsed = False
        stop = min(len(text_value), start_index + max_fragment_chars)
        for end_index in range(start_index, stop):
            char = text_value[end_index]
            if quote:
                if escaped:
                    escaped = False
                elif char == "\\":
                    escaped = True
                elif char == quote:
                    quote = None
                continue
            if char in ("'", '"'):
                quote = char
                continue
            if char in "[{":
                depth += 1
            elif char in "]}":
                depth -= 1
                if depth == 0:
                    fragment = text_value[start_index:end_index + 1]
                    try:
                        value = json.loads(fragment)
                    except Exception:
                        break
                    yield value
                    yielded += 1
                    index = end_index + 1
                    parsed = True
                    break
                if depth < 0:
                    break
        if not parsed:
            index = start_index + 1


class HiveNoticeMonitor:
    def __init__(self, *, bot, firebase_db, local_get, local_set, local_save, discord_call):
        self.bot = bot
        self.firebase_db = firebase_db
        self.local_get = local_get
        self.local_set = local_set
        self.local_save = local_save
        self.discord_call = discord_call
        self.state = dict(DEFAULT_STATE)
        self._loaded = False
        self._task = None
        self._wake_event = asyncio.Event()
        self._run_lock = asyncio.Lock()
        self._last_persist_remote_ok = False

    def _normalise_state(self, value) -> dict:
        state = dict(DEFAULT_STATE)
        if isinstance(value, dict):
            for key in state:
                if key in value:
                    state[key] = value[key]
        state["enabled"] = bool(state.get("enabled", False))
        state["translation_enabled"] = bool(state.get("translation_enabled", True))
        state["notifications_enabled"] = bool(state.get("notifications_enabled", True))
        try:
            state["channel_id"] = int(state["channel_id"]) if state.get("channel_id") else None
        except (TypeError, ValueError):
            state["channel_id"] = None
        try:
            state["guild_id"] = int(state["guild_id"]) if state.get("guild_id") else None
        except (TypeError, ValueError):
            state["guild_id"] = None
        known = state.get("known_ids")
        state["known_ids"] = [str(x) for x in known if x][:MAX_KNOWN_IDS] if isinstance(known, list) else []
        state["seeded"] = bool(state.get("seeded", False))
        return state

    async def load(self) -> dict:
        """One small Firebase read at startup; no listener and no periodic config reads."""
        remote = None
        try:
            getter = lambda: self.firebase_db.reference(HIVE_NOTICE_FIREBASE_PATH).get()
            remote = await asyncio.wait_for(asyncio.to_thread(getter), timeout=FIREBASE_TIMEOUT_SECONDS)
        except Exception as exc:
            print(f"⚠️ HIVE MONITOR Firebase startup read unavailable; using local fallback | {exc!r}", flush=True)

        if isinstance(remote, dict) and remote:
            self.state = self._normalise_state(remote)
            self._last_persist_remote_ok = True
        else:
            try:
                local = await asyncio.to_thread(self.local_get, HIVE_NOTICE_LOCAL_KEY, None)
            except Exception:
                local = None
            self.state = self._normalise_state(local)
            self._last_persist_remote_ok = False

        self._loaded = True
        print(
            "📰 HIVE MONITOR CONFIG LOADED | "
            f"enabled={self.state['enabled']} | translate={self.state['translation_enabled']} | "
            f"notify={self.state['notifications_enabled']} | channel={self.state['channel_id'] or '-'} | "
            "firebase_listener=False",
            flush=True,
        )
        return dict(self.state)

    async def persist(self) -> bool:
        payload = dict(self.state)
        payload["known_ids"] = list(payload.get("known_ids") or [])[-MAX_KNOWN_IDS:]
        try:
            await asyncio.to_thread(self.local_set, HIVE_NOTICE_LOCAL_KEY, payload)
            await asyncio.to_thread(self.local_save, "hive_notice_monitor_twom.json", payload)
        except Exception as exc:
            print(f"⚠️ HIVE MONITOR local persistence failed | {exc!r}", flush=True)

        try:
            setter = lambda: self.firebase_db.reference(HIVE_NOTICE_FIREBASE_PATH).set(payload)
            await asyncio.wait_for(asyncio.to_thread(setter), timeout=FIREBASE_TIMEOUT_SECONDS)
            self._last_persist_remote_ok = True
            return True
        except Exception as exc:
            self._last_persist_remote_ok = False
            print(f"⚠️ HIVE MONITOR Firebase write failed; local fallback only | {exc!r}", flush=True)
            return False

    def wake(self):
        self._wake_event.set()

    def start(self):
        if self._task is not None and not self._task.done():
            return False
        self._task = asyncio.create_task(self._scheduler_loop(), name="hive-twom-notice-weekly-monitor")
        print("📰 HIVE MONITOR SCHEDULER STARTED | Wednesday 14:00 Asia/Bangkok | no polling loop", flush=True)
        return True

    def next_run_at(self, now=None):
        now = now or datetime.now(HIVE_TZ)
        today_schedule = now.replace(hour=14, minute=0, second=0, microsecond=0)
        if now.weekday() == 2 and now >= today_schedule:
            schedule = today_schedule
            week_key = schedule.strftime("%G-W%V")
            if self.state.get("last_attempt_week") == week_key:
                return schedule + timedelta(days=7)
            return schedule
        days_ahead = (2 - now.weekday()) % 7
        target_date = now.date() + timedelta(days=days_ahead)
        return datetime(target_date.year, target_date.month, target_date.day, 14, 0, tzinfo=HIVE_TZ)

    async def _scheduler_loop(self):
        while not self.bot.is_closed():
            try:
                if not self.state.get("enabled"):
                    self._wake_event.clear()
                    await self._wake_event.wait()
                    continue

                run_at = self.next_run_at()
                delay = max(0.0, (run_at - datetime.now(HIVE_TZ)).total_seconds())
                self._wake_event.clear()
                if delay > 0:
                    try:
                        await asyncio.wait_for(self._wake_event.wait(), timeout=delay)
                        continue
                    except asyncio.TimeoutError:
                        pass

                if self.state.get("enabled"):
                    await self.run_check(scheduled=True)
            except asyncio.CancelledError:
                raise
            except Exception as exc:
                print(f"❌ HIVE MONITOR scheduler cycle failed safely | {exc!r}", flush=True)
                # No rapid retry: return to the next weekly schedule.
                await asyncio.sleep(1)

    async def _request_text(self, session, url, headers=None):
        safe_url = _safe_hive_url(url)
        if not safe_url:
            raise HiveNoticeMonitorError("ปฏิเสธ URL ปลายทางที่ไม่ใช่ withhive.com")
        timeout = aiohttp.ClientTimeout(total=HTTP_TIMEOUT_SECONDS, connect=6, sock_read=8)
        async with session.get(safe_url, headers=headers or {}, timeout=timeout, allow_redirects=True, max_redirects=3) as response:
            final_url = _safe_hive_url(str(response.url))
            if not final_url:
                raise HiveNoticeMonitorError("เว็บไซต์เปลี่ยนเส้นทางไปยังโดเมนภายนอก จึงหยุดเพื่อความปลอดภัย")
            if response.status == 304:
                return 304, "", dict(response.headers)
            if response.status != 200:
                raise HiveNoticeMonitorError(f"Hive HTTP {response.status}; no retry was attempted")
            data = await response.content.read(MAX_RESPONSE_BYTES + 1)
            if len(data) > MAX_RESPONSE_BYTES:
                raise HiveNoticeMonitorError("ขนาดหน้าเว็บเกินขีดจำกัดที่กำหนด จึงหยุดโดยไม่ดาวน์โหลดต่อ")
            charset = response.charset or "utf-8"
            try:
                text = data.decode(charset, errors="replace")
            except LookupError:
                text = data.decode("utf-8", errors="replace")
            return 200, text, dict(response.headers)

    async def _fetch_list(self, session):
        headers = {
            "User-Agent": "SKYNET-TWOM-Notice-Monitor/1.0 (+https://withhive.com/notice/game/32)",
            "Accept": "text/html,application/xhtml+xml,application/json;q=0.9,*/*;q=0.7",
            "Accept-Language": "ko,en;q=0.8,th;q=0.6",
            "Cache-Control": "no-cache",
        }
        if self.state.get("etag"):
            headers["If-None-Match"] = str(self.state["etag"])
        if self.state.get("last_modified"):
            headers["If-Modified-Since"] = str(self.state["last_modified"])
        status, body, response_headers = await self._request_text(session, HIVE_NOTICE_LIST_URL, headers)
        if status == 304:
            return [], True, response_headers
        content_type = str(response_headers.get("Content-Type", "")).lower()
        if "json" in content_type or body.lstrip().startswith(("{", "[")):
            try:
                payload = json.loads(body)
                items = self._items_from_json(payload)
                if items:
                    return items, False, response_headers
            except Exception:
                pass
        items, visible_text, diagnostics = _extract_items_from_html(body)
        if not items:
            # Static JSON/Next/Nuxt bootstrap payloads are parsed as data only;
            # JavaScript is never executed and no browser engine is launched.
            script_parser = _HiveHTMLParser()
            script_parser.feed(body or "")
            script_items = []
            for script_text in script_parser.scripts:
                for payload in _iter_embedded_json(script_text):
                    script_items.extend(self._items_from_json(payload))
                    if len(script_items) >= MAX_KNOWN_IDS:
                        break
                if script_items:
                    break
            if script_items:
                deduped_script_items = {}
                for script_item in script_items:
                    deduped_script_items.setdefault(str(script_item.get("id") or ""), script_item)
                items = list(deduped_script_items.values())[:MAX_KNOWN_IDS]
                print(
                    "📰 HIVE MONITOR embedded JSON parsed | "
                    f"items={len(items)} | scripts={diagnostics['scripts']} | source=static-script-data",
                    flush=True,
                )

        if diagnostics["has_security_marker"]:
            dated_items = [item.get("date") for item in items if item.get("date")]
            stale_only = bool(dated_items) and all(
                date_value < (datetime.now(HIVE_TZ).date() - timedelta(days=365)).isoformat()
                for date_value in dated_items
            )
            if not items or stale_only:
                raise HiveNoticeAccessChallenge(
                    "Hive ตอบกลับหน้าตรวจสอบความปลอดภัย หรือแสดงเฉพาะข้อมูลเก่าที่ไม่สามารถยืนยันรายการปัจจุบันได้ "
                    "ระบบจะไม่พยายามข้าม CAPTCHA/การยืนยันตัวตนของเว็บไซต์"
                )

        if not items:
            detail = (
                f"anchors={diagnostics['anchors']} scripts={diagnostics['scripts']} "
                f"rows={diagnostics['rows']} visible_chars={diagnostics['visible_chars']} "
                f"body_bytes={diagnostics['body_bytes']} "
                f"notice_detail_path={diagnostics['has_notice_detail_path']} "
                f"security_marker={diagnostics['has_security_marker']} "
                f"content_type={content_type or 'unknown'}"
            )
            print(f"⚠️ HIVE MONITOR HTML parse diagnostics | {detail}", flush=True)
            if diagnostics["has_security_marker"]:
                raise HiveNoticeAccessChallenge(
                    "Hive ตอบกลับหน้าตรวจสอบความปลอดภัย จึงไม่สามารถอ่านรายการประกาศอัตโนมัติได้โดยไม่ผ่านการตรวจสอบของเว็บไซต์"
                )
            raise HiveNoticeParseError(
                "อ่านหน้า Hive ได้ แต่ไม่พบข้อมูลรายการประกาศใน HTML หรือ JSON ที่ฝังอยู่ในหน้าเว็บ "
                f"({detail})"
            )
        return items, False, response_headers

    def _items_from_json(self, payload):
        found = []
        seen = set()
        title_keys = ("title", "subject", "noticeTitle", "notice_title", "sj", "notice_subject")
        url_keys = ("url", "link", "href", "detailUrl", "detail_url", "linkUrl", "viewUrl", "urlPath")
        date_keys = ("date", "createdAt", "created_at", "regDate", "reg_date", "registrationDate", "registerDate", "regDt", "writeDate")
        id_keys = ("id", "idx", "seq", "noticeId", "notice_id", "noticeNo", "notice_no")
        content_keys = ("content", "contents", "body", "description", "desc", "noticeContent", "notice_content")

        def walk(node):
            if isinstance(node, dict):
                title = next((node.get(k) for k in title_keys if isinstance(node.get(k), str) and node.get(k).strip()), "")
                url_raw = next((node.get(k) for k in url_keys if isinstance(node.get(k), str) and node.get(k).strip()), "")
                date_raw = next((node.get(k) for k in date_keys if node.get(k) is not None), "")
                explicit = next((node.get(k) for k in id_keys if node.get(k) is not None), "")
                content_raw = next((node.get(k) for k in content_keys if isinstance(node.get(k), str) and node.get(k).strip()), "")
                # Only accept a title when it has a record ID/date or a same-site detail route.
                # The main listing-page link alone is navigation, not a notice record.
                safe_raw_url = _safe_hive_url(url_raw) if url_raw else ""
                raw_path = urlsplit(safe_raw_url).path.lower() if safe_raw_url else ""
                list_path = urlsplit(HIVE_NOTICE_LIST_URL).path.lower().rstrip("/")
                detail_route = bool(safe_raw_url and raw_path.rstrip("/") != list_path and any(
                    token in raw_path for token in ("notice", "board", "detail", "view")
                ))
                has_record_signal = bool(explicit or date_raw)
                if title and (detail_route or has_record_signal):
                    url = safe_raw_url if detail_route else HIVE_NOTICE_LIST_URL
                    if not url and has_record_signal:
                        url = HIVE_NOTICE_LIST_URL
                    if url:
                        date_text = _date_from_context(str(date_raw))
                        identity = str(explicit or f"{title}|{date_text}|{url}")
                        item_id = hashlib.sha256(identity.encode("utf-8", errors="replace")).hexdigest()[:24]
                        if item_id not in seen:
                            seen.add(item_id)
                            found.append({
                                "id": item_id,
                                "title": str(title)[:250],
                                "date": date_text,
                                "category": _category_th(str(node.get("type") or node.get("category") or "")),
                                "url": url,
                                "context": _clean_text(str(content_raw or ""))[:500],
                            })
                for value in node.values():
                    walk(value)
            elif isinstance(node, list):
                for value in node:
                    walk(value)

        walk(payload)
        return found

    async def _fetch_detail(self, session, item):
        url = _safe_hive_url(item.get("url"))
        if not url or url.rstrip("/") == HIVE_NOTICE_LIST_URL.rstrip("/"):
            return ""
        status, body, _headers = await self._request_text(
            session,
            url,
            {"User-Agent": "SKYNET-TWOM-Notice-Monitor/1.0", "Accept": "text/html,application/xhtml+xml,*/*;q=0.7"},
        )
        if status != 200:
            return ""
        content = _extract_detail_text(body)
        # Drop obvious page-shell-only responses; do not mistake generic navigation for detail.
        if len(content) < 40:
            return ""
        if "please select the checkbox for security procedures" in content.lower():
            return ""
        return content

    async def _fetch_manual_page(self, session, url: str) -> tuple[str, dict, str]:
        """Fetch a user-entered Hive article, validating every redirect hop."""
        current = _validate_manual_notice_url(url)
        headers = {
            "User-Agent": "SKYNET-TWOM-Notice-Monitor/1.0 (+https://withhive.com/notice/game/32)",
            "Accept": "text/html,application/xhtml+xml,application/json;q=0.9,*/*;q=0.7",
            "Accept-Language": "ko,en;q=0.8,th;q=0.6",
        }
        timeout = aiohttp.ClientTimeout(total=HTTP_TIMEOUT_SECONDS, connect=6, sock_read=8)
        redirect_codes = {301, 302, 303, 307, 308}
        for hop in range(4):
            async with session.get(current, headers=headers, timeout=timeout, allow_redirects=False) as response:
                if response.status in redirect_codes:
                    location = response.headers.get("Location")
                    if not location:
                        raise HiveNoticeMonitorError("Hive ส่ง Redirect โดยไม่มี Location จึงหยุดเพื่อความปลอดภัย")
                    next_url = _validate_manual_notice_url(urljoin(current, location))
                    if hop >= 3:
                        raise HiveNoticeMonitorError("Hive Redirect หลายครั้งเกินขีดจำกัด จึงหยุดโดยไม่ลองซ้ำ")
                    current = next_url
                    continue
                if response.status in {401, 403, 429}:
                    raise HiveNoticeAccessChallenge(
                        f"Hive ปฏิเสธการเข้าถึงหน้าประกาศ (HTTP {response.status}); ไม่ข้ามระบบยืนยันตัวตนและไม่ลองซ้ำ"
                    )
                if response.status != 200:
                    raise HiveNoticeMonitorError(f"Hive ตอบ HTTP {response.status}; ไม่ได้ส่ง Request ซ้ำ")
                data = await response.content.read(MAX_RESPONSE_BYTES + 1)
                if len(data) > MAX_RESPONSE_BYTES:
                    raise HiveNoticeMonitorError("หน้าเว็บมีขนาดเกินขีดจำกัด จึงหยุดดาวน์โหลด")
                charset = response.charset or "utf-8"
                try:
                    body = data.decode(charset, errors="replace")
                except LookupError:
                    body = data.decode("utf-8", errors="replace")
                content_type = str(response.headers.get("Content-Type", "")).lower()
                if _has_security_challenge(body):
                    raise HiveNoticeAccessChallenge(
                        "หน้า Hive ต้องผ่าน Security Verification; กรุณาใช้ข้อความประกาศที่คัดลอกจากหน้าเว็บเป็นช่อง notice_text แทน"
                    )
                return body, dict(response.headers), current
        raise HiveNoticeMonitorError("ไม่สามารถยืนยันปลายทาง Redirect ได้")

    async def submit_manual_notice(
        self,
        *,
        url: str,
        title: str = "",
        source_text: str = "",
        guild_id: int | None = None,
        channel_override_id: int | None = None,
    ) -> dict:
        """Send one administrator-submitted notice link without relying on the list page.

        When source_text is supplied by the user, no Hive HTTP request is made;
        translation and Discord posting still obey the existing monitor toggles.
        """
        if not self._loaded:
            await self.load()
        try:
            safe_url = _validate_manual_notice_url(url)
        except HiveNoticeMonitorError as exc:
            return {"ok": False, "message": str(exc)}

        if not self.state.get("notifications_enabled"):
            return {"ok": False, "message": "ปิดการแจ้งเตือน Discord อยู่ กรุณาเปิดก่อนส่งประกาศจากลิงก์"}

        channel_id = channel_override_id or self.state.get("channel_id")
        configured_guild = self.state.get("guild_id")
        if guild_id and configured_guild and int(configured_guild) != int(guild_id) and not channel_override_id:
            return {"ok": False, "message": "ห้องรับประกาศที่บันทึกไว้เป็นคนละเซิร์ฟเวอร์ กรุณาตั้งห้องใหม่ด้วย action=set_channel"}
        channel = self.bot.get_channel(int(channel_id)) if channel_id else None
        if channel is None:
            return {"ok": False, "message": "ยังไม่พบห้องรับประกาศ กรุณาใช้ /hivenotice action=ตั้งค่าห้องรับประกาศ ก่อน"}
        if guild_id and getattr(getattr(channel, "guild", None), "id", None) != int(guild_id):
            return {"ok": False, "message": "ห้องรับประกาศไม่ได้อยู่ในเซิร์ฟเวอร์ที่เรียกใช้คำสั่งนี้"}

        supplied_text = _clean_text(re.sub(r"<[^>]+>", " ", str(source_text or "")))
        supplied_title = _clean_text(str(title or ""))
        if len(supplied_text) > MAX_NOTICE_TEXT_CHARS:
            return {"ok": False, "message": f"ข้อความประกาศยาวเกินกำหนด {MAX_NOTICE_TEXT_CHARS} ตัวอักษร กรุณาแบ่งส่งหรือย่อข้อความก่อน"}
        if supplied_title and len(supplied_title) > 250:
            return {"ok": False, "message": "หัวข้อประกาศยาวเกิน 250 ตัวอักษร"}
        if not supplied_text and not supplied_title:
            # Link-only mode must actually load readable article content.
            pass
        elif not supplied_text:
            return {"ok": False, "message": "กรุณาระบุ notice_text ด้วยเมื่อกรอก notice_title เอง"}

        now = datetime.now(HIVE_TZ)
        previous = str(self.state.get("last_manual_submit_at") or "").strip()
        if previous:
            try:
                previous_dt = datetime.fromisoformat(previous)
                if previous_dt.tzinfo is None:
                    previous_dt = previous_dt.replace(tzinfo=HIVE_TZ)
                elapsed = (now - previous_dt.astimezone(HIVE_TZ)).total_seconds()
                if elapsed < MANUAL_CHECK_COOLDOWN_SECONDS:
                    remaining = max(1, int((MANUAL_CHECK_COOLDOWN_SECONDS - elapsed + 59) // 60))
                    return {"ok": False, "message": f"จำกัดการส่งลิงก์ด้วยตนเอง 1 ครั้งต่อ 15 นาที กรุณารออีกประมาณ {remaining} นาที"}
            except (TypeError, ValueError, OverflowError):
                pass

        async with self._run_lock:
            # Re-check after acquiring the shared lock so simultaneous interactions
            # cannot bypass the 15-minute manual-request cooldown.
            now = datetime.now(HIVE_TZ)
            previous = str(self.state.get("last_manual_submit_at") or "").strip()
            if previous:
                try:
                    previous_dt = datetime.fromisoformat(previous)
                    if previous_dt.tzinfo is None:
                        previous_dt = previous_dt.replace(tzinfo=HIVE_TZ)
                    elapsed = (now - previous_dt.astimezone(HIVE_TZ)).total_seconds()
                    if elapsed < MANUAL_CHECK_COOLDOWN_SECONDS:
                        remaining = max(1, int((MANUAL_CHECK_COOLDOWN_SECONDS - elapsed + 59) // 60))
                        return {"ok": False, "message": f"จำกัดการส่งลิงก์ด้วยตนเอง 1 ครั้งต่อ 15 นาที กรุณารออีกประมาณ {remaining} นาที"}
                except (TypeError, ValueError, OverflowError):
                    pass
            self.state["last_manual_submit_at"] = now.isoformat()
            self.state["last_manual_url"] = safe_url
            try:
                session_timeout = aiohttp.ClientTimeout(total=HTTP_TIMEOUT_SECONDS)
                connector = aiohttp.TCPConnector(limit=2, ttl_dns_cache=300, enable_cleanup_closed=True)
                async with aiohttp.ClientSession(connector=connector, timeout=session_timeout) as session:
                    if supplied_text:
                        content = supplied_text
                        notice_title = supplied_title or next(
                            (line[:250] for line in content.splitlines() if len(line.strip()) >= 5),
                            "ประกาศ The World Of Magic",
                        )
                        fetch_mode = "user_supplied_text_no_hive_request"
                    else:
                        body, _headers, final_url = await self._fetch_manual_page(session, safe_url)
                        extracted_title, content = _extract_manual_notice_fields(body)
                        notice_title = supplied_title or extracted_title
                        safe_url = final_url
                        fetch_mode = "direct_article_url"
                        if not content or len(content.strip()) < 20:
                            raise HiveNoticeParseError(
                                "เปิด URL ประกาศได้ แต่หน้านี้ไม่ส่งข้อความเนื้อหาที่อ่านได้ (อาจโหลดด้วย JavaScript) "
                                "กรุณาลองใหม่โดยกรอกข้อความที่คัดลอกจากประกาศในช่อง notice_text ด้วย"
                            )
                        if not notice_title:
                            notice_title = "ประกาศ The World Of Magic"

                    if not content or len(content.strip()) < 5:
                        raise HiveNoticeParseError("ไม่มีข้อความประกาศให้นำไปแปลและส่ง Discord")

                    notice_id_source = "manual|" + safe_url + "|" + notice_title + "|" + content
                    notice_id = hashlib.sha256(notice_id_source.encode("utf-8", errors="replace")).hexdigest()[:24]
                    if notice_id in set(self.state.get("known_ids") or []):
                        return {"ok": True, "message": "ลิงก์และเนื้อหานี้เคยส่ง Discord แล้ว จึงไม่ส่งซ้ำ"}

                    translated = ""
                    translation_failed = False
                    if self.state.get("translation_enabled"):
                        try:
                            translate_source = (notice_title + "\n\n" + content)[:MAX_NOTICE_TEXT_CHARS]
                            translated = await self._translate_to_thai(session, translate_source)
                        except Exception as translation_exc:
                            translation_failed = True
                            print(
                                f"⚠️ HIVE MANUAL NOTICE translation failed | url={safe_url} | {translation_exc!r}",
                                flush=True,
                            )

                    item = {
                        "id": notice_id,
                        "title": notice_title[:250],
                        "date": _date_from_context(content),
                        "category": _category_th(content),
                        "url": safe_url,
                        "context": content[:500],
                    }
                    embed = self._build_embed(item, content, translated)
                    sent = await self._send_notice(channel, embed)
                    if not sent:
                        raise HiveNoticeMonitorError(
                            "Discord REST guard ยังไม่อนุญาตหรือส่งข้อความไม่สำเร็จ; ยังไม่บันทึกว่าแจ้งประกาศนี้แล้ว"
                        )

                self.state["known_ids"] = list(dict.fromkeys((self.state.get("known_ids") or []) + [notice_id]))[-MAX_KNOWN_IDS:]
                self.state["last_checked_at"] = datetime.now(HIVE_TZ).isoformat()
                self.state["last_success_at"] = self.state["last_checked_at"]
                self.state["last_error"] = None
                self.state["last_result"] = "manual_notice_sent"
                remote_saved = await self.persist()
                message = f"ส่งประกาศจากลิงก์ที่กรอกไปยัง {getattr(channel, 'mention', 'ห้องที่ตั้งค่าไว้')} แล้ว"
                if fetch_mode == "user_supplied_text_no_hive_request":
                    message += " (ใช้ข้อความที่ผู้ดูแลวางให้ จึงไม่มี Request ไปยัง Hive)"
                if translation_failed:
                    message += " แต่แปลไม่สำเร็จ จึงส่งข้อความต้นฉบับแทน"
                if not remote_saved:
                    message += "; ⚠️ Firebase บันทึกสถานะไม่สำเร็จ อาจต้องระวังการส่งซ้ำหลัง Restart"
                print(
                    f"📰 HIVE MANUAL NOTICE SENT | source={fetch_mode} | guild={guild_id or '-'} | "
                    f"channel={getattr(channel, 'id', '-')} | url={safe_url} | translated={bool(translated)} | "
                    f"firebase_saved={remote_saved}",
                    flush=True,
                )
                return {"ok": True, "message": message}
            except HiveNoticeAccessChallenge as exc:
                self.state["last_error"] = str(exc)[:500]
                self.state["last_result"] = "manual_security_verification_required"
                await self.persist()
                return {"ok": False, "message": str(exc)}
            except (HiveNoticeParseError, HiveNoticeMonitorError) as exc:
                self.state["last_error"] = str(exc)[:500]
                self.state["last_result"] = "manual_link_failed"
                await self.persist()
                return {"ok": False, "message": str(exc)}
            except (aiohttp.ClientError, asyncio.TimeoutError) as exc:
                self.state["last_error"] = f"Hive connection failed: {str(exc)[:300]}"
                self.state["last_result"] = "manual_http_failed"
                await self.persist()
                return {"ok": False, "message": "เชื่อมต่อหน้าประกาศไม่สำเร็จ กรุณาลองใหม่พร้อมวางข้อความประกาศใน notice_text"}
            except Exception as exc:
                self.state["last_error"] = f"Manual notice failed: {str(exc)[:300]}"
                self.state["last_result"] = "manual_unexpected_error"
                await self.persist()
                print(f"❌ HIVE MANUAL NOTICE failed safely | {exc!r}", flush=True)
                return {"ok": False, "message": "ส่งประกาศจากลิงก์ไม่สำเร็จ กรุณาตรวจ Render Logs"}


    async def _translate_to_thai(self, session, source_text):
        source_text = _clean_text(source_text)[:MAX_NOTICE_TEXT_CHARS]
        if not source_text:
            return ""
        source_lang = _detect_source_language(source_text)
        if source_lang == "th":
            return source_text

        chunks = _split_utf8_chunks(source_text)
        translated = []
        email = os.environ.get("HIVE_TRANSLATION_EMAIL", "").strip()
        for index, chunk in enumerate(chunks):
            params = {"q": chunk, "langpair": f"{source_lang}|th", "mt": "1"}
            if email:
                params["de"] = email
            timeout = aiohttp.ClientTimeout(total=8, connect=5, sock_read=6)
            try:
                async with session.get(HIVE_TRANSLATE_URL, params=params, timeout=timeout) as response:
                    if response.status != 200:
                        raise HiveNoticeMonitorError(f"Translation HTTP {response.status}")
                    data = await response.json(content_type=None)
                    if int(data.get("responseStatus", 0) or 0) != 200:
                        raise HiveNoticeMonitorError(str(data.get("responseDetails") or "MyMemory translation unavailable"))
                    value = _clean_text((data.get("responseData") or {}).get("translatedText", ""))
                    if not value or "MYMEMORY WARNING" in value.upper():
                        raise HiveNoticeMonitorError("MyMemory returned an empty/warning translation")
                    translated.append(value)
            except Exception as exc:
                raise HiveNoticeMonitorError(f"แปลภาษาไทยไม่สำเร็จ: {exc}") from exc
            if index < len(chunks) - 1:
                await asyncio.sleep(0.4)
        return " ".join(translated).strip()

    def _build_embed(self, item, source_text, translated_text):
        title = str(item.get("title") or "ประกาศใหม่").strip()[:250]
        description = translated_text or source_text or title
        description = description[:3900]
        embed = discord.Embed(
            title=f"📢 {item.get('category') or 'ประกาศ'}: {title}"[:256],
            description=description,
            url=_safe_hive_url(item.get("url")) or HIVE_NOTICE_LIST_URL,
            color=discord.Color.blurple(),
            timestamp=datetime.now(HIVE_TZ),
        )
        if item.get("date"):
            embed.add_field(name="วันที่ประกาศ", value=str(item["date"]), inline=True)
        embed.add_field(
            name="แหล่งข้อมูล",
            value="[เปิดประกาศต้นฉบับ](" + (_safe_hive_url(item.get("url")) or HIVE_NOTICE_LIST_URL) + ")",
            inline=True,
        )
        if translated_text and source_text and translated_text != source_text:
            excerpt = source_text[:1000]
            embed.add_field(name="ข้อความต้นฉบับ", value=excerpt or "-", inline=False)
        embed.set_footer(text="SKYNET Website Monitor • ตรวจทุกวันพุธ 14:00 น. (Asia/Bangkok)")
        return embed

    async def _send_notice(self, channel, embed):
        if self.discord_call is None:
            message = await channel.send(embed=embed, allowed_mentions=discord.AllowedMentions.none())
            return message is not None
        result = await self.discord_call(
            lambda: channel.send(embed=embed, allowed_mentions=discord.AllowedMentions.none()),
            context="hive-notice-monitor",
            background=True,
            wait_for_cooldown=False,
        )
        return result is not None

    async def run_check(self, *, scheduled=False):
        if not self._loaded:
            await self.load()
        if self._run_lock.locked():
            return {"ok": False, "message": "มีการตรวจสอบ Hive อยู่แล้ว"}
        async with self._run_lock:
            now = datetime.now(HIVE_TZ)
            week_key = now.strftime("%G-W%V")
            if not scheduled:
                # Manual checks are useful for setup/testing, but must not become a
                # button-driven polling loop that increases Render/Firebase traffic.
                previous_check = str(self.state.get("last_checked_at") or "").strip()
                if previous_check:
                    try:
                        previous_dt = datetime.fromisoformat(previous_check)
                        if previous_dt.tzinfo is None:
                            previous_dt = previous_dt.replace(tzinfo=HIVE_TZ)
                        elapsed = (now - previous_dt.astimezone(HIVE_TZ)).total_seconds()
                        if elapsed < MANUAL_CHECK_COOLDOWN_SECONDS:
                            remaining = max(1, int((MANUAL_CHECK_COOLDOWN_SECONDS - elapsed + 59) // 60))
                            return {"ok": False, "message": f"จำกัดการตรวจด้วยตนเอง 1 ครั้งต่อ 15 นาที กรุณารออีกประมาณ {remaining} นาที"}
                    except (TypeError, ValueError, OverflowError):
                        pass
            if scheduled:
                if not self.state.get("enabled"):
                    return {"ok": False, "message": "ระบบตรวจเว็บปิดอยู่"}
                if self.state.get("last_attempt_week") == week_key:
                    return {"ok": True, "message": "รอบของสัปดาห์นี้ทำงานไปแล้ว"}
                # Write the weekly idempotency marker before the HTTP request. A process
                # restart cannot trigger a second automatic request in the same week.
                self.state["last_attempt_week"] = week_key
                self.state["last_result"] = "scheduled_attempt_started"
                await self.persist()

            self.state["last_error"] = None
            headers = {}
            connector = aiohttp.TCPConnector(limit=2, ttl_dns_cache=300, enable_cleanup_closed=True)
            timeout = aiohttp.ClientTimeout(total=HTTP_TIMEOUT_SECONDS)
            try:
                async with aiohttp.ClientSession(connector=connector, timeout=timeout) as session:
                    items, not_modified, response_headers = await self._fetch_list(session)
                    if not_modified:
                        self.state["last_checked_at"] = datetime.now(HIVE_TZ).isoformat()
                        self.state["last_success_at"] = self.state["last_checked_at"]
                        self.state["last_error"] = None
                        self.state["last_result"] = "unchanged_304"
                        await self.persist()
                        return {"ok": True, "message": "เว็บไซต์ไม่เปลี่ยนแปลง (HTTP 304); ไม่มีประกาศใหม่"}

                    if not self.state.get("seeded"):
                        self.state["known_ids"] = [x["id"] for x in items][-MAX_KNOWN_IDS:]
                        self.state["seeded"] = True
                        self.state["etag"] = response_headers.get("ETag")
                        self.state["last_modified"] = response_headers.get("Last-Modified")
                        self.state["last_checked_at"] = datetime.now(HIVE_TZ).isoformat()
                        self.state["last_success_at"] = self.state["last_checked_at"]
                        self.state["last_result"] = f"baseline_seeded:{len(items)}"
                        self.state["last_error"] = None
                        await self.persist()
                        return {"ok": True, "message": f"สร้างฐานข้อมูลประกาศเริ่มต้นแล้ว {len(items)} รายการ โดยไม่ส่งประกาศเก่าย้อนหลัง"}

                    known = set(self.state.get("known_ids") or [])
                    new_items = [x for x in items if x.get("id") not in known]
                    if not new_items:
                        self.state["etag"] = response_headers.get("ETag") or self.state.get("etag")
                        self.state["last_modified"] = response_headers.get("Last-Modified") or self.state.get("last_modified")
                        self.state["last_checked_at"] = datetime.now(HIVE_TZ).isoformat()
                        self.state["last_success_at"] = self.state["last_checked_at"]
                        self.state["last_result"] = "no_new_notices"
                        self.state["last_error"] = None
                        await self.persist()
                        return {"ok": True, "message": "ไม่พบประกาศใหม่"}

                    # Keep source order (the page usually lists newest first). Limit
                    # each run to three new articles to bound translation quota and egress.
                    notifications_on = bool(self.state.get("notifications_enabled"))
                    translation_on = bool(self.state.get("translation_enabled"))
                    # When notifications are disabled, consume all visible new IDs in one
                    # bounded state write; do not fetch details or translate unused content.
                    process_items = new_items[:MAX_NEW_NOTICES_PER_RUN] if notifications_on else new_items
                    skipped_count = max(0, len(new_items) - len(process_items)) if notifications_on else 0
                    channel = None
                    if notifications_on:
                        channel_id = self.state.get("channel_id")
                        channel = self.bot.get_channel(int(channel_id)) if channel_id else None
                        if channel is None:
                            self.state["last_error"] = "ไม่พบห้อง Discord ที่ตั้งค่าไว้; ยังไม่ทำเครื่องหมายประกาศใหม่ว่าอ่านแล้ว"
                            self.state["last_checked_at"] = datetime.now(HIVE_TZ).isoformat()
                            self.state["last_result"] = "channel_unavailable"
                            await self.persist()
                            return {"ok": False, "message": self.state["last_error"]}

                    sent_count = 0
                    processed_ids = []
                    translation_failures = 0
                    for item in process_items:
                        detail_text = await self._fetch_detail(session, item) if notifications_on else ""
                        source_text = detail_text or str(item.get("context") or item.get("title") or "").strip()
                        translated_text = ""
                        if translation_on and notifications_on:
                            try:
                                translation_source = (str(item.get("title") or "") + "\n\n" + source_text)[:MAX_NOTICE_TEXT_CHARS]
                                translated_text = await self._translate_to_thai(session, translation_source)
                            except Exception as translation_exc:
                                translation_failures += 1
                                print(
                                    f"⚠️ HIVE MONITOR translation failed | notice={item.get('id')} | {translation_exc!r}",
                                    flush=True,
                                )
                        if notifications_on:
                            embed = self._build_embed(item, source_text, translated_text)
                            try:
                                sent = await self._send_notice(channel, embed)
                            except Exception as send_exc:
                                sent = False
                                print(
                                    f"❌ HIVE MONITOR Discord send failed | notice={item.get('id')} | {send_exc!r}",
                                    flush=True,
                                )
                            if not sent:
                                self.state["last_error"] = "Discord REST guard ยังไม่อนุญาตให้ส่ง หรือส่งข้อความไม่สำเร็จ; จะเก็บประกาศนี้ไว้เพื่อลองในรอบตรวจครั้งถัดไป"
                                break
                            sent_count += 1
                            processed_ids.append(item["id"])
                            # Persist after each successful send to avoid duplicate posts
                            # after a Render restart between two announcements.
                            self.state["known_ids"] = list(dict.fromkeys((self.state.get("known_ids") or []) + [item["id"]]))[-MAX_KNOWN_IDS:]
                            await self.persist()
                            await asyncio.sleep(0.75)
                        else:
                            processed_ids.append(item["id"])

                    if not notifications_on:
                        self.state["known_ids"] = list(dict.fromkeys((self.state.get("known_ids") or []) + [x["id"] for x in process_items]))[-MAX_KNOWN_IDS:]

                    all_new_processed = len(processed_ids) == len(process_items) and not skipped_count
                    if all_new_processed:
                        self.state["etag"] = response_headers.get("ETag") or self.state.get("etag")
                        self.state["last_modified"] = response_headers.get("Last-Modified") or self.state.get("last_modified")
                    self.state["last_checked_at"] = datetime.now(HIVE_TZ).isoformat()
                    self.state["last_success_at"] = self.state["last_checked_at"] if not self.state.get("last_error") else self.state.get("last_success_at")
                    self.state["last_result"] = f"new={len(new_items)} sent={sent_count} skipped={skipped_count} translation_failures={translation_failures}"
                    await self.persist()

                    if self.state.get("last_error"):
                        return {"ok": False, "message": self.state["last_error"]}
                    if notifications_on:
                        return {"ok": True, "message": f"พบประกาศใหม่ {len(new_items)} รายการ; ส่ง Discord แล้ว {sent_count} รายการ" + (f"; เก็บคิวที่เหลือ {skipped_count} รายการสำหรับรอบถัดไป" if skipped_count else "") + (f"; แปลไม่สำเร็จ {translation_failures} รายการ" if translation_failures else "")}
                    return {"ok": True, "message": f"พบประกาศใหม่ {len(new_items)} รายการ แต่ปิดการแจ้งเตือน จึงบันทึกว่าอ่านแล้วโดยไม่ส่ง Discord"}
            except HiveNoticeAccessChallenge as exc:
                self.state["last_checked_at"] = datetime.now(HIVE_TZ).isoformat()
                self.state["last_error"] = str(exc)[:500]
                self.state["last_result"] = "security_verification_required"
                await self.persist()
                print(f"🛡️ HIVE MONITOR blocked by site verification | {exc}", flush=True)
                return {"ok": False, "message": str(exc)}
            except (HiveNoticeParseError, HiveNoticeMonitorError) as exc:
                self.state["last_checked_at"] = datetime.now(HIVE_TZ).isoformat()
                self.state["last_error"] = str(exc)[:500]
                self.state["last_result"] = "notice_list_parse_failed"
                await self.persist()
                print(f"⚠️ HIVE MONITOR stopped safely | {exc}", flush=True)
                return {"ok": False, "message": str(exc)}
            except asyncio.TimeoutError:
                self.state["last_checked_at"] = datetime.now(HIVE_TZ).isoformat()
                self.state["last_error"] = "Hive request timed out; no retry was attempted"
                self.state["last_result"] = "http_timeout"
                await self.persist()
                return {"ok": False, "message": self.state["last_error"]}
            except aiohttp.ClientError as exc:
                self.state["last_checked_at"] = datetime.now(HIVE_TZ).isoformat()
                self.state["last_error"] = f"Hive connection failed: {str(exc)[:300]}"
                self.state["last_result"] = "http_client_error"
                await self.persist()
                return {"ok": False, "message": self.state["last_error"]}
            except Exception as exc:
                self.state["last_checked_at"] = datetime.now(HIVE_TZ).isoformat()
                self.state["last_error"] = f"Unexpected monitor error: {str(exc)[:300]}"
                self.state["last_result"] = "unexpected_error"
                await self.persist()
                print(f"❌ HIVE MONITOR unexpected failure | {exc!r}", flush=True)
                return {"ok": False, "message": self.state["last_error"]}

    async def check_now(self):
        return await self.run_check(scheduled=False)

    async def update_setting(self, key, value):
        allowed = {"enabled", "translation_enabled", "notifications_enabled", "channel_id", "guild_id"}
        if key not in allowed:
            raise ValueError("Unsupported Hive monitor setting")
        self.state[key] = value
        remote_saved = await self.persist()
        self.wake()
        return remote_saved

    def status_text(self) -> str:
        state = self.state
        yes_no = lambda v: "เปิด" if bool(v) else "ปิด"
        channel_id = state.get("channel_id")
        next_run = self.next_run_at().strftime("%d/%m/%Y %H:%M") if state.get("enabled") else "ไม่มีกำหนด (ระบบปิดอยู่)"
        return (
            "**Hive Notice Monitor – The World Of Magic**\n"
            f"• ตรวจเว็บไซต์: **{yes_no(state.get('enabled'))}**\n"
            f"• แปลภาษาไทย: **{yes_no(state.get('translation_enabled'))}**\n"
            f"• แจ้งเตือน Discord: **{yes_no(state.get('notifications_enabled'))}**\n"
            f"• ห้องปลายทาง: {f'<#{channel_id}>' if channel_id else 'ยังไม่ได้ตั้งค่า'}\n"
            f"• รอบถัดไป: **{next_run} น. (วันพุธ Asia/Bangkok)**\n"
            f"• ตรวจล่าสุด: {state.get('last_checked_at') or 'ยังไม่เคยตรวจ'}\n"
            f"• ผลล่าสุด: {state.get('last_result') or '-'}\n"
            f"• ลิงก์ที่ผู้ดูแลส่งล่าสุด: {state.get('last_manual_url') or '-'}\n"
            f"• ข้อผิดพลาดล่าสุด: {state.get('last_error') or 'ไม่มี'}"
        )
