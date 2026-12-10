# -*- coding: utf-8 -*-
"""机灵大哥 · /职业金 —— 列出玩家**实际拥有**的职业金（职业物品槽异域护甲）。

    /职业金                  泰坦 → 猎人 → 术士 三个区块
    /职业金 泰坦             只看泰坦印记（也接受 titan / hunter / warlock）
    /职业金 猎人 名字#1234    查别人（公开可见的部分：装备栏；仓库通常需要对方开放）

什么是「职业金」：**职业物品槽**的异域护甲 —— 泰坦「印记」/ 猎人「披风」/ 术士「臂环」
（判据 = 物品定义 ``itemTypeDisplayName`` 含这三个词之一）。
⚠️ 不是全仓库的异域护甲：头盔/胸甲那些走 /仓库搜索 与 /护甲，这里只收职业物品。

数据源（Bungie Profile 组件，一次请求）：
    102 仓库  201 角色背包  205 角色装备  ——「实际拥有」的物品清单
    300 物品实例（光等 + itemStats 兜底）  304 物品属性（六维权威来源）
    305 物品插槽（两个特性的 plug 取自**实例**，不是 Manifest 定义池）
六维中文名与图标一律取自 ``DestinyStatDefinition``（官方名：武器/生命值/职业/手雷/超能/近战）。
"""

from __future__ import annotations

import asyncio
import time
from pathlib import Path
from typing import Any

from nonebot.log import logger

from core import armor_search, image_cache, manifest_db
from core.player_stats import build_player_banner
from core.weekly_stats import ARMOR_STAT_HASHES, get_profile_item_components

# ARMOR_STAT_HASHES 是 (hash, 旧中文名) 元组；职业金只取纯 hash
CLASS_STAT_HASHES = tuple(
    h[0] if isinstance(h, (tuple, list)) else int(h) for h in ARMOR_STAT_HASHES
)

# 仓库 + 角色背包 + 角色装备 + 实例 + 属性 + 插槽
COMPONENTS = "102,201,205,300,304,305"

ITEM_TYPE_ARMOR = 2
EXOTIC_TIER = "异域"

# 职业物品槽的 itemTypeDisplayName 关键词（泰坦印记 / 猎人披风 / 术士臂环）
CLASS_ITEM_KEYWORDS = ("印记", "披风", "臂环")

# 职业分组顺序与英文名别名（匹配时统一小写）
CLASS_ORDER: tuple[tuple[int, str], ...] = ((0, "泰坦"), (1, "猎人"), (2, "术士"))
CLASS_ALIASES: dict[str, int] = {
    "泰坦": 0, "titan": 0,
    "猎人": 1, "hunter": 1,
    "术士": 2, "warlock": 2, "法师": 2,
}

# 展示上限
MAX_STATS = 6
MAX_PERKS = 2
MAX_PER_CLASS = 12

# 特性描述截断长度（模板里还会再 ellipsis 一层，这里防极端长文撑爆布局）
PERK_DESC_LEN = 80

# 非特性插槽类别：着色器 / 外观 / 能量 / 模组 —— 一律不当「特性」展示
_SKIP_CATEGORY_KEYS = ("shader", "ornament", "energy", "mods", "enhancements")


def _u(value: Any) -> int:
    return manifest_db.to_unsigned_hash(value)


def _is_class_item(definition: dict[str, Any]) -> bool:
    """职业物品槽判据：itemTypeDisplayName 含 印记/披风/臂环 之一。"""
    type_display = str(definition.get("itemTypeDisplayName") or "")
    return any(word in type_display for word in CLASS_ITEM_KEYWORDS)


def _class_index_of(definition: dict[str, Any]) -> int:
    """物品定义 → 职业序号（0/1/2；classType=3 一律不收）。"""
    try:
        raw = definition.get("classType")
        index = int(raw) if raw is not None else 3
    except (TypeError, ValueError):
        return 3
    return index if index in (0, 1, 2) else 3


async def build_class_exotic_card_data(
    membership_type: int,
    membership_id: str,
    display_name: str = "",
    access_token: str = "",
    class_filter: int | None = None,
) -> dict[str, Any]:
    """组装 /职业金 卡片数据。返回 {} 表示一件职业金都没有。"""
    started = time.perf_counter()

    banner, comps = await asyncio.gather(
        build_player_banner(membership_type, membership_id, display_name, access_token),
        get_profile_item_components(
            membership_type, membership_id, access_token, components=COMPONENTS
        ),
    )
    banner = banner or {}
    comps = comps or {}
    characters = comps.get("characters") or {}

    # ---- ① 候选：仓库 + 每个角色的装备栏/背包，带「来源标签」 ----
    candidates: list[tuple[dict[str, Any], str]] = []
    for entry in (comps.get("profile_inventory") or {}).get("items") or []:
        candidates.append((entry, "仓库"))
    for cid in characters:
        char_label = _char_label((characters.get(cid) or {}).get("classType"))
        for entry in (comps.get("equipment") or {}).get(cid, {}).get("items") or []:
            candidates.append((entry, f"{char_label}·装备栏"))
        for entry in (comps.get("character_inventory") or {}).get(cid, {}).get("items") or []:
            candidates.append((entry, f"{char_label}·背包"))

    item_hashes = {_u(entry.get("itemHash")) for entry, _ in candidates}
    item_hashes.discard(0)
    defs = (
        await manifest_db.get_definitions(manifest_db.ITEM_TABLE, sorted(item_hashes))
        if item_hashes
        else {}
    )

    # ---- ② 筛选：护甲 + 异域 + 职业物品槽（印记/披风/臂环） ----
    picked: list[tuple[dict[str, Any], str, dict[str, Any]]] = []
    seen: set[tuple[int, str]] = set()
    for entry, owner in candidates:
        definition = defs.get(_u(entry.get("itemHash"))) or {}
        if definition.get("itemType") != ITEM_TYPE_ARMOR:
            continue
        inventory = definition.get("inventory") or {}
        if str(inventory.get("tierTypeName") or "").strip() != EXOTIC_TIER:
            continue
        if not _is_class_item(definition):
            continue
        class_index = _class_index_of(definition)
        if class_index == 3:
            continue
        if class_filter is not None and class_index != class_filter:
            continue
        name = str((definition.get("displayProperties") or {}).get("name") or "").strip()
        if not name:
            continue
        # 按实例去重：同一实例只可能在一个桶（仓库/装备/背包互斥），
        # 不能用 (class, name) 否则同名不同 Roll/不同款会被错误合并成一件
        iid = str(entry.get("itemInstanceId") or "")
        key = (class_index, iid) if iid else (class_index, _u(entry.get("itemHash")))
        if key in seen:
            continue
        seen.add(key)
        picked.append(
            (definition, owner, {"iid": str(entry.get("itemInstanceId") or ""), "class": class_index})
        )

    if not picked:
        logger.info(f"[职业金] 无命中 | 候选={len(candidates)} class_filter={class_filter}")
        return {}

    # ---- ③ 批量取定义：插件（特性）/ 六维 stat ----
    plug_hashes: set[int] = set()
    for definition, _owner, meta in picked:
        for socket in (comps.get("sockets") or {}).get(meta["iid"], {}).get("sockets") or []:
            h = _u(socket.get("plugHash"))
            if h:
                plug_hashes.add(h)
            for rp in socket.get("reusablePlugs") or []:
                h = _u(rp.get("plugItemHash"))
                if h:
                    plug_hashes.add(h)
    plug_defs = (
        await manifest_db.get_definitions(manifest_db.ITEM_TABLE, sorted(plug_hashes))
        if plug_hashes
        else {}
    )
    stat_defs = await manifest_db.get_definitions(
        manifest_db.STAT_TABLE, list(CLASS_STAT_HASHES)
    )

    # ---- ④ 图标一次下齐（护甲图标 + 六维图标 + 特性图标） ----
    icon_paths = {
        _u(definition.get("hash")): (
            (definition.get("displayProperties") or {}).get("icon") or ""
        ).strip()
        for definition, _, _ in picked
    }
    wanted = {p for p in icon_paths.values() if p}
    for h in CLASS_STAT_HASHES:
        p = (((stat_defs.get(h) or {}).get("displayProperties") or {}).get("icon") or "").strip()
        if p:
            wanted.add(p)
    perk_cache: dict[str, list[dict[str, Any]]] = {}
    for definition, _owner, meta in picked:
        perks = _instance_perks(comps, meta["iid"], plug_defs)
        perk_cache[meta["iid"]] = perks
        for perk in perks:
            if perk["icon"]:
                wanted.add(perk["icon"])
    icon_map = (
        await image_cache.ensure_many(sorted(wanted), image_cache.KIND_ICONS)
        if wanted
        else {}
    )

    def _src(path: str) -> str:
        local = icon_map.get(path)
        return Path(local).as_uri() if local else ""

    stat_icon_src = {
        h: _src(
            (((stat_defs.get(h) or {}).get("displayProperties") or {}).get("icon") or "").strip()
        )
        for h in CLASS_STAT_HASHES
    }
    stat_names = {
        h: armor_search._sanitize(
            ((stat_defs.get(h) or {}).get("displayProperties") or {}).get("name") or ""
        )
        for h in CLASS_STAT_HASHES
    }

    # ---- ⑤ 组装行（六维 + 两特性 + 来源标签） ----
    groups: list[dict[str, Any]] = []
    total = 0
    for class_index, class_label in CLASS_ORDER:
        # filter 模式只出目标职业区块（其他职业根本不进 groups）
        if class_filter is not None and class_index != class_filter:
            continue
        mine = [row for row in picked if row[2]["class"] == class_index]
        rows: list[dict[str, Any]] = []
        for definition, owner, meta in mine:
            if len(rows) >= MAX_PER_CLASS:
                break
            instance = (comps.get("instances") or {}).get(meta["iid"]) or {}
            rows.append(
                {
                    "name": str((definition.get("displayProperties") or {}).get("name") or ""),
                    "slot": str(definition.get("itemTypeDisplayName") or ""),
                    "owner": owner,
                    "light": (instance.get("primaryStat") or {}).get("value") or "",
                    "icon_src": _src(icon_paths.get(_u(definition.get("hash"))) or ""),
                    "stats": _instance_stats(comps, meta["iid"], stat_names, stat_icon_src),
                    "perks": _finalize_perks(perk_cache.get(meta["iid"]) or [], _src),
                }
            )
        rows.sort(key=lambda r: r["owner"])
        total += len(mine)
        groups.append(
            {
                "class_label": class_label,
                "items": rows,
                "empty": not rows,
                "total": len(mine),
                "hidden": max(0, len(mine) - len(rows)),
            }
        )

    elapsed = time.perf_counter() - started
    counts = " ".join(f"{g['class_label']}{g['total']}" for g in groups)
    logger.info(f"[职业金] 就绪 | {counts} | 共 {total} 件 | 耗时={elapsed:.1f}s")

    chips = [f"共 {total} 件职业金"]
    chips += [f"{g['class_label']} {g['total']}" for g in groups]

    fallback = ["职业金（职业物品槽异域护甲）"]
    for group in groups:
        # 去重名字（同名囤货多件只列一次），件数用 total
        names = "、".join(dict.fromkeys(item["name"] for item in group["items"])) or "暂无"
        extra = f"（{group['total']} 件）" if group["total"] > 1 else ""
        fallback.append(f"{group['class_label']}：{names}{extra}")

    return {
        "title": banner.get("name") or display_name,
        "banner_emblem_src": banner.get("banner_emblem_src") or "",
        "player_meta": banner.get("player_meta") or {},
        "subtitle": "仓库 + 装备栏里的职业金（印记 / 披风 / 臂环）",
        "chips": chips,
        "groups": groups,
        "text_fallback": "\n".join(fallback),
        "footer_left": "职业金 · CLASS EXOTICS",
        "footer_right": f"数据来源 Bungie API · {time.strftime('%Y-%m-%d %H:%M')}",
    }


# ---------------------------------------------------------------------------
# 实例级数据：六维（304 权威 / 300 兜底）与特性（305）
# ---------------------------------------------------------------------------
def _instance_stats(
    comps: dict[str, Any],
    iid: str,
    stat_names: dict[int, str],
    stat_icon_src: dict[int, str],
) -> list[dict[str, Any]]:
    """六维：304（ItemStats）为权威，300 的 itemStats 兜底；实例没有就不展示。"""
    values: dict[int, int] = {}
    # 组件 304：{"<statHash>": {"statHash", "value"}}
    block = ((comps.get("stats") or {}).get(iid) or {}).get("stats") or {}
    for raw_hash, entry in block.items():
        h = _u(raw_hash)
        if h in stat_names:
            values[h] = max(values.get(h, 0), int((entry or {}).get("value") or 0))
    # 组件 300 兜底：ItemInstanceComponent.itemStats
    for entry in ((comps.get("instances") or {}).get(iid) or {}).get("itemStats") or []:
        h = _u((entry or {}).get("statHash"))
        if h in stat_names:
            values[h] = max(values.get(h, 0), int((entry or {}).get("value") or 0))

    if not values:
        return []
    rows: list[dict[str, Any]] = []
    for h in CLASS_STAT_HASHES[:MAX_STATS]:
        rows.append(
            {
                "name": stat_names.get(h) or "",
                "value": values.get(h, 0),
                "icon_src": stat_icon_src.get(h, ""),
            }
        )
    return rows


def _instance_perks(
    comps: dict[str, Any], iid: str, plug_defs: dict[int, dict[str, Any]]
) -> list[dict[str, Any]]:
    """从**实例插槽**（组件 305）取最多两个特性。

    · 第一个 = 固有异域特性（plugCategoryIdentifier 含 intrinsics / 类型名「固有」）；
    · 第二个 = 随机特性（TFS 异域职业物品的第二个可选槽就落在这里）；
    · 着色器 / 外观 / 能量 / 模组 / 弃用特性 / 空插槽一律跳过。
    ⚠️ 实例的 plugHash 是玩家**实际插上**的插件 —— 这正是「职业金双特性随机 roll」
       的真实数据，不能拿 Manifest 定义侧的池子代替。
    """
    intrinsic: dict[str, Any] | None = None
    extra: dict[str, Any] | None = None
    candidates: list[dict[str, Any]] = []

    for socket in (comps.get("sockets") or {}).get(iid, {}).get("sockets") or []:
        if socket.get("isVisible") is False:
            continue
        plug_hash = _u(socket.get("plugHash"))
        if not plug_hash:
            continue
        plug = plug_defs.get(plug_hash) or {}
        display = plug.get("displayProperties") or {}
        name = armor_search._sanitize(display.get("name") or "")
        if not name or name in armor_search._NOISE_NAMES:
            continue
        type_display = str(plug.get("itemTypeDisplayName") or "").strip()
        if type_display in armor_search._NOISE_TYPE_NAMES or "弃用" in type_display:
            continue
        category = str((plug.get("plug") or {}).get("plugCategoryIdentifier") or "")
        if any(key in category for key in _SKIP_CATEGORY_KEYS):
            continue

        is_intrinsic = "intrinsics" in category or type_display == "固有"
        is_perk = "perk" in category or type_display == "特性"
        # 只收异域特性（固有 / 特性），排除模组 / 着色器 / 升级 / 外观
        if not (is_intrinsic or is_perk):
            continue
        perk = {
            "name": name,
            "description": armor_search._truncate(
                armor_search._sanitize(display.get("description") or ""), PERK_DESC_LEN
            ),
            "icon": (display.get("icon") or "").strip(),
            "intrinsic": is_intrinsic,
        }
        # 固有优先置顶；其余按出现顺序追加；最多取 MAX_PERKS 个
        if is_intrinsic:
            candidates.insert(0, perk)
        else:
            candidates.append(perk)

    return candidates[:MAX_PERKS]


def _finalize_perks(perks: list[dict[str, Any]], src_of) -> list[dict[str, Any]]:
    """给 perk 行补 icon_src（图标已在批量下载轮就绪）。"""
    for perk in perks:
        perk["icon_src"] = src_of(perk.get("icon") or "")
    return perks


def _char_label(class_type: Any) -> str:
    try:
        index = int(class_type) if class_type is not None else 3
    except (TypeError, ValueError):
        index = 3
    return {0: "泰坦", 1: "猎人", 2: "术士"}.get(index, "角色")


def parse_class_filter(text: str) -> int | None:
    """「泰坦 / 猎人 / 术士 / titan / hunter / warlock」→ 0/1/2；认不出返回 None。"""
    return CLASS_ALIASES.get((text or "").strip().lower())
