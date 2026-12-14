"""Low-traffic Inotia War reward control panel for SKYNET V238.

Design goals:
- One slash command: /iwreward.
- One Season has four independently recorded rounds.
- Participant identity is a normalized display name, not a Discord user ID.
- Duplicate names are prevented within a round; the same name across rounds is
  aggregated as one member for reward calculation.
- Firebase reads are user-initiated and cached in the panel session. Writes touch
  only the changed data path, except one batch write for a new Season/index entry.
- No listeners, polling, scheduler, or background worker is created.
"""

from __future__ import annotations

import asyncio
import csv
import hashlib
import io
import re
import unicodedata
from datetime import date, datetime, timezone
from typing import Any, Callable

FIREBASE_ROOT = "inotiawar_rewards"
ROUND_NUMBERS = (1, 2, 3, 4)
MAX_REWARD_GOLD = 9_007_199_254_740_991
MAX_NAME_LENGTH = 48
MAX_NAMES_PER_SUBMISSION = 100
MAX_PANEL_TEXT = 1_900


def _now_iso() -> str:
    return datetime.now(timezone.utc).isoformat(timespec="seconds")


def _season_name(value: str) -> str:
    name = " ".join(str(value or "").split())
    if not name:
        raise ValueError("กรุณาระบุชื่อ Season")
    if len(name) > 64:
        raise ValueError("ชื่อ Season ต้องไม่เกิน 64 ตัวอักษร")
    if any(ord(char) < 32 for char in name):
        raise ValueError("ชื่อ Season มีอักขระควบคุมที่ไม่รองรับ")
    return name


def _normalize_name(value: str) -> str:
    """Canonical identity used only for member matching and duplicate detection."""
    normalized = unicodedata.normalize("NFKC", str(value or ""))
    return " ".join(normalized.split()).casefold()


def _member_key(value: str) -> str:
    normalized = _normalize_name(value)
    if not normalized:
        raise ValueError("ชื่อสมาชิกว่างเปล่า")
    return hashlib.sha256(normalized.encode("utf-8")).hexdigest()


def _season_key(value: str) -> str:
    normalized = _normalize_name(_season_name(value))
    return hashlib.sha256(normalized.encode("utf-8")).hexdigest()[:32]


def _validate_date(value: str) -> str:
    raw = " ".join(str(value or "").split())
    parsed = None
    for fmt in ("%Y-%m-%d", "%d/%m/%Y", "%d-%m-%Y"):
        try:
            parsed = datetime.strptime(raw, fmt).date()
            break
        except ValueError:
            continue
    if parsed is None:
        raise ValueError("วันที่ไม่ถูกต้อง ใช้ YYYY-MM-DD หรือ DD/MM/YYYY เช่น 2026-12-14")
    return parsed.isoformat()


def _parse_reward_amount(value: str) -> int:
    raw = str(value or "").strip().replace(",", "").replace(" ", "")
    if not raw or not raw.isdigit():
        raise ValueError("กรุณากรอกเงินรางวัลเป็นจำนวนเต็ม เช่น 100000000")
    amount = int(raw)
    if amount <= 0:
        raise ValueError("เงินรางวัลต้องมากกว่า 0 Gold")
    if amount > MAX_REWARD_GOLD:
        raise ValueError(f"เงินรางวัลสูงสุดที่รองรับคือ {MAX_REWARD_GOLD:,} Gold")
    return amount


def _format_date(value: str | None) -> str:
    if not value:
        return "ยังไม่ได้กำหนด"
    try:
        return date.fromisoformat(str(value)).strftime("%d/%m/%Y")
    except (TypeError, ValueError):
        return str(value)


def _safe_display_name(discord_module, value: Any) -> str:
    raw = str(value or "ไม่ระบุชื่อ")
    try:
        raw = discord_module.utils.escape_markdown(raw)
        raw = discord_module.utils.escape_mentions(raw)
    except Exception:
        raw = raw.replace("@", "＠")
    return raw[:MAX_NAME_LENGTH]


def _parse_names(text: str) -> list[str]:
    """Read one member per line and reject duplicates inside the submitted batch."""
    result: list[str] = []
    seen: set[str] = set()
    for raw_line in str(text or "").replace("\r", "\n").split("\n"):
        value = raw_line.strip()
        if not value:
            continue
        value = re.sub(r"^(?:[-*•]\s*|\d+[.)]\s*)", "", value).strip()
        value = " ".join(value.split())
        if not value:
            continue
        if len(value) > MAX_NAME_LENGTH:
            raise ValueError(f"ชื่อสมาชิก `{value[:24]}…` ยาวเกิน {MAX_NAME_LENGTH} ตัวอักษร")
        if any(ord(char) < 32 for char in value):
            raise ValueError("ชื่อสมาชิกมีอักขระควบคุมที่ไม่รองรับ")
        key = _member_key(value)
        if key in seen:
            raise ValueError(f"พบชื่อซ้ำในรายการที่กรอก: **{value}** (ระบบไม่บันทึกชุดนี้)")
        seen.add(key)
        result.append(value)
    if not result:
        raise ValueError("กรุณากรอกชื่อสมาชิกอย่างน้อย 1 คน โดยใส่หนึ่งชื่อต่อหนึ่งบรรทัด")
    if len(result) > MAX_NAMES_PER_SUBMISSION:
        raise ValueError(f"เพิ่ม/ลบได้ไม่เกิน {MAX_NAMES_PER_SUBMISSION} ชื่อต่อครั้ง")
    return result


def _participant_name(value: Any) -> str:
    """Read both V237 legacy records and V238 name-only records."""
    if isinstance(value, dict):
        return str(value.get("display_name") or value.get("username") or value.get("name") or "").strip()
    return str(value or "").strip()


def _canonical_participants(raw: Any) -> dict[str, str]:
    """Convert participant data to {normalized-name-hash: display-name} in memory.

    V237 stored Discord IDs and nested member records. V238 stores only a name hash
    and display name. This reader handles both formats without loading other Seasons.
    Duplicate legacy names within a single round collapse to one canonical entry.
    """
    if not isinstance(raw, dict):
        return {}
    canonical: dict[str, str] = {}
    for old_key, value in sorted(raw.items(), key=lambda item: str(item[0])):
        name = _participant_name(value)
        if not name:
            continue
        try:
            key = _member_key(name)
        except ValueError:
            continue
        canonical.setdefault(key, name[:MAX_NAME_LENGTH])
    return canonical


def normalize_season(raw: dict[str, Any]) -> dict[str, Any]:
    """Return an in-memory normalized copy; never writes or mutates the source."""
    if not isinstance(raw, dict):
        raise ValueError("ไม่พบข้อมูล Season")
    result = dict(raw)
    raw_rounds = raw.get("rounds") if isinstance(raw.get("rounds"), dict) else {}
    rounds: dict[str, dict[str, Any]] = {}
    for number in ROUND_NUMBERS:
        item = raw_rounds.get(str(number), {})
        item = dict(item) if isinstance(item, dict) else {}
        item["date"] = str(item.get("date") or "")
        item["participants"] = _canonical_participants(item.get("participants"))
        rounds[str(number)] = item
    result["rounds"] = rounds
    result.setdefault("season_name", "Unnamed Season")
    result.setdefault("reward_total_gold", 0)
    return result


def _round_date_gaps(season: dict[str, Any]) -> list[int]:
    rounds = season.get("rounds") if isinstance(season.get("rounds"), dict) else {}
    return [number for number in ROUND_NUMBERS if not str((rounds.get(str(number)) or {}).get("date") or "").strip()]


def calculate_reward(season: dict[str, Any]) -> dict[str, Any]:
    """Allocate an integer Gold pool proportionally to 1–4 round participations."""
    season = normalize_season(season)
    prize_total = int(season.get("reward_total_gold", 0) or 0)
    if prize_total <= 0:
        raise ValueError("กรุณากรอกเงินรางวัลรวมของ Season ก่อนคำนวณ")
    if prize_total > MAX_REWARD_GOLD:
        raise ValueError(f"เงินรางวัลสูงสุดที่รองรับคือ {MAX_REWARD_GOLD:,} Gold")

    missing_dates = _round_date_gaps(season)
    if missing_dates:
        raise ValueError("กรุณากำหนดวันที่ให้ครบทั้ง 4 รอบก่อนคำนวณ (รอบที่ยังขาด: " + ", ".join(map(str, missing_dates)) + ")")

    aggregated: dict[str, dict[str, Any]] = {}
    round_summary: dict[str, dict[str, Any]] = {}
    rounds = season["rounds"]
    for number in ROUND_NUMBERS:
        round_data = rounds[str(number)]
        participants = round_data["participants"]
        for key, display_name in participants.items():
            item = aggregated.setdefault(
                key,
                {"member_key": key, "display_name": display_name, "attendance_count": 0},
            )
            item["attendance_count"] += 1
        round_summary[str(number)] = {
            "date": round_data["date"],
            "participant_count": len(participants),
            "participants": sorted(participants.values(), key=str.casefold),
        }

    total_units = sum(int(item["attendance_count"]) for item in aggregated.values())
    if total_units <= 0:
        raise ValueError("ยังไม่มีรายชื่อสมาชิกในทั้ง 4 รอบ")

    allocations: list[dict[str, Any]] = []
    remainder_order: list[tuple[int, str]] = []
    allocated_total = 0
    for member_key, item in aggregated.items():
        count = int(item["attendance_count"])
        base_gold, remainder = divmod(prize_total * count, total_units)
        allocated_total += base_gold
        allocations.append({
            "member_key": member_key,
            "display_name": str(item["display_name"]),
            "attendance_count": count,
            "share_percent": (count * 100.0) / total_units,
            "gold": base_gold,
        })
        remainder_order.append((remainder, member_key))

    remaining_gold = prize_total - allocated_total
    remainder_order.sort(key=lambda pair: (-pair[0], pair[1]))
    bonus_keys = {key for _remainder, key in remainder_order[:remaining_gold]}
    for item in allocations:
        if item["member_key"] in bonus_keys:
            item["gold"] += 1

    allocations.sort(key=lambda item: (
        -int(item["attendance_count"]),
        str(item["display_name"]).casefold(),
        str(item["member_key"]),
    ))
    payout_total = sum(int(item["gold"]) for item in allocations)
    if payout_total != prize_total:
        raise ArithmeticError(f"ยอดจัดสรรไม่ตรงกับเงินรางวัล: {payout_total} != {prize_total}")

    return {
        "season_name": str(season.get("season_name") or "Unnamed Season"),
        "reward_total_gold": prize_total,
        "total_units": total_units,
        "member_count": len(allocations),
        "payout_total_gold": payout_total,
        "allocations": allocations,
        "round_summary": round_summary,
        "method": "participation_count_weighted_largest_remainder",
    }


def _round_summary_text(season: dict[str, Any], round_number: int, discord_module) -> str:
    data = season["rounds"][str(round_number)]
    participants = data["participants"]
    names = sorted(participants.values(), key=str.casefold)
    lines = [
        f"📋 **Season {season.get('season_name', '')} — รอบ {round_number}**",
        f"วันที่: **{_format_date(data.get('date'))}** | ผู้เข้าร่วม: **{len(names)} คน**",
        "",
    ]
    if not names:
        lines.append("ยังไม่มีรายชื่อสมาชิก")
    else:
        visible = names[:35]
        lines.extend(f"• {_safe_display_name(discord_module, name)}" for name in visible)
        if len(names) > len(visible):
            lines.append(f"… อีก {len(names) - len(visible)} คน (ดูรายชื่อทั้งหมดในไฟล์ CSV หลังเผยแพร่)")
    return "\n".join(lines)[:MAX_PANEL_TEXT]


def _season_overview_text(season: dict[str, Any]) -> str:
    season = normalize_season(season)
    lines = [f"📊 **สรุปการเข้าร่วม — Season {season.get('season_name', '')}**"]
    all_keys: set[str] = set()
    total_units = 0
    for number in ROUND_NUMBERS:
        item = season["rounds"][str(number)]
        count = len(item["participants"])
        all_keys.update(item["participants"].keys())
        total_units += count
        lines.append(f"• รอบ {number}: {_format_date(item.get('date'))} | {count} คน")
    lines.extend([f"", f"สมาชิกไม่ซ้ำทั้ง Season: **{len(all_keys)} คน**", f"จำนวนการเข้าร่วมรวม: **{total_units} ครั้ง**"])
    if int(season.get("reward_total_gold", 0) or 0) > 0:
        lines.append(f"เงินรางวัลรวมที่กำหนด: **{int(season['reward_total_gold']):,} Gold**")
    else:
        lines.append("เงินรางวัลรวม: ยังไม่ได้กรอก (กรอกหลังบันทึกครบ 4 รอบ)")
    return "\n".join(lines)[:MAX_PANEL_TEXT]


def _preview_text(season: dict[str, Any], calculation: dict[str, Any], discord_module) -> str:
    lines = [
        f"🧮 **Preview เงินรางวัล — Season {season.get('season_name', '')}**",
        f"เงินรางวัลรวม: **{calculation['reward_total_gold']:,} Gold**",
        f"สมาชิก: **{calculation['member_count']} คน** | การเข้าร่วมรวม: **{calculation['total_units']} ครั้ง**",
        "",
        "**ส่วนแบ่งสมาชิก**",
    ]
    for row in calculation["allocations"][:22]:
        lines.append(
            f"• {_safe_display_name(discord_module, row['display_name'])} — "
            f"{row['attendance_count']}/4 รอบ — {row['share_percent']:.2f}% — **{row['gold']:,} Gold**"
        )
    if len(calculation["allocations"]) > 22:
        lines.append(f"… อีก {len(calculation['allocations']) - 22} คนอยู่ในไฟล์รายงานฉบับเต็ม")
    lines.extend(["", f"✅ ยอดตรวจสอบ: **{calculation['payout_total_gold']:,} / {calculation['reward_total_gold']:,} Gold**"])
    return "\n".join(lines)[:MAX_PANEL_TEXT]


def _csv_text(value: Any) -> str:
    text = str(value or "")
    # Prevent spreadsheet formula execution from manually-entered member names.
    if text.lstrip().startswith(("=", "+", "-", "@")):
        return "'" + text
    return text


def _build_report_csv(season: dict[str, Any], calculation: dict[str, Any]) -> bytes:
    buffer = io.StringIO(newline="")
    writer = csv.writer(buffer)
    writer.writerow([
        "record_type", "season", "round", "date", "member_name",
        "attendance_count", "share_percent", "reward_gold",
    ])
    for number in ROUND_NUMBERS:
        round_data = season["rounds"][str(number)]
        for name in sorted(round_data["participants"].values(), key=str.casefold):
            writer.writerow([
                "ROUND_ATTENDANCE", _csv_text(season.get("season_name", "")), number,
                round_data.get("date", ""), _csv_text(name), "", "", "",
            ])
    for item in calculation["allocations"]:
        writer.writerow([
            "SEASON_REWARD", _csv_text(season.get("season_name", "")), "", "", _csv_text(item["display_name"]),
            item["attendance_count"], f"{item['share_percent']:.4f}", item["gold"],
        ])
    return ("\ufeff" + buffer.getvalue()).encode("utf-8")


def register_inotiawar_reward_commands(
    *,
    bot,
    app_commands,
    discord,
    db,
    allowed_role: Callable,
    safe_ack: Callable,
    guarded_followup: Callable,
    guarded_edit: Callable,
    guarded_discord_call: Callable,
):
    """Register the single /iwreward command and its ephemeral Discord control panel."""

    def _guild_base(guild_id: int):
        return db.reference(f"{FIREBASE_ROOT}/{int(guild_id)}")

    def _meta_ref(guild_id: int):
        return _guild_base(guild_id).child("meta").child("seasons")

    def _season_ref(guild_id: int, key: str):
        return _guild_base(guild_id).child("seasons").child(str(key))

    async def _db_get(reference):
        return await asyncio.wait_for(asyncio.to_thread(reference.get), timeout=12)

    async def _db_set(reference, value):
        return await asyncio.wait_for(asyncio.to_thread(reference.set, value), timeout=12)

    async def _db_update(reference, value):
        return await asyncio.wait_for(asyncio.to_thread(reference.update, value), timeout=12)

    async def _admin_allowed(interaction) -> bool:
        guild = getattr(interaction, "guild", None)
        user = getattr(interaction, "user", None)
        if guild is not None and user is not None and int(getattr(user, "id", 0)) == int(getattr(guild, "owner_id", -1)):
            return True
        try:
            if not interaction.response.is_done():
                await interaction.response.send_message("❌ เฉพาะ Server Owner เท่านั้นที่จัดการรางวัล Inotia War ได้", ephemeral=True)
        except Exception:
            pass
        return False

    async def _ack(interaction) -> bool:
        try:
            return bool(await safe_ack(interaction, ephemeral=True))
        except Exception as exc:
            print(f"⚠️ Inotia reward interaction acknowledgement failed safely: {exc!r}", flush=True)
            return False

    async def _edit(interaction, content: str, view):
        return await guarded_edit(
            interaction,
            "inotiawar-reward:panel-edit",
            content=content[:MAX_PANEL_TEXT],
            view=view,
            allowed_mentions=discord.AllowedMentions.none(),
        )

    async def _followup(interaction, content: str):
        return await guarded_followup(
            interaction,
            "inotiawar-reward:panel-followup",
            content[:1_900],
            ephemeral=True,
            allowed_mentions=discord.AllowedMentions.none(),
        )

    def _new_season_record(guild_id: int, name: str) -> dict[str, Any]:
        now = _now_iso()
        return {
            "season_name": name,
            "guild_id": str(guild_id),
            "created_at": now,
            "reward_total_gold": 0,
            "report_channel_id": "",
            "rounds": {
                str(number): {"date": "", "participants": {}}
                for number in ROUND_NUMBERS
            },
        }

    class RewardSession:
        def __init__(self, guild_id: int, season_key: str, data: dict[str, Any], home_view):
            self.guild_id = int(guild_id)
            self.season_key = str(season_key)
            self.home_view = home_view
            self.replace_data(data)

        def replace_data(self, raw_data: dict[str, Any]):
            raw_rounds = raw_data.get("rounds") if isinstance(raw_data, dict) else {}
            raw_rounds = raw_rounds if isinstance(raw_rounds, dict) else {}
            self.legacy_rounds = {
                str(number)
                for number in ROUND_NUMBERS
                if isinstance(raw_rounds.get(str(number)), dict)
                and isinstance(raw_rounds[str(number)].get("participants"), dict)
                and any(isinstance(value, dict) for value in raw_rounds[str(number)]["participants"].values())
            }
            self.data = normalize_season(raw_data)

        @property
        def reference(self):
            return _season_ref(self.guild_id, self.season_key)

        def round_data(self, number: int) -> dict[str, Any]:
            return self.data["rounds"][str(number)]

    class AdminView(discord.ui.View):
        def __init__(self, *, timeout=900):
            super().__init__(timeout=timeout)

        async def interaction_check(self, interaction) -> bool:
            return await _admin_allowed(interaction)

    class SeasonSelect(discord.ui.Select):
        def __init__(self, home_view):
            self.home_view = home_view
            entries = home_view._sorted_entries()
            options = [
                discord.SelectOption(
                    label=str(item.get("season_name") or "Unnamed Season")[:100],
                    value=str(key),
                    description="เปิดข้อมูล Season นี้"[:100],
                )
                for key, item in entries[:25]
            ]
            super().__init__(
                placeholder="เลือก Season ที่ต้องการจัดการ",
                min_values=1,
                max_values=1,
                options=options,
                row=0,
                disabled=not bool(options),
            )

        async def callback(self, interaction):
            if not await _ack(interaction):
                return
            key = str(self.values[0])
            try:
                raw = await _db_get(_season_ref(interaction.guild.id, key))
                if not isinstance(raw, dict):
                    await _edit(interaction, "❌ ไม่พบ Season นี้ใน Firebase กรุณากดโหลดรายการใหม่", self.home_view)
                    return
                session = RewardSession(interaction.guild.id, key, raw, self.home_view)
                view = SeasonPanelView(session)
                await _edit(interaction, view.render(), view)
            except Exception as exc:
                print(f"❌ Inotia reward season load failed: {exc!r}", flush=True)
                await _edit(interaction, f"❌ โหลด Season ไม่สำเร็จ: {str(exc)[:500]}", self.home_view)

    class HomeView(AdminView):
        def __init__(self, interaction, guild_id: int, metadata: dict[str, Any]):
            super().__init__()
            self.panel_interaction = interaction
            self.guild_id = int(guild_id)
            self.metadata = dict(metadata) if isinstance(metadata, dict) else {}
            if self._sorted_entries():
                self.add_item(SeasonSelect(self))

            create_button = discord.ui.Button(label="สร้าง / นำเข้า Season", style=discord.ButtonStyle.success, row=1)
            create_button.callback = self.create_season
            self.add_item(create_button)

            refresh_button = discord.ui.Button(label="โหลดรายการ Season", style=discord.ButtonStyle.secondary, row=1)
            refresh_button.callback = self.refresh
            self.add_item(refresh_button)

        def _sorted_entries(self):
            rows = []
            for key, item in self.metadata.items():
                if isinstance(item, dict):
                    rows.append((str(key), item))
            rows.sort(key=lambda row: str(row[1].get("created_at") or ""), reverse=True)
            return rows

        def render(self) -> str:
            entries = self._sorted_entries()
            lines = [
                "🏆 **INOTIA WAR — REWARD CONTROL PANEL**",
                "หนึ่ง Season มี 4 รอบ | ชื่อซ้ำไม่ได้ภายในรอบเดียวกัน | ใช้ชื่อรวมสมาชิกข้ามรอบ",
                "เลือก Season จากรายการ หรือสร้าง Season ใหม่เพื่อเริ่มบันทึก",
            ]
            if entries:
                lines.append("")
                for _key, item in entries[:8]:
                    lines.append(f"• **{_safe_display_name(discord, item.get('season_name', 'Season'))}**")
                if len(entries) > 8:
                    lines.append(f"… อีก {len(entries) - 8} Season (เมนูเลือกแสดงได้สูงสุด 25 รายการ)")
            else:
                lines.extend([
                    "",
                    "ยังไม่มี Season ในดัชนี V238",
                    "หากเคยสร้างข้อมูลไว้ใน V237 ให้กรอกชื่อ Season เดิมในปุ่มสร้าง / นำเข้า ระบบจะอ่านเฉพาะ Season ที่ระบุ ไม่ดาวน์โหลด Season ทั้งหมด",
                ])
            return "\n".join(lines)[:MAX_PANEL_TEXT]

        async def create_season(self, interaction):
            if not await _admin_allowed(interaction):
                return
            await interaction.response.send_modal(CreateSeasonModal(self))

        async def refresh(self, interaction):
            if not await _admin_allowed(interaction):
                return
            if not await _ack(interaction):
                return
            try:
                latest = await _db_get(_meta_ref(self.guild_id)) or {}
                latest = latest if isinstance(latest, dict) else {}
                refreshed = HomeView(interaction, self.guild_id, latest)
                await _edit(interaction, refreshed.render(), refreshed)
            except Exception as exc:
                await _edit(interaction, f"❌ โหลดรายการ Season ไม่สำเร็จ: {str(exc)[:400]}", self)

    class CreateSeasonModal(discord.ui.Modal):
        def __init__(self, home_view):
            super().__init__(title="สร้าง / นำเข้า Season", timeout=300)
            self.home_view = home_view
            self.season_input = discord.ui.TextInput(
                label="ชื่อ Season เช่น S10",
                placeholder="S10",
                max_length=64,
                required=True,
            )
            self.add_item(self.season_input)

        async def on_submit(self, interaction):
            if not await _admin_allowed(interaction) or not await _ack(interaction):
                return
            try:
                name = _season_name(self.season_input.value)
                key = _season_key(name)
                meta = self.home_view.metadata
                if key in meta:
                    raise ValueError(f"Season **{name}** มีอยู่ในรายการแล้ว กรุณาเลือกจากเมนู")

                ref = _season_ref(self.home_view.guild_id, key)
                existing = await _db_get(ref)  # One targeted lookup; never reads the Seasons collection.
                index_record = {"season_name": name, "created_at": str((existing or {}).get("created_at") or _now_iso())}
                if isinstance(existing, dict):
                    # Import V237/legacy data by indexing its exact Season key. No bulk scan.
                    await _db_set(_meta_ref(self.home_view.guild_id).child(key), index_record)
                    message = f"✅ พบข้อมูล Season **{name}** เดิมและนำเข้ารายการ V238 แล้ว ข้อมูลสมาชิกเดิมยังอยู่ครบ (ระบบจะรวมสมาชิกตามชื่อ ไม่ใช้ Discord ID)"
                else:
                    record = _new_season_record(self.home_view.guild_id, name)
                    root = _guild_base(self.home_view.guild_id)
                    await _db_update(root, {
                        f"seasons/{key}": record,
                        f"meta/seasons/{key}": index_record,
                    })
                    message = f"✅ สร้าง Season **{name}** สำเร็จ มี 4 รอบพร้อมบันทึกวันที่และรายชื่อ"
                self.home_view.metadata[key] = index_record
                await _followup(interaction, message)
                # Rebuild the View so a newly created first Season gains the Select
                # component (the old empty view intentionally had no empty Select).
                updated_home = HomeView(
                    self.home_view.panel_interaction,
                    self.home_view.guild_id,
                    self.home_view.metadata,
                )
                await guarded_edit(
                    self.home_view.panel_interaction,
                    "inotiawar-reward:season-created-refresh",
                    content=updated_home.render(),
                    view=updated_home,
                    allowed_mentions=discord.AllowedMentions.none(),
                )
            except Exception as exc:
                print(f"❌ Inotia reward Season create/import failed: {exc!r}", flush=True)
                await _followup(interaction, f"❌ สร้าง / นำเข้า Season ไม่สำเร็จ: {str(exc)[:550]}")

    class SetDateModal(discord.ui.Modal):
        def __init__(self, session: RewardSession, round_number: int):
            super().__init__(title=f"กำหนดวันที่ — รอบ {round_number}", timeout=300)
            self.session = session
            self.round_number = round_number
            self.date_input = discord.ui.TextInput(
                label="วันที่ (YYYY-MM-DD หรือ DD/MM/YYYY)",
                placeholder="2026-12-14",
                default=str(session.round_data(round_number).get("date") or ""),
                max_length=10,
                required=True,
            )
            self.add_item(self.date_input)

        async def on_submit(self, interaction):
            if not await _admin_allowed(interaction) or not await _ack(interaction):
                return
            try:
                value = _validate_date(self.date_input.value)
                await _db_set(self.session.reference.child("rounds").child(str(self.round_number)).child("date"), value)
                self.session.round_data(self.round_number)["date"] = value
                await _followup(interaction, f"✅ บันทึกวันที่รอบ {self.round_number} เป็น **{_format_date(value)}** แล้ว (Firebase 1 Write)")
            except Exception as exc:
                await _followup(interaction, f"❌ บันทึกวันที่ไม่สำเร็จ: {str(exc)[:450]}")

    class NamesModal(discord.ui.Modal):
        def __init__(self, session: RewardSession, round_number: int, *, remove=False):
            title = "นำสมาชิกออกจากรอบ" if remove else "เพิ่มสมาชิกเข้ารอบ"
            super().__init__(title=f"{title} {round_number}", timeout=300)
            self.session = session
            self.round_number = round_number
            self.remove = remove
            placeholder = "LEO\nPEEN\nWDK\nFAITH"
            self.names_input = discord.ui.TextInput(
                label="ใส่หนึ่งชื่อต่อหนึ่งบรรทัด",
                placeholder=placeholder,
                style=discord.TextStyle.paragraph,
                max_length=4_000,
                required=True,
            )
            self.add_item(self.names_input)

        async def on_submit(self, interaction):
            if not await _admin_allowed(interaction) or not await _ack(interaction):
                return
            try:
                names = _parse_names(self.names_input.value)
                round_data = self.session.round_data(self.round_number)
                raw_participants = round_data.get("participants")
                participants = _canonical_participants(raw_participants)
                # Only legacy V237 records need a one-time full-round conversion.
                # V238 updates use a tiny multipath PATCH containing only changed keys.
                legacy_round = str(self.round_number) in self.session.legacy_rounds
                participants_ref = self.session.reference.child("rounds").child(str(self.round_number)).child("participants")
                changed = 0
                skipped = 0
                patch = {}
                if self.remove:
                    for name in names:
                        key = _member_key(name)
                        if key in participants:
                            participants.pop(key, None)
                            patch[key] = None
                            changed += 1
                        else:
                            skipped += 1
                    if changed:
                        if legacy_round:
                            await _db_set(participants_ref, participants)
                            self.session.legacy_rounds.discard(str(self.round_number))
                        else:
                            await _db_update(participants_ref, patch)
                    round_data["participants"] = participants
                    message = f"✅ นำชื่อออกจากรอบ {self.round_number} จำนวน **{changed} คน**" + (f" | ไม่พบ {skipped} คน" if skipped else "")
                else:
                    for name in names:
                        key = _member_key(name)
                        if key in participants:
                            skipped += 1
                            continue
                        participants[key] = name
                        patch[key] = name
                        changed += 1
                    if changed:
                        # One small PATCH for only added names. A stable normalized-name
                        # hash guarantees that one name cannot create duplicate rows.
                        if legacy_round:
                            await _db_set(participants_ref, participants)
                            self.session.legacy_rounds.discard(str(self.round_number))
                        else:
                            await _db_update(participants_ref, patch)
                    round_data["participants"] = participants
                    message = f"✅ เพิ่มสมาชิกในรอบ {self.round_number} จำนวน **{changed} คน**" + (f" | มีชื่ออยู่แล้ว {skipped} คน (ไม่เพิ่มซ้ำ)" if skipped else "")
                if changed == 0:
                    message = "ℹ️ ไม่มีข้อมูลเปลี่ยนแปลง จึงไม่เขียน Firebase\n" + message
                else:
                    message += "\nกดปุ่ม **รีเฟรชหน้ารอบ** เพื่อดูรายชื่อ/จำนวนล่าสุด (ไม่อ่าน Firebase เพิ่ม)"
                await _followup(interaction, message)
            except Exception as exc:
                print(f"❌ Inotia reward participant update failed: {exc!r}", flush=True)
                await _followup(interaction, f"❌ แก้ไขรายชื่อไม่สำเร็จ: {str(exc)[:550]}")

    class RoundPanelView(AdminView):
        def __init__(self, session: RewardSession, round_number: int):
            super().__init__()
            self.session = session
            self.round_number = round_number
            controls = [
                ("กำหนดวันที่", discord.ButtonStyle.primary, self.set_date, 0),
                ("เพิ่มรายชื่อ", discord.ButtonStyle.success, self.add_names, 0),
                ("นำชื่อออก", discord.ButtonStyle.danger, self.remove_names, 0),
                ("ดูรายชื่อ", discord.ButtonStyle.secondary, self.show_names, 0),
                ("กลับ Season", discord.ButtonStyle.secondary, self.back, 1),
                ("รีเฟรชหน้ารอบ", discord.ButtonStyle.secondary, self.refresh, 1),
            ]
            for label, style, callback, row in controls:
                button = discord.ui.Button(label=label, style=style, row=row)
                button.callback = callback
                self.add_item(button)

        def render(self) -> str:
            item = self.session.round_data(self.round_number)
            participants = _canonical_participants(item.get("participants"))
            names = sorted(participants.values(), key=str.casefold)
            lines = [
                f"📝 **Season {self.session.data.get('season_name', '')} — จัดการรอบ {self.round_number}**",
                f"วันที่: **{_format_date(item.get('date'))}** | สมาชิก: **{len(names)} คน**",
                "ชื่อสมาชิกห้ามซ้ำภายในรอบนี้ แต่สามารถเข้าร่วมรอบอื่นได้ตามปกติ",
            ]
            if names:
                lines.append("")
                lines.extend(f"• {_safe_display_name(discord, name)}" for name in names[:18])
                if len(names) > 18:
                    lines.append(f"… อีก {len(names) - 18} คน (ใช้ปุ่มดูรายชื่อ)")
            return "\n".join(lines)[:MAX_PANEL_TEXT]

        async def set_date(self, interaction):
            if await _admin_allowed(interaction):
                await interaction.response.send_modal(SetDateModal(self.session, self.round_number))

        async def add_names(self, interaction):
            if await _admin_allowed(interaction):
                await interaction.response.send_modal(NamesModal(self.session, self.round_number, remove=False))

        async def remove_names(self, interaction):
            if await _admin_allowed(interaction):
                await interaction.response.send_modal(NamesModal(self.session, self.round_number, remove=True))

        async def show_names(self, interaction):
            if not await _ack(interaction):
                return
            await _edit(interaction, _round_summary_text(self.session.data, self.round_number, discord), RoundNamesView(self.session, self.round_number))

        async def back(self, interaction):
            if not await _ack(interaction):
                return
            view = SeasonPanelView(self.session)
            await _edit(interaction, view.render(), view)

        async def refresh(self, interaction):
            if not await _ack(interaction):
                return
            await _edit(interaction, self.render(), self)

    class RoundNamesView(AdminView):
        def __init__(self, session: RewardSession, round_number: int):
            super().__init__()
            self.session = session
            self.round_number = round_number
            button = discord.ui.Button(label="กลับหน้ารอบ", style=discord.ButtonStyle.secondary)
            button.callback = self.back
            self.add_item(button)

        async def back(self, interaction):
            if not await _ack(interaction):
                return
            view = RoundPanelView(self.session, self.round_number)
            await _edit(interaction, view.render(), view)

    class SeasonSummaryView(AdminView):
        def __init__(self, session: RewardSession):
            super().__init__()
            self.session = session
            self.selected_round: int | None = None
            for number in ROUND_NUMBERS:
                button = discord.ui.Button(label=f"ดูรอบ {number}", style=discord.ButtonStyle.secondary, row=0)
                button.callback = self._round_callback(number)
                self.add_item(button)
            overview = discord.ui.Button(label="ภาพรวม 4 รอบ", style=discord.ButtonStyle.primary, row=1)
            overview.callback = self.show_overview
            self.add_item(overview)
            back = discord.ui.Button(label="กลับ Season", style=discord.ButtonStyle.secondary, row=1)
            back.callback = self.back
            self.add_item(back)

        def _round_callback(self, number):
            async def callback(interaction):
                if not await _ack(interaction):
                    return
                self.selected_round = number
                await _edit(interaction, _round_summary_text(self.session.data, number, discord), self)
            return callback

        async def show_overview(self, interaction):
            if not await _ack(interaction):
                return
            self.selected_round = None
            await _edit(interaction, _season_overview_text(self.session.data), self)

        async def back(self, interaction):
            if not await _ack(interaction):
                return
            view = SeasonPanelView(self.session)
            await _edit(interaction, view.render(), view)

    class RewardAmountModal(discord.ui.Modal):
        def __init__(self, session: RewardSession):
            super().__init__(title="กำหนดเงินรางวัลรวมของ Season", timeout=300)
            self.session = session
            self.amount_input = discord.ui.TextInput(
                label="ยอดเงินรางวัลรวม (Gold)",
                placeholder="100000000",
                default=str(session.data.get("reward_total_gold") or ""),
                max_length=24,
                required=True,
            )
            self.add_item(self.amount_input)

        async def on_submit(self, interaction):
            if not await _admin_allowed(interaction) or not await _ack(interaction):
                return
            try:
                amount = _parse_reward_amount(self.amount_input.value)
                await _db_set(self.session.reference.child("reward_total_gold"), amount)
                self.session.data["reward_total_gold"] = amount
                await _followup(interaction, f"✅ บันทึกเงินรางวัลรวม Season **{amount:,} Gold** แล้ว (Firebase 1 Write)\nขั้นต่อไปกด Preview เพื่อตรวจสอบก่อนเผยแพร่")
            except Exception as exc:
                await _followup(interaction, f"❌ บันทึกเงินรางวัลไม่สำเร็จ: {str(exc)[:450]}")

    class ReportChannelSelect(discord.ui.ChannelSelect):
        def __init__(self, session: RewardSession):
            self.session = session
            super().__init__(
                placeholder="เลือกห้องสำหรับเผยแพร่รายงานรางวัล",
                channel_types=[discord.ChannelType.text],
                min_values=1,
                max_values=1,
                row=2,
            )

        async def callback(self, interaction):
            if not await _ack(interaction):
                return
            try:
                selected = self.values[0]
                channel_id = str(getattr(selected, "id", ""))
                if not channel_id.isdigit():
                    raise ValueError("ไม่สามารถอ่าน ID ของห้องที่เลือกได้")
                await _db_set(self.session.reference.child("report_channel_id"), channel_id)
                self.session.data["report_channel_id"] = channel_id
                updated_view = SeasonPanelView(self.session)
                await _edit(interaction, updated_view.render() + "\n\n✅ บันทึกห้องรายงานแล้ว (Firebase 1 Write)", updated_view)
            except Exception as exc:
                await _followup(interaction, f"❌ ตั้งค่าห้องรายงานไม่สำเร็จ: {str(exc)[:450]}")

    class PreviewView(AdminView):
        def __init__(self, session: RewardSession):
            super().__init__()
            self.session = session
            publish = discord.ui.Button(label="ยืนยันเผยแพร่รายงาน", style=discord.ButtonStyle.success)
            publish.callback = self.publish
            self.add_item(publish)
            back = discord.ui.Button(label="กลับ Season", style=discord.ButtonStyle.secondary)
            back.callback = self.back
            self.add_item(back)

        async def publish(self, interaction):
            await _publish(interaction, self.session)

        async def back(self, interaction):
            if not await _ack(interaction):
                return
            view = SeasonPanelView(self.session)
            await _edit(interaction, view.render(), view)

    class SeasonPanelView(AdminView):
        def __init__(self, session: RewardSession):
            super().__init__()
            self.session = session
            for number in ROUND_NUMBERS:
                button = discord.ui.Button(label=f"รอบ {number}", style=discord.ButtonStyle.primary, row=0)
                button.callback = self._round_callback(number)
                self.add_item(button)

            summary = discord.ui.Button(label="สรุปการเข้าร่วม", style=discord.ButtonStyle.secondary, row=1)
            summary.callback = self.show_summary
            self.add_item(summary)
            prize = discord.ui.Button(label="กรอกเงินรางวัล", style=discord.ButtonStyle.success, row=1)
            prize.callback = self.set_prize
            self.add_item(prize)
            preview = discord.ui.Button(label="Preview", style=discord.ButtonStyle.primary, row=1)
            preview.callback = self.show_preview
            self.add_item(preview)
            self.add_item(ReportChannelSelect(session))
            reload_button = discord.ui.Button(label="โหลดข้อมูลล่าสุด", style=discord.ButtonStyle.secondary, row=3)
            reload_button.callback = self.reload
            self.add_item(reload_button)
            back_button = discord.ui.Button(label="กลับ Season List", style=discord.ButtonStyle.secondary, row=3)
            back_button.callback = self.back
            self.add_item(back_button)

        def render(self) -> str:
            season = self.session.data
            total_members: set[str] = set()
            lines = [
                f"🏆 **Season {season.get('season_name', '')} — Reward Control**",
                "เลือกปุ่มรอบเพื่อกำหนดวันที่และจัดการรายชื่อสมาชิก",
            ]
            for number in ROUND_NUMBERS:
                item = season["rounds"][str(number)]
                participants = _canonical_participants(item.get("participants"))
                total_members.update(participants.keys())
                lines.append(f"• รอบ {number}: {_format_date(item.get('date'))} | {len(participants)} คน")
            lines.extend([
                "",
                f"สมาชิกไม่ซ้ำทั้ง Season: **{len(total_members)} คน**",
                f"เงินรางวัลรวม: **{int(season.get('reward_total_gold', 0) or 0):,} Gold**" if int(season.get("reward_total_gold", 0) or 0) else "เงินรางวัลรวม: ยังไม่กรอก (ใส่ตอนบันทึกครบ 4 รอบ)",
                f"ห้องรายงาน: **ตั้งแล้ว**" if str(season.get("report_channel_id") or "").isdigit() else "ห้องรายงาน: ยังไม่ได้เลือก",
                "",
                "การเปลี่ยนวันที่/รายชื่อ/เงินรางวัลจะเขียนเฉพาะข้อมูลที่แก้ ไม่บันทึก Preview ลง Firebase",
            ])
            return "\n".join(lines)[:MAX_PANEL_TEXT]

        def _round_callback(self, number):
            async def callback(interaction):
                if not await _ack(interaction):
                    return
                view = RoundPanelView(self.session, number)
                await _edit(interaction, view.render(), view)
            return callback

        async def show_summary(self, interaction):
            if not await _ack(interaction):
                return
            view = SeasonSummaryView(self.session)
            await _edit(interaction, _season_overview_text(self.session.data), view)

        async def set_prize(self, interaction):
            if await _admin_allowed(interaction):
                await interaction.response.send_modal(RewardAmountModal(self.session))

        async def show_preview(self, interaction):
            if not await _ack(interaction):
                return
            try:
                calculation = calculate_reward(self.session.data)
                view = PreviewView(self.session)
                await _edit(interaction, _preview_text(self.session.data, calculation, discord), view)
            except Exception as exc:
                await _edit(interaction, f"⚠️ ยังไม่พร้อมคำนวณ: {str(exc)[:1_450]}", self)

        async def publish(self, interaction):
            await _publish(interaction, self.session)

        async def reload(self, interaction):
            if not await _ack(interaction):
                return
            try:
                latest = await _db_get(self.session.reference)
                if not isinstance(latest, dict):
                    raise ValueError("ไม่พบ Season นี้ใน Firebase")
                self.session.replace_data(latest)
                await _edit(interaction, self.render(), self)
            except Exception as exc:
                await _edit(interaction, f"❌ โหลดข้อมูลล่าสุดไม่สำเร็จ: {str(exc)[:450]}", self)

        async def back(self, interaction):
            if not await _ack(interaction):
                return
            home = HomeView(interaction, self.session.guild_id, self.session.home_view.metadata)
            home.panel_interaction = interaction
            await _edit(interaction, home.render(), home)

    async def _publish(interaction, session: RewardSession):
        if not await _admin_allowed(interaction) or not await _ack(interaction):
            return
        file_obj = None
        try:
            # Explicit final refresh: one targeted read protects publishing from a stale panel.
            latest = await _db_get(session.reference)
            if not isinstance(latest, dict):
                raise ValueError("ไม่พบ Season นี้ใน Firebase")
            session.replace_data(latest)
            season = session.data
            calculation = calculate_reward(season)
            channel_id = str(season.get("report_channel_id") or "")
            if not channel_id.isdigit():
                raise ValueError("กรุณาเลือกห้องรายงานจากเมนูในหน้า Season ก่อนเผยแพร่")
            channel = interaction.guild.get_channel(int(channel_id))
            if not isinstance(channel, discord.TextChannel):
                raise ValueError("ไม่พบห้องรายงานใน Server นี้ กรุณาเลือกห้องใหม่จากเมนู")

            bot_member = getattr(interaction.guild, "me", None)
            if bot_member is None and getattr(bot, "user", None) is not None:
                bot_member = interaction.guild.get_member(bot.user.id)
            if bot_member is None:
                raise ValueError("ไม่สามารถตรวจสอบสิทธิ์ของบอทใน Server นี้ได้")
            permissions = channel.permissions_for(bot_member)
            if not permissions.view_channel or not permissions.send_messages or not permissions.attach_files:
                raise ValueError("บอทต้องมีสิทธิ์ View Channel, Send Messages และ Attach Files ในห้องรายงาน")

            embed = discord.Embed(
                title=f"🏆 Inotia War Reward — Season {str(season.get('season_name') or '')[:180]}",
                description=(
                    f"เงินรางวัลรวม **{calculation['reward_total_gold']:,} Gold**\n"
                    f"สมาชิก **{calculation['member_count']} คน** | การเข้าร่วมรวม **{calculation['total_units']} ครั้ง**\n"
                    "คิดส่วนแบ่งตามจำนวนรอบที่เข้าร่วม (สูงสุด 4 หน่วยต่อสมาชิก)"
                ),
                color=discord.Color.gold(),
                timestamp=datetime.now(timezone.utc),
            )
            for number in ROUND_NUMBERS:
                summary = calculation["round_summary"][str(number)]
                embed.add_field(
                    name=f"รอบ {number}",
                    value=f"วันที่ {_format_date(summary['date'])}\nสมาชิก {summary['participant_count']} คน",
                    inline=True,
                )
            embed.add_field(
                name="ยอดตรวจสอบ",
                value=f"**{calculation['payout_total_gold']:,} / {calculation['reward_total_gold']:,} Gold**",
                inline=False,
            )
            csv_bytes = _build_report_csv(season, calculation)
            safe_key = _season_key(str(season.get("season_name") or "season"))[:12]
            file_obj = discord.File(io.BytesIO(csv_bytes), filename=f"inotiawar_{safe_key}_report.csv")
            message = await guarded_discord_call(
                lambda: channel.send(
                    embed=embed,
                    file=file_obj,
                    allowed_mentions=discord.AllowedMentions.none(),
                ),
                context="inotiawar-reward:publish",
                background=False,
                wait_for_cooldown=True,
            )
            if message is None:
                raise RuntimeError("Discord REST Guard ยังไม่อนุญาตให้ส่งรายงาน กรุณาลองใหม่ภายหลัง")

            # The Discord post is already successful. If the small audit-marker write
            # fails, do not tell the owner to retry and accidentally publish duplicates.
            published_at = _now_iso()
            session.data = season
            session.data["last_published_at"] = published_at
            audit_saved = True
            try:
                await _db_update(session.reference, {
                    "last_published_at": published_at,
                    "last_published_channel_id": str(channel.id),
                })
            except Exception as audit_exc:
                audit_saved = False
                print(f"⚠️ Inotia reward report sent but publish marker write failed: {audit_exc!r}", flush=True)
            if audit_saved:
                confirmation = (
                    f"✅ เผยแพร่รายงาน Season **{_safe_display_name(discord, season.get('season_name'))}** ไปยัง {channel.mention} แล้ว\n"
                    f"ส่ง 1 ข้อความพร้อม CSV | ยอดรวม **{calculation['payout_total_gold']:,} Gold** ตรงกับเงินรางวัลที่กำหนด"
                )
            else:
                confirmation = (
                    f"✅ ส่งรายงาน Season **{_safe_display_name(discord, season.get('season_name'))}** ไปยัง {channel.mention} แล้ว\n"
                    "⚠️ แต่บันทึกประวัติการเผยแพร่ใน Firebase ไม่สำเร็จ รายงานถูกส่งแล้ว ห้ามกดเผยแพร่ซ้ำทันที"
                )
            await _followup(interaction, confirmation)
        except Exception as exc:
            print(f"❌ Inotia reward publish failed: {exc!r}", flush=True)
            await _followup(interaction, f"❌ เผยแพร่รายงานไม่สำเร็จ: {str(exc)[:600]}")
        finally:
            if file_obj is not None:
                try:
                    file_obj.close()
                except Exception:
                    pass

    @bot.tree.command(
        name="iwreward",
        description="เปิดหน้าควบคุม Season, รายชื่อ 4 รอบ และเงินรางวัล Inotia War",
    )
    @allowed_role()
    async def iwreward(interaction: discord.Interaction):
        if interaction.guild is None:
            await interaction.response.send_message("คำสั่งนี้ใช้ได้เฉพาะภายใน Discord Server", ephemeral=True)
            return
        if not await _ack(interaction):
            return
        try:
            # Read only the small metadata index, never the complete Seasons tree.
            metadata = await _db_get(_meta_ref(interaction.guild.id)) or {}
            if not isinstance(metadata, dict):
                metadata = {}
            view = HomeView(interaction, interaction.guild.id, metadata)
            await _edit(interaction, view.render(), view)
        except Exception as exc:
            print(f"❌ /iwreward control panel failed: {exc!r}", flush=True)
            await guarded_followup(
                interaction,
                "inotiawar-reward:panel-open-error",
                f"❌ เปิดหน้าควบคุมไม่สำเร็จ: {str(exc)[:600]}",
                ephemeral=True,
                allowed_mentions=discord.AllowedMentions.none(),
            )

    print(
        "✅ Inotia War Reward Calculator registered | command=/iwreward | "
        "ui=ephemeral-control-panel | rounds=4 | member_identity=normalized_name | "
        "duplicate_scope=per_round | firebase=no_polling_no_listener_no_background_worker",
        flush=True,
    )
    return iwreward
