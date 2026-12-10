# SKYNET V230 - Low-traffic Hive TWOM Notice Monitor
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
}


class HiveNoticeMonitorError(Exception):
    """Base error for safe monitor failures."""


class HiveNoticeAccessChallenge(HiveNoticeMonitorError):
    """The Hive page requires a human/security verification step."""


class HiveNoticeParseError(HiveNoticeMonitorError):
    """The response was reachable but did not contain a usable notice list."""


class _HiveHTMLParser(HTMLParser):
    """Small stdlib-only parser; no browser engine, JavaScript, or CAPTCHA bypass."""

    def __init__(self):
        super().__init__(convert_charrefs=True)
        self.visible_text = []
        self.anchors = []
        self.scripts = []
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
            self._block_stack.append({"tag": tag, "text": [], "anchors": []})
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
    for key in ("data-id", "data-no", "data-idx", "data-notice-id", "data-seq", "id"):
        value = str(attrs.get(key, "")).strip()
        if value and len(value) < 100:
            return value
    try:
        params = parse_qs(urlsplit(url).query)
        for key in ("id", "no", "idx", "seq", "noticeid", "notice_id", "notice_idx", "noticeNo", "notice_no"):
            values = params.get(key) or params.get(key.lower())
            if values and str(values[0]).strip():
                return str(values[0]).strip()
    except Exception:
        pass
    onclick = str(attrs.get("onclick", ""))
    match = re.search(r"(?:notice|idx|seq|no|id)[^0-9]{0,8}(\d{3,})", onclick, re.I)
    return match.group(1) if match else ""


def _extract_items_from_html(body: str) -> tuple[list[dict], str]:
    parser = _HiveHTMLParser()
    parser.feed(body or "")
    full_text = _clean_text("\n".join(parser.visible_text))
    lower_text = full_text.lower()
    challenge_markers = (
        "please select the checkbox for security procedures",
        "verify you are human",
        "security verification",
        "captcha",
        "cf-chl-",
        "recaptcha",
        "hcaptcha",
    )
    has_challenge = any(marker in lower_text for marker in challenge_markers)

    candidates = []
    seen = set()
    for anchor in parser.anchors:
        title = _clean_text(anchor.get("text", ""))
        raw_href = str(anchor.get("href", "")).strip()
        url = _safe_hive_url(raw_href)
        if not title or len(title) < 5 or not url:
            continue
        if title.lower() in {"more", "read more", "검색", "search", "x", "공지사항", "점검", "이벤트"}:
            continue
        path = urlsplit(url).path.lower()
        attrs = anchor.get("attrs") or {}
        marker = " ".join([path, str(attrs.get("class", "")), str(attrs.get("onclick", ""))]).lower()
        # The article href can be a generic notice-detail route; title/date still
        # make a stable identity when the site does not expose a numeric ID.
        if not ("notice" in marker or "board" in marker or "game" in marker):
            continue
        if path.rstrip("/") == "/notice/game/32":
            continue
        start = max(0, int(anchor.get("start", 0)) - 100)
        end = min(len(full_text), int(anchor.get("end", 0)) + 180)
        context = _clean_text(anchor.get("block_text") or full_text[start:end])
        date_text = _date_from_context(context)
        explicit_id = _explicit_notice_id(attrs, url)
        identity_source = explicit_id or f"{title}|{date_text}|{url}"
        item_id = hashlib.sha256(identity_source.encode("utf-8", errors="replace")).hexdigest()[:24]
        if item_id in seen:
            continue
        seen.add(item_id)
        category = _category_th(context)
        candidates.append({
            "id": item_id,
            "title": title[:250],
            "date": date_text,
            "category": category,
            "url": url,
            "context": context[:500],
        })

    # If a challenge is present together with only obviously stale placeholder rows,
    # do not treat the page as a valid empty/update result.
    dated = [x["date"] for x in candidates if x.get("date")]
    stale_only = bool(dated) and all(date < (datetime.now(HIVE_TZ).date() - timedelta(days=365)).isoformat() for date in dated)
    if has_challenge and (not candidates or stale_only):
        raise HiveNoticeAccessChallenge(
            "Hive ตอบกลับหน้า Security Verification/CAPTCHA หรือข้อมูลรายการประกาศที่ดูเป็นข้อมูลเก่า ระบบจะไม่พยายามข้ามการตรวจสอบ"
        )
    if not candidates:
        raise HiveNoticeParseError(
            "เข้าถึงหน้าเว็บได้ แต่ไม่พบลิงก์ประกาศที่อ่านได้ อาจมีการเปลี่ยนโครงสร้างหน้าเว็บหรือเนื้อหาโหลดด้วย JavaScript"
        )
    return candidates, full_text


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
        items, _ = _extract_items_from_html(body)
        return items, False, response_headers

    def _items_from_json(self, payload):
        found = []
        seen = set()
        title_keys = ("title", "subject", "noticeTitle", "notice_title")
        url_keys = ("url", "link", "href", "detailUrl", "detail_url")
        date_keys = ("date", "createdAt", "created_at", "regDate", "reg_date", "registrationDate")
        id_keys = ("id", "idx", "seq", "noticeId", "notice_id", "noticeNo")

        def walk(node):
            if isinstance(node, dict):
                title = next((node.get(k) for k in title_keys if isinstance(node.get(k), str) and node.get(k).strip()), "")
                url_raw = next((node.get(k) for k in url_keys if isinstance(node.get(k), str) and node.get(k).strip()), "")
                if title and url_raw:
                    url = _safe_hive_url(url_raw)
                    if url:
                        date_raw = next((node.get(k) for k in date_keys if node.get(k) is not None), "")
                        explicit = next((node.get(k) for k in id_keys if node.get(k) is not None), "")
                        date_text = _date_from_context(str(date_raw))
                        identity = str(explicit or f"{title}|{date_text}|{url}")
                        item_id = hashlib.sha256(identity.encode("utf-8")).hexdigest()[:24]
                        if item_id not in seen:
                            seen.add(item_id)
                            found.append({"id": item_id, "title": str(title)[:250], "date": date_text, "category": "ประกาศ", "url": url, "context": ""})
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
            except (HiveNoticeAccessChallenge, HiveNoticeParseError, HiveNoticeMonitorError) as exc:
                self.state["last_checked_at"] = datetime.now(HIVE_TZ).isoformat()
                self.state["last_error"] = str(exc)[:500]
                self.state["last_result"] = "website_access_or_parse_error"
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
            f"• ข้อผิดพลาดล่าสุด: {state.get('last_error') or 'ไม่มี'}"
        )
