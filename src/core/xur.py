# -*- coding: utf-8 -*-
"""机灵大哥 · /老九 —— Xur（仄）本周售卖卡片数据。

数据链路
--------
1. Bungie GetVendor：/Destiny2/{mt}/Profile/{mid}/Character/{cid}/Vendors/2190858386/
   components=400,402,305。售卖列表（402）与物品属性（305）**必须带 OAuth 授权**，
   否则 InsufficientPrivileges —— 所以 /老九 只对已绑定用户可用。
   逐角色请求后按 itemHash 合并：异域护甲 3 职业各 3 件（2025 起仄卖全职业），
   每件只在自己职业的角色请求里出现；合并天然覆盖全职业。
2. Manifest 反查：DestinyInventoryItemDefinition（名称/图标/类型/稀有度/职业）、
   DestinyVendorDefinition（图标 + locations[vendorLocationIndex] → 目的地名称）。
3. 图标经 image_cache 落 data/images/items/。
4. 组装给 lao_jiu_card.html（复用 base_card.css，金主题 #ceae33）。

失败语义：接口失败抛 BungieError（插件层转人话）；已拿到数据但渲染失败时
插件用本模块附带的 text_fallback 发纯文本列表，绝不静默。
"""

from __future__ import annotations

import asyncio
import time
from datetime import datetime, timedelta, timezone
from typing import Any

from nonebot.log import logger

from core import bungie_api, image_cache, manifest_db
from core.bungie_oauth import BungieError

XUR_VENDOR_HASH = 2190858386

# 六维属性 hash → 标签。⚠️ Edge of Fate 后 Bungie 沿用旧 hash 但语义全部重排
# （2026-09-22 Manifest 实测：392767087 现叫「生命值」、4244567218 叫「近战」…），
# 按当前 DestinyStatDefinition 中文名对齐；显示顺序按用户规格
# 生命、近战、手雷、超能、职业、武器（grid 3×2 行优先）。
_STATS: tuple[tuple[int, str], ...] = (
    (392767087, "生命"),
    (4244567218, "近战"),
    (1735777505, "手雷"),
    (144602215, "超能"),
    (1943323491, "职业"),
    (2996146975, "武器"),
)
_CLASS_NAMES = {0: "猎人", 1: "泰坦", 2: "术士"}
# 职业专属护甲（披风/印记/臂环）：itemType=0 无法用枚举区分，按类型名识别
_CLASS_ITEM_TYPE_NAMES = ("术士臂环", "泰坦印记", "猎人披风")
_ARMOR_TYPE_ORDER = ("头盔", "臂铠", "胸甲", "腿部护甲", "职业件")

_TTL = 300.0  # 商人售卖 5 分钟缓存，避免同群刷屏打爆接口
_cache: dict[str, tuple[dict[str, Any], float]] = {}

_BJT = timezone(timedelta(hours=8))


async def _fetch_merged(mt: int, mid: str, token: str) -> dict[str, Any]:
    """逐角色拉仄的售卖并按 itemHash 合并（带 5 分钟缓存）。

    Bungie 把「仄根本不在场」直接报成 HTTP 500 + ErrorStatus=DestinyVendorNotFound
    （2026-09-24 实测）。这不是接口故障，是正常状态 ⇒ 转成专属码 XurAbsent，
    让插件层给一句有意思的提醒，而不是干巴巴的「HTTP 500」。
    """
    key = f"{mt}:{mid}"
    cached = _cache.get(key)
    if cached and time.time() - cached[1] < _TTL:
        return cached[0]

    char_ids = await bungie_api.get_character_ids(mt, mid, token)
    if not char_ids:
        raise BungieError("该档案下没有可用角色")

    try:
        result = await _fetch_loop(char_ids, mt, mid, token)
    except BungieError as exc:
        if exc.error_status == "DestinyVendorNotFound":
            raise BungieError(
                "仄本周不在（周五数据刷新后归来）",
                error_status="XurAbsent",
            ) from exc
        raise
    _cache[key] = (result, time.time())
    return result


async def _fetch_loop(char_ids: list[str], mt: int, mid: str, token: str) -> dict[str, Any]:
    """逐角色请求仄的售卖并按 itemHash 合并（整轮最多 3 轮重试，stats 缺失兜底）。"""
    for round_no in range(1, 4):
        merged: dict[int, dict[str, Any]] = {}
        vendor_data: dict[str, Any] | None = None
        for cid in char_ids:
            # ⚠️ 305（stats）必须与 304（instances）一起请求才会返回（2026-09-22 实测）：
            # 只给 305 时 itemComponents 里只有 sockets，stats 整块静默缺失。
            path = (
                f"/Destiny2/{mt}/Profile/{mid}/Character/{cid}"
                f"/Vendors/{XUR_VENDOR_HASH}/?components=400,402,304,305"
            )
            resp: dict[str, Any] | None = None
            # 402/305 组件响应较大，Bungie 偶发 ReadTimeout —— 重试 3 次
            for attempt in range(1, 4):
                try:
                    resp = await bungie_api._get_json(path, token)
                    break
                except BungieError as exc:
                    if attempt == 3 or "网络错误" not in str(exc):
                        raise
                    await asyncio.sleep(1)
            assert resp is not None
            if vendor_data is None:
                vendor_data = (resp.get("vendor") or {}).get("data")
            stats_all = ((resp.get("itemComponents") or {}).get("stats") or {}).get("data") or {}
            for sale in ((resp.get("sales") or {}).get("data") or {}).values():
                ih = sale.get("itemHash")
                if ih is None or ih in merged:
                    continue
                merged[ih] = {
                    "sale": sale,
                    "stats": (stats_all.get(str(sale.get("vendorItemIndex"))) or {}).get("stats") or {},
                }
        stats_ok = all(
            bool(entry["stats"]) or not entry["sale"].get("costs")
            for entry in merged.values()
        )
        if stats_ok or round_no == 3:
            if not stats_ok:
                logger.warning("[老九] itemComponents.stats 三轮重试仍缺失，六维将显示为空")
            break
        await asyncio.sleep(1)

    return {"vendor": vendor_data or {}, "sales": merged}


def _parse_refresh(raw: str) -> datetime | None:
    """nextRefreshDate（ISO/UTC）→ 北京时间 aware datetime。"""
    if not raw:
        return None
    try:
        return datetime.fromisoformat(raw.replace("Z", "+00:00")).astimezone(_BJT)
    except ValueError:
        return None


def _format_countdown(dt: datetime | None) -> str:
    if dt is None:
        return ""
    delta = dt - datetime.now(_BJT)
    seconds = max(0, int(delta.total_seconds()))
    days, rem = divmod(seconds, 86400)
    hours, rem = divmod(rem, 3600)
    minutes = rem // 60
    if days:
        return f"{days} 天 {hours} 小时"
    if hours:
        return f"{hours} 小时 {minutes:02d} 分"
    return f"{minutes} 分"


async def build_xur_card_data(
    mt: int, mid: str, access_token: str
) -> dict[str, Any]:
    """组装 /老九 卡片数据（复用 build_card_data_for_member 的纯档案入参模式）。

    Raises:
        BungieError: 仄不在场 / 接口失败 / 未带授权。
    """
    merged = await _fetch_merged(mt, mid, access_token)
    if not merged["sales"]:
        # 极少数边界：接口通了但 402 里一个售卖条目都没有（仄在场但没货）。
        # 也走 XurAbsent 专属码，让插件层给同一句有意思的提醒。
        raise BungieError("仄本周没有可展示的售卖物品", error_status="XurAbsent")

    vdef = await manifest_db.get_definition("DestinyVendorDefinition", XUR_VENDOR_HASH) or {}
    vendor_icons = vdef.get("displayProperties") or {}

    # 位置：vendor.data.vendorLocationIndex → VendorDefinition.locations[i] → 目的地
    location = ""
    vendor_data: dict[str, Any] = merged["vendor"]
    loc_index = vendor_data.get("vendorLocationIndex") or 0
    locations = vdef.get("locations") or []
    dest_hash = None
    if locations:
        loc = locations[min(loc_index, len(locations) - 1)]
        dest_hash = loc.get("destinationHash")
    if dest_hash:
        dest = await manifest_db.get_definition("DestinyDestinationDefinition", dest_hash) or {}
        place_hash = dest.get("placeHash")
        place = await manifest_db.get_definition("DestinyPlaceDefinition", place_hash) or {}
        dest_name = (dest.get("displayProperties") or {}).get("name") or ""
        place_name = (place.get("displayProperties") or {}).get("name") or ""
        location = f"{place_name} · {dest_name}" if place_name else dest_name

    # 货币名与货币图标（实测 800069450=奇异硬币，图标随价格显示；名称从 Manifest
    # 反查，绝不硬编码 —— 售价货币换了这里自动跟）
    cost_names: dict[int, str] = {}
    cost_icons: dict[int, str] = {}
    for sale in merged["sales"].values():
        for cost in sale["sale"].get("costs") or []:
            ch = cost.get("itemHash")
            if ch and ch not in cost_names:
                cdef = await manifest_db.get_definition("DestinyInventoryItemDefinition", ch) or {}
                cost_names[ch] = ((cdef.get("displayProperties") or {}).get("name")) or "？"
                cicon = (cdef.get("displayProperties") or {}).get("icon") or ""
                cost_icons[ch] = (await image_cache.ensure_item(cicon)) or "" if cicon else ""

    # 组装物品条目
    normal: list[dict[str, Any]] = []
    class_items: list[dict[str, Any]] = []
    for ih, entry in merged["sales"].items():
        sale = entry["sale"]
        costs = sale.get("costs") or []
        idef = await manifest_db.get_definition("DestinyInventoryItemDefinition", ih)
        if idef is None:
            continue
        inv = idef.get("inventory") or {}
        tier = inv.get("tierTypeName") or ""
        dp = idef.get("displayProperties") or {}
        type_name = idef.get("itemTypeDisplayName") or ""
        is_class_item = type_name in _CLASS_ITEM_TYPE_NAMES
        # 只展示「异域 + 有标价」的实物：护甲(2)/武器(3)/职业件；任务/水晶/分类全跳过
        if tier != "异域" or not costs:
            continue
        if idef.get("itemType") not in (2, 3) and not is_class_item:
            continue

        stats_raw = entry["stats"]
        stats = []
        total = 0
        for stat_hash, label in _STATS:
            # ⚠️ Bungie JSON 解出来的 dict 键一律是**字符串**，int 键永远查不到
            value = int(
                (stats_raw.get(str(stat_hash)) or stats_raw.get(stat_hash) or {}).get("value")
                or 0
            )
            total += value
            stats.append({"label": label, "value": str(value)})
        class_type = idef.get("classType")
        class_label = _CLASS_NAMES.get(class_type, "")
        type_label = type_name if is_class_item or not class_label else f"{class_label} · {type_name}"

        icon_rel = dp.get("icon") or ""
        icon_src = await image_cache.ensure_item(icon_rel) if icon_rel else None

        cost = costs[0]
        item: dict[str, Any] = {
            "name": dp.get("name") or "？",
            "type_label": type_label,
            "icon_src": icon_src or "",
            "icon_char": (dp.get("name") or "？")[:1],
            "stats": stats if total > 0 else [],
            "t_label": f"T{total}" if total > 0 else "",
            "cost": f"{cost.get('quantity', '？')}",
            "cost_name": cost_names.get(cost.get("itemHash"), ""),
            "cost_icon": cost_icons.get(cost.get("itemHash"), ""),
            "sub_label": "默认皮肤" if is_class_item else "",
            "_sort": (
                class_type if class_type in (0, 1, 2) else 9,
                _ARMOR_TYPE_ORDER.index(type_name) if type_name in _ARMOR_TYPE_ORDER else 8,
            ),
        }
        (class_items if is_class_item else normal).append(item)

    normal.sort(key=lambda x: x["_sort"])
    class_items.sort(key=lambda x: x["_sort"])
    for it in normal + class_items:
        it.pop("_sort")
    if not normal and not class_items:
        raise BungieError("仄本周没有可展示的售卖物品")

    now_bjt = datetime.now(_BJT)
    refresh_dt = _parse_refresh(vendor_data.get("nextRefreshDate") or "")
    updated = now_bjt.strftime("%m-%d %H:%M")
    countdown = _format_countdown(refresh_dt)
    refresh_text = refresh_dt.strftime("%m-%d %H:%M") if refresh_dt else "每周五"

    # banner 形象图：largeIcon 是仄的方形立绘（铺 banner 右侧，左侧渐变遮罩保文字）
    banner_figure = await image_cache.ensure_item(vendor_icons.get("largeIcon") or "")

    def _text_line(items: list[dict[str, Any]]) -> list[str]:
        lines = []
        for it in items:
            extra = f"（{it['t_label']}）" if it["t_label"] else ""
            price = f" {it['cost']}×{it['cost_name']}" if it["cost"] else ""
            lines.append(f"· {it['name']}{extra} {it['type_label']}{price}")
        return lines

    return {
        "title": "仄 · 周常异域商人",
        "subtitle": "Xur 公共货商 · 每周刷新",
        "location": location or "位置未知",
        "updated": updated,
        "refresh_text": refresh_text,
        "banner_figure_src": banner_figure or "",
        "sections": [
            {"title": "多样奇异优惠", "items": normal, "with_stats": True},
            {"title": "奇异职业金", "items": class_items, "with_stats": False},
        ],
        "footer_left": "机灵大哥 · 数据来自 Bungie API",
        "footer_right": f"刷新倒计时 {countdown}" if countdown else "每周五刷新",
        "text_fallback": "\n".join(
            [f"仄 · {location or '位置未知'}"]
            + ["【多样奇异优惠】"] + _text_line(normal)
            + ["【奇异职业金】"] + _text_line(class_items)
            + [f"价格均为 {next(iter(cost_names.values()), '？')}；{refresh_text} 刷新"]
        ),
    }
