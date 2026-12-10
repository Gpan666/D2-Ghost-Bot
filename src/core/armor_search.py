# -*- coding: utf-8 -*-
"""机灵大哥 · /护甲 —— 按名称查**游戏内护甲定义**（本地 Manifest，零联网查 NPC 数据）。

与 /武器 同源同风：数据全部来自 ``DestinyInventoryItemDefinition``，不请求 Bungie API，
因此响应快、不消耗配额，结果对所有人一致。

数据源
------
    DestinyInventoryItemDefinition       物品本体（名称/图标/截图/稀有度/职业/socket）
    DestinyStatDefinition                六维中文名 + 官方图标（**不硬编码**标签）
    DestinyStatGroupDefinition           六维的展示顺序（游戏内就是这套顺序）
    DestinyPlugSetDefinition             （未使用，预留给随机 perk）
    DestinySandboxPerkDefinition         异域特性 / 套装效果的文案来源
    DestinyEquipableItemSetDefinition    传说护甲的套装（setItems / setPerks）

★ 2026-09-24 实测确认的两件事（推翻旧印象）：
    1) 六维的 **DestinyStatDefinition.displayProperties.name** 现在叫
       武器 / 生命值 / 职业 / 手雷 / 超能 / 近战（Bungie 在 Frontiers 之后改过），
       而且**每个都有官方图标** —— 所以标签一律从 Manifest 取，不再写死在代码里。
    2) 套装表的字段是 **setItems（物品 hash 数组）** 与 **setPerks（
       [{requiredSetCount, sandboxPerkHash}]）**，物品定义侧**没有**反向字段，
       只能扫套装表建反向索引（全表 56 行，一次性缓存即可）。

匹配规则（与 /武器 一致，用户 2026-09-24 指定）：
    ① 精确同名 → 直接返回；
    ② ≥4 个字 → 子串模糊（Sort：名称短优先 → 字典序）；
    ③ 类型名兜底（如「胸甲」「头盔」）；
    ④ 都没有 → 返回**候选建议**（用关键词的尾串再搜一次），交给插件层提示用户。
"""

from __future__ import annotations

import time
from pathlib import Path
from typing import Any

from nonebot.log import logger

from core import image_cache, manifest_db

# DestinyItemType.Armor = 2
ITEM_TYPE_ARMOR = 2

MAX_RESULTS = 6
MAX_CARDS = 3
FUZZY_MIN_LEN = 4  # 用户指定：4 字以上才允许模糊
FUZZY_SCAN_LIMIT = 50
MAX_DESC_LEN = 260  # 异域特性描述较长，给足空间

# classType → 中文（0=泰坦，不要用 `or 3`，0 是合法值 —— falsy 陷阱）
CLASS_LABELS = {0: "泰坦", 1: "猎人", 2: "术士", 3: "通用"}

RARITY_COLORS: dict[str, str] = {
    "异域": "#ceae33",
    "传说": "#a17fd6",
    "稀有": "#5076a3",
    "罕见": "#4a8f3c",
    "普通": "#c8cfd8",
}

# 护甲六维 statHash（顺序 = 兜底顺序；**标签从 DestinyStatDefinition 取**）
ARMOR_STAT_HASHES: tuple[int, ...] = (
    2996146975,  # 武器
    392767087,   # 生命值
    1943323491,  # 职业
    1735777505,  # 手雷
    144602215,   # 超能
    4244567218,  # 近战
)

SET_TABLE = "DestinyEquipableItemSetDefinition"
SANDBOX_PERK_TABLE = "DestinySandboxPerkDefinition"

# 弃用 / 占位类 plug 名与类型名，一律不展示
_NOISE_TYPE_NAMES = {
    "弃用的特性",
    "恢复默认",
    "空模组插槽",
    "空插件插槽",
    "升级护甲",
    "升级武器",
    "默认着色器",
    "默认皮肤",
}
_NOISE_NAMES = {"空模组插槽", "默认着色器", "默认皮肤", "升级护甲"}

# 套装反向索引缓存（全表只有 56 行，进程内算一次就够）
_SET_INDEX_CACHE: dict[int, dict[str, Any]] | None = None

_SANITIZE_MAP = {0xE070: "反屏障"}


def _u(value: Any) -> int:
    """hash 统一回绕成 uint32（Bungie 的 hash 常以负数形式存进 JSON）。"""
    return manifest_db.to_unsigned_hash(value)


def _sanitize(text: str) -> str:
    """去掉 Manifest 文本里的私有区「内嵌图标」码位（保留有效信息）。

    私有区字符=游戏客户端内嵌的小图标，渲染出来就是一个 □。少数已登记的
    勇士克制码位（U+E070=反屏障）补成文字；未登记的直接删掉 —— 宁可少一个图标，
    也不凭空编游戏里没有的词。
    """
    if not text:
        return ""
    pieces: list[str] = []
    for char in text:
        if 0xE000 <= ord(char) <= 0xF8FF:
            term = _SANITIZE_MAP.get(ord(char))
            if term:
                pieces.append(f"[{term}]")
            continue
        pieces.append(char)
    return " ".join("".join(pieces).split())


def _truncate(text: str, limit: int) -> str:
    clean = " ".join((text or "").split())
    return clean if len(clean) <= limit else clean[: limit - 1] + "…"


def class_label(definition: dict[str, Any]) -> str:
    """护甲所属职业（取不到按通用）。classType 也可能是 None。"""
    raw = definition.get("classType")
    try:
        index = int(raw) if raw is not None else 3
    except (TypeError, ValueError):
        index = 3
    return CLASS_LABELS.get(index, "通用")


def slot_label(definition: dict[str, Any]) -> str:
    """按物品定义的 bucketTypeHash 给槽位名（dbBucketHash 不可靠，仓库尤其如此）。"""
    bucket = _u((definition.get("inventory") or {}).get("bucketTypeHash"))
    return {
        3448274439: "头盔",
        3551918588: "臂铠",
        14239492: "胸甲",
        20886954: "腿甲",
        1585787867: "职业物品",
    }.get(bucket, "")


# ---------------------------------------------------------------------------
# 一、搜索
# ---------------------------------------------------------------------------
def _sort_key(definition: dict[str, Any]) -> tuple[int, str]:
    name = (definition.get("displayProperties") or {}).get("name") or ""
    return (len(name), name)


def _six_score(definition: dict[str, Any]) -> tuple[int, int]:
    """这条定义里六维数据的「丰富度」：(命中个数, 总和)。

    为什么需要它：Manifest 里**同一件护甲常有 2~3 条同名定义**（实测 星火协议 有
    3 条：hash 2782999717 带 生命值10/职业10、2082483156 带 生命值1/职业2、
    599049453 完全不带六维且它是唯一有 collectibleHash 的那条）。三条 hist 都是
    真数据，但只有带六维的那两条能把「基础属性」这一节填出来 —— 所以选 richest，
    而不是沿用「hash 最小」那条（实测会选中全 0 的那条，卡片只能显示 6 个 0）。
    """
    stats = (definition.get("stats") or {}).get("stats") or {}
    count = total = 0
    for raw_hash, entry in stats.items():
        if _u(raw_hash) not in set(ARMOR_STAT_HASHES):
            continue
        count += 1
        total += int((entry or {}).get("value") or 0)
    return count, total


def dedupe(items: list[dict]) -> list[dict]:
    """同名同稀有度同职业的重复定义只留「信息最全」的那条。

    排序依据（依次比较，大的胜出）：
        ① 有六维数据 ⇒ 比没有的强（否则银行卡会显示六个 0）；
        ② 六维覆盖个数多的强；
        ③ 六维总和高（基础属性更接近玩家实际看到的那条）；
        ④ index 大的（Manifest 表里的 newer 行）；
        ⑤ hash 小的兜底（完全同分时保持稳定）。
    """
    best: dict[tuple, dict] = {}
    for item in items:
        key = (
            ((item.get("displayProperties") or {}).get("name") or "").strip(),
            (item.get("inventory") or {}).get("tierTypeName") or "",
            item.get("classType"),
        )
        existing = best.get(key)
        if existing is None:
            best[key] = item
            continue

        def rank(definition: dict[str, Any]) -> tuple:
            count, total = _six_score(definition)
            return (
                bool(count),
                count,
                total,
                int(definition.get("index") or 0),
                -_u(definition.get("hash")),
            )

        if rank(item) > rank(existing):
            best[key] = item
    deduped = list(best.values())
    if len(deduped) != len(items):
        logger.info(f"[armor] 同名定义合并 | {len(items)} -> {len(deduped)}")
    return deduped


async def search_armor(keyword: str) -> list[dict]:
    """名称 → 护甲定义列表（可能多条）。①②③ 三级匹配，全部为空返回 []。"""
    keyword = (keyword or "").strip()
    if not keyword:
        return []

    items = dedupe(
        await manifest_db.get_item_by_name(
            keyword, limit=MAX_RESULTS, item_type=ITEM_TYPE_ARMOR, exact=True
        )
    )
    if items:
        return items

    if len(keyword) >= FUZZY_MIN_LEN:
        fuzzy = dedupe(
            await manifest_db.get_item_by_name(
                keyword, limit=FUZZY_SCAN_LIMIT, item_type=ITEM_TYPE_ARMOR, exact=False
            )
        )
        if fuzzy:
            fuzzy.sort(key=_sort_key)
            return fuzzy

    # ③ 类型名兜底：用户输入「胸甲」「图腾头盔」这类不带物品名的词
    by_type = dedupe(
        await manifest_db.get_items_by_type_name(
            keyword, limit=MAX_RESULTS, item_type=ITEM_TYPE_ARMOR
        )
    )
    return by_type


async def suggest_armor(keyword: str, limit: int = 5) -> list[dict]:
    """空结果时的**候选建议**：用关键词的尾串（最后 2 个字）再搜一次。

    为什么需要它：用户说的名字常常和 Manifest 里的本地化名不一致
    （实测「凤凰协议」并不存在，Manifest 里叫「星火协议」），直接回「没找到」会把人
    卡死。这里只做**提示**，不擅自替用户选一张卡 —— 展示哪一版必须由用户说了算。
    """
    keyword = (keyword or "").strip()
    if len(keyword) < 3:
        return []
    tail = keyword[-2:]
    if len(tail) < 2:
        return []
    candidates = dedupe(
        await manifest_db.get_item_by_name(
            tail, limit=limit * 3, item_type=ITEM_TYPE_ARMOR, exact=False
        )
    )
    if not candidates:
        return []
    candidates.sort(key=_sort_key)
    return candidates[:limit]


# ---------------------------------------------------------------------------
# 二、卡片数据
# ---------------------------------------------------------------------------
async def _armor_stats(definition: dict[str, Any]) -> list[dict[str, Any]]:
    """六维：数值 + 官方图标 + 官方中文名，顺序取自 statGroup.scaledStats。"""
    known = set(ARMOR_STAT_HASHES)
    values: dict[int, int] = {}

    block = definition.get("stats") or {}
    for raw_hash, entry in (block.get("stats") or {}).items():
        stat_hash = _u(raw_hash)
        if stat_hash in known:
            values[stat_hash] = int((entry or {}).get("value") or 0)
    # investmentStats 是另一种写法（部分老装备只在这里有值）
    for entry in definition.get("investmentStats") or []:
        stat_hash = _u((entry or {}).get("statTypeHash"))
        if stat_hash in known and not values.get(stat_hash):
            values[stat_hash] = int((entry or {}).get("value") or 0)

    # 展示顺序：优先 statGroup.scaledStats（游戏内权威顺序）
    ordered: list[int] = []
    group_hash = (definition.get("stats") or {}).get("statGroupHash")
    if group_hash:
        groups = await manifest_db.get_definitions(
            manifest_db.STAT_GROUP_TABLE, [_u(group_hash)]
        )
        group = groups.get(_u(group_hash)) or {}
        for entry in group.get("scaledStats") or []:
            stat_hash = _u((entry or {}).get("statHash"))
            if stat_hash in known:
                ordered.append(stat_hash)
    ordered += [h for h in ARMOR_STAT_HASHES if h not in ordered]

    stat_defs = await manifest_db.get_definitions(
        manifest_db.STAT_TABLE, [h for h in ARMOR_STAT_HASHES]
    )
    icon_paths: dict[int, str] = {
        h: (((stat_defs.get(h) or {}).get("displayProperties") or {}).get("icon") or "").strip()
        for h in ARMOR_STAT_HASHES
    }
    wanted = {p for p in icon_paths.values() if p}
    local_map = (
        await image_cache.ensure_many(sorted(wanted), image_cache.KIND_ICONS)
        if wanted
        else {}
    )

    rows: list[dict[str, Any]] = []
    for stat_hash in ordered:
        stat_def = stat_defs.get(stat_hash) or {}
        name = _sanitize((stat_def.get("displayProperties") or {}).get("name") or "")
        if not name:
            continue
        path = icon_paths.get(stat_hash) or ""
        local = local_map.get(path) if path else None
        rows.append(
            {
                "name": name,
                "value": values.get(stat_hash, 0),
                "icon_src": Path(local).as_uri() if local else "",
            }
        )
    return rows


async def _set_index() -> dict[int, dict[str, Any]]:
    """物品 hash → 套装定义（反向索引）。套装表很小，全表扫一次即可。"""
    global _SET_INDEX_CACHE
    if _SET_INDEX_CACHE is not None:
        return _SET_INDEX_CACHE

    index: dict[int, dict[str, Any]] = {}
    try:
        from core.manifest_db import get_manifest_db

        import json as _json

        async with get_manifest_db() as conn:
            cursor = await conn.execute(f"SELECT id, json FROM {SET_TABLE}")
            rows = await cursor.fetchall()
        for rid, blob in rows:
            try:
                definition = _json.loads(blob)
            except (TypeError, ValueError):
                continue
            for item_hash in definition.get("setItems") or []:
                if isinstance(item_hash, int):
                    index.setdefault(_u(item_hash), definition)
    except Exception as exc:  # noqa: BLE001 - 套装信息是加分项，失败只降级
        logger.warning(f"[armor] 套装索引构建失败（套装效果不展示）| {exc}")
    _SET_INDEX_CACHE = index
    logger.info(f"[armor] 套装反向索引就绪 | {len(index)} 件护甲归属套装")
    return index


async def _perk_rows(
    sandbox_perks: dict[int, dict],
    entries: list[dict[str, Any]],
) -> list[dict[str, Any]]:
    """把 [{requiredSetCount, sandboxPerkHash}] 渲染成 [{label, name, description}]。

    ⚠️ DestinySandboxPerkDefinition **没有图标**（displayProperties 里只有文案），
    所以这里不塞 icon_src —— 模板侧按纯文字排版，不留空图。
    """
    rows: list[dict[str, Any]] = []
    for entry in entries:
        perk = sandbox_perks.get(_u((entry or {}).get("sandboxPerkHash"))) or {}
        display = perk.get("displayProperties") or {}
        name = _sanitize(display.get("name") or "")
        if not name:
            continue
        rows.append(
            {
                "count": int((entry or {}).get("requiredSetCount") or 0),
                "label": f"{entry.get('requiredSetCount')} 件套",
                "name": name,
                "description": _truncate(
                    _sanitize(display.get("description") or ""), MAX_DESC_LEN
                ),
            }
        )
    rows.sort(key=lambda r: r["count"])
    return rows


async def _set_info(definition: dict[str, Any]) -> dict[str, Any] | None:
    """传说护甲的套装：名称 + 分段效果（2 件套 / 4 件套）。没有套装返回 None。"""
    index = await _set_index()
    if not index:
        return None
    set_def = index.get(_u(definition.get("hash")))
    if not set_def:
        return None
    perks = set_def.get("setPerks") or []
    if not perks:
        return None
    sandbox_perks = await manifest_db.get_definitions(
        SANDBOX_PERK_TABLE, [_u(p.get("sandboxPerkHash")) for p in perks]
    )
    return {
        "name": _sanitize((set_def.get("displayProperties") or {}).get("name") or "套装"),
        "perks": await _perk_rows(sandbox_perks, perks),
    }


async def exotic_perk(definition: dict[str, Any]) -> dict[str, Any] | None:
    """异域护甲的特性：优先取 intrinsic socket 的 plug（名字 + 描述 + 图标）。

    ⚠️ 实测（2026-09-24，封印阿罕卡拉护手）：
      socket[0].singleInitialItemHash 指向的 plug 的 plugCategoryIdentifier 是
      ``intrinsics``、itemTypeDisplayName 是 ``固有``，名字/描述就是游戏里那条
      异域特性。同一个物品里还有一堆 ``弃用的特性`` plug（动量转移等），
      必须按类型名过滤掉。
    老世代异域的衣服到 Shipyard 之前没有 socket 特性 ⇒ 退回 destinyItem.perks
    → DestinySandboxPerkDefinition。
    """
    entries = (definition.get("sockets") or {}).get("socketEntries") or []
    initial_hashes = [_u(e.get("singleInitialItemHash")) for e in entries]
    initial_hashes = [h for h in initial_hashes if h]
    plug_defs = (
        await manifest_db.get_definitions(manifest_db.ITEM_TABLE, initial_hashes)
        if initial_hashes
        else {}
    )

    for entry in entries:
        plug = plug_defs.get(_u(entry.get("singleInitialItemHash"))) or {}
        type_disp = (plug.get("itemTypeDisplayName") or "").strip()
        category = str((plug.get("plug") or {}).get("plugCategoryIdentifier") or "")
        display = plug.get("displayProperties") or {}
        name = _sanitize(display.get("name") or "")
        if not name or type_disp in _NOISE_TYPE_NAMES or name in _NOISE_NAMES:
            continue
        if not (category.startswith("intrinsics") or type_disp in {"固有", "特性"}):
            continue
        icon = (display.get("icon") or "").strip()
        return {
            "name": name,
            "description": _truncate(
                _sanitize(display.get("description") or ""), MAX_DESC_LEN
            ),
            "icon": icon,
            "icon_src": "",
        }

    # 兜底：物品自带的 perks → DestinySandboxPerkDefinition
    perk_hashes = [_u(p.get("perkHash")) for p in (definition.get("perks") or [])]
    perk_hashes = [h for h in perk_hashes if h]
    if perk_hashes:
        sandbox = await manifest_db.get_definitions(SANDBOX_PERK_TABLE, perk_hashes)
        for h in perk_hashes:
            perk = sandbox.get(h) or {}
            display = perk.get("displayProperties") or {}
            name = _sanitize(display.get("name") or "")
            if not name:
                continue
            return {
                "name": name,
                "description": _truncate(
                    _sanitize(display.get("description") or ""), MAX_DESC_LEN
                ),
                "icon": "",
                "icon_src": "",
            }
    return None


async def build_armor_card_data(
    definition: dict[str, Any], viewer: str = "", keyword: str = ""
) -> dict[str, Any]:
    """一条护甲定义 → armor_card.html 需要的全部变量（含图标本地化）。"""
    started = time.perf_counter()
    display = definition.get("displayProperties") or {}
    inventory = definition.get("inventory") or {}

    name = _sanitize(display.get("name") or "") or "（无名）"
    rarity = str(inventory.get("tierTypeName") or "").strip()
    type_label = str(definition.get("itemTypeDisplayName") or "").strip()
    is_exotic = rarity == "异域"

    icon_local = await image_cache.ensure_icon((display.get("icon") or "").strip())
    shot_local = await image_cache.ensure_screenshot(
        str(definition.get("screenshot") or "").strip()
    )

    stats = await _armor_stats(definition)
    perk = await exotic_perk(definition) if is_exotic else None
    set_info = None if is_exotic else (await _set_info(definition))

    # 异域特性图标：走/_local 一次下好，缺失不影响出图
    if perk and perk.get("icon"):
        local = await image_cache.ensure_icon(perk["icon"])
        perk["icon_src"] = Path(local).as_uri() if local else ""

    # chips：稀有度 / 类型 / 职业 + hash（槽位与类型名重复，不重复展示）
    chips = [c for c in (rarity, type_label, class_label(definition)) if c]
    chips.append(f"hash {_u(definition.get('hash'))}")

    elapsed = time.perf_counter() - started
    logger.info(
        f"[护甲] 卡片数据就绪 | {name} | 稀有度={rarity} 职业={class_label(definition)} "
        f"| 截图={'有' if shot_local else '无'} 六维={len(stats)} "
        f"异域特性={'有' if perk else '无'} 套装={'有' if set_info else '无'} "
        f"| 耗时={elapsed:.1f}s"
    )

    fallback_bits = [f"【{name}】{rarity}{type_label} · {class_label(definition)}"]
    if stats:
        fallback_bits.append("六维：" + " ".join(f"{s['name']}{s['value']}" for s in stats))
    if perk:
        fallback_bits.append(f"异域特性：{perk['name']} —— {perk['description']}")
    if set_info:
        fallback_bits.append("套装：" + set_info["name"])
        for row in set_info["perks"]:
            fallback_bits.append(f"{row['label']}：{row['name']} —— {row['description']}")

    return {
        "name": name,
        "rarity": rarity,
        "rarity_color": RARITY_COLORS.get(rarity, "#8a94a6"),
        "type_label": type_label,
        "class_label": class_label(definition),
        "keywords": keyword,
        "icon_src": Path(icon_local).as_uri() if icon_local else "",
        "screenshot_src": Path(shot_local).as_uri() if shot_local else "",
        "stats": stats,
        "perk": perk,
        "set_info": set_info,
        "chips": chips,
        "viewer": viewer,
        "elapsed": f"{elapsed:.1f}s",
        "text_fallback": "\n".join(fallback_bits),
        "footer_left": "护甲查询 · ARMOR",
        "footer_right": f"数据来源 本地 Manifest · {time.strftime('%Y-%m-%d %H:%M')}",
    }
