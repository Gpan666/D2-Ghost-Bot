# -*- coding: utf-8 -*-
"""机灵大哥 · /武器筛选 —— **自然语言关键词组合**筛选武器（本地 Manifest，不联网）。

    /武器筛选 榴弹 波形
    /武器筛选 主手 锻造 微冲 900
    /武器筛选 副手 白弹 爆破专家
    /武器筛选 电 重弹 腹背受敌
    /武器筛选 异域 140 手炮
    /武器筛选 退环境 霰弹 虚空
    /武器筛选 机枪 900 事不过四 沙场备战
    /武器筛选 榴弹 波形 <示例玩家>#0000    （末段是玩家名 → 只影响顶部名片）

用户输入是一串空格分隔的**口语化关键词**，每个词按下列顺序识别（命中即止）：

    数字        → RPM（精确匹配，statHash 4284893193）
    稀有度      → 异域/传说/稀有/罕见/普通（中英双写）
    武器类型    → itemTypeDisplayName（手炮/微冲/霰弹/机枪/榴弹/狙击/弓/偃月…）
    弹药槽位    → equippingBlock.equipmentSlotTypeHash（主手/副手/威能）
    弹药类型    → equippingBlock.ammoType（白弹/绿弹/紫弹）
    伤害属性    → defaultDamageType（电弧/烈日/虚空/冰影/缚丝/电）
    特殊来源    → 锻造（可锻造武器，走「深视共振萃取」图样记录）
    特性 / 来源 → 先按特性反查（PlugSet），不是特性再按收藏品来源文案模糊匹配

**语义**：不同类别之间 AND；**同类别内多个词取 OR**（「手炮 微冲」不可能有交集，
按 AND 永远是 0，那是废查询）。命中全部返回，不做计数截断（只限制画出来的条数）。

数据来源与坑（2026-09-24 真机探针定论，探针见 `_probe_wf_manifest*.py`）
--------------------------------------------------------------------
1. `DestinyRewardSourceDefinition` 在本版 Manifest 里是**空表**（0 行），
   官方文档里「sourceHashes → RewardSource」这条路**走不通**。武器的来源文案真身在
   **收藏品**：`item.collectibleHash` → `DestinyCollectibleDefinition.sourceString`
   （如「来源：“玻璃拱顶”突袭」，全库 482 种）。所以「来源」过滤走 sourceString 模糊匹配。
2. 「锻造」（可锻造）= `DestinyRecordDefinition` 里 description 含**「深视共振萃取」**
   的 175 条图样记录，其 `displayProperties.name` 就是武器名 —— 官方权威名单，
   不硬编码。⚠️ 不能把「锻造」当特性查：那会命中「锻造膛线」等特性，撒出 600+ 把。
3. 「退环境」**在当前 Manifest 里没有任何可用字段**：Bungie 已取消日落（sunset）机制，
   所有武器（含老枪「隐士」「山巅」）的 `quality.versions[0].powerCapHash` 都是
   2759499571（999990 = 无上限），与现役武器完全一致。按需求**不硬编码**，
   归入「未识别」并在卡上说明原因。
4. 「波形」不是武器类型（`itemTypeDisplayName` 只有 17 种，没有波形），
   它是**固有框架**（特性），例如「波形框架」→ 经 PlugSet 反查出 13 把波形榴弹/刀剑。同理「速射」。
5. 窄表 `item_name_index` 只有 id/name/type_display/tier/damage_type/icon，
   **没有** 槽位/弹药/RPM/来源 ⇒ 这些必须回原表。为避免每次查询都扫 600k 行，
   本插件在首次调用时用**窄表的 2208 个武器 id** 批量取原表，建一份进程内索引（后续零成本）。

不改 core / base_card.css / 其它插件：一切逻辑在本文件内自洽。
"""

from __future__ import annotations

import asyncio
import json
import sqlite3
import time
from pathlib import Path
from typing import Any

from nonebot import on_command
from nonebot.adapters.qq import Message, MessageSegment
from nonebot.adapters.qq.event import MessageEvent
from nonebot.log import logger
from nonebot.params import CommandArg

from core import (
    activity_catalog,
    config,
    gear_catalog,
    guardian_card,
    image_cache,
    img_renderer,
    manifest_db,
)
from core.bungie_api import ResourceNotFoundError
from core.bungie_oauth import BungieError
from core.player_stats import build_player_banner

wf_cmd = on_command("武器筛选", aliases={"筛选武器", "筛选"}, priority=10, block=True)

# ---------------------------------------------------------------------------
# 一、常量与关键词字典
# ---------------------------------------------------------------------------
ITEM_TYPE_WEAPON = 3
SLOT_KINETIC = 1498876634
SLOT_ENERGY = 2465295065
SLOT_POWER = 953998645
SLOT_LABELS = {SLOT_KINETIC: "主手", SLOT_ENERGY: "副手", SLOT_POWER: "威能"}
AMMO_LABELS = {1: "白弹", 2: "绿弹", 3: "紫弹"}
DAMAGE_LABELS = {1: "动能", 2: "电弧", 3: "烈日", 4: "虚空", 6: "冰影", 7: "缚丝"}

RPM_STAT_HASH = 4284893193  # DestinyStatDefinition「每分钟发射数」
PATTERN_MARK = "深视共振萃取"  # 图样记录的 description 标记（= 可锻造武器名单）
RENDER_LIMIT = 300  # 只限制**画出来**的条数（QQ 图片高度有限）；命中总数照实报
TIER_ORDER = {"异域": 0, "传说": 1, "稀有": 2, "罕见": 3, "普通": 4}

USAGE = (
    "用法：/武器筛选 关键词，空格分隔，例如\n"
    "/武器筛选 榴弹 波形\n"
    "/武器筛选 主手 锻造 微冲 900\n"
    "/武器筛选 副手 白弹 爆破专家\n"
    "/武器筛选 异域 140 手炮\n"
    "可写：类型(手炮/微冲/霰弹/机枪/榴弹/狙击/弓/偃月…) 槽位(主手/副手/威能) "
    "弹药(白弹/绿弹/紫弹) RPM(900/120/140) 稀有度(异域/传说) 属性(电弧/虚空/冰影/缚丝) "
    "来源(锻造/突袭/铁旗…) 特性(爆破专家/雪上加霜…)"
)

# 武器类型 → Manifest itemTypeDisplayName（**精确**键匹配，不做子串，避免把特性当类型）
TYPE_ALIASES: dict[str, str] = {
    "手炮": "手炮", "handcannon": "手炮", "hand_cannon": "手炮", "hc": "手炮",
    "微冲": "微型冲锋枪", "微型冲锋枪": "微型冲锋枪", "冲锋枪": "微型冲锋枪",
    "smg": "微型冲锋枪", "submachinegun": "微型冲锋枪",
    "霰弹": "霰弹枪", "霰弹枪": "霰弹枪", "喷子": "霰弹枪", "散弹": "霰弹枪",
    "散弹枪": "霰弹枪", "shotgun": "霰弹枪", "sg": "霰弹枪",
    "机枪": "机枪", "轻机枪": "机枪", "mg": "机枪", "machinegun": "机枪",
    "榴弹": "榴弹发射器", "榴弹发射器": "榴弹发射器", "gl": "榴弹发射器",
    "grenadelauncher": "榴弹发射器",
    "狙击": "狙击步枪", "狙击枪": "狙击步枪", "狙击步枪": "狙击步枪",
    "sniper": "狙击步枪", "sr": "狙击步枪",
    "弓": "战斗弓箭", "战斗弓": "战斗弓箭", "战斗弓箭": "战斗弓箭", "bow": "战斗弓箭",
    "自动步枪": "自动步枪", "自动": "自动步枪", "autorifle": "自动步枪", "ar": "自动步枪",
    "脉冲": "脉冲步枪", "脉冲步枪": "脉冲步枪", "pulserifle": "脉冲步枪",
    "融合": "融合步枪", "融合步枪": "融合步枪", "fusionrifle": "融合步枪",
    "线性": "线性融合步枪", "线性融合": "线性融合步枪", "线性融合步枪": "线性融合步枪",
    "lfr": "线性融合步枪", "linearfusionrifle": "线性融合步枪",
    "追踪": "追踪步枪", "追踪步枪": "追踪步枪", "tracerifle": "追踪步枪",
    "刀剑": "刀剑", "剑": "刀剑", "sword": "刀剑",
    "火箭": "火箭发射器", "火箭发射器": "火箭发射器", "火箭筒": "火箭发射器",
    "rpg": "火箭发射器", "rocketlauncher": "火箭发射器",
    "手枪": "手枪", "sidearm": "手枪",
    "斥候": "斥候步枪", "侦察步枪": "斥候步枪", "斥候步枪": "斥候步枪", "scoutrifle": "斥候步枪",
    "偃月": "偃月", "格林": "偃月", "glaive": "偃月",
    # 传说里的补全写法（同上，避免用户写全名时认不出）
    "脉冲枪": "脉冲步枪", "线性融合枪": "线性融合步枪", "追踪枪": "追踪步枪",
}

SLOT_ALIASES: dict[str, int] = {
    "主手": SLOT_KINETIC, "动能": SLOT_KINETIC, "动力": SLOT_KINETIC, "kinetic": SLOT_KINETIC,
    "副手": SLOT_ENERGY, "能量": SLOT_ENERGY, "energy": SLOT_ENERGY,
    "威能": SLOT_POWER, "重武器": SLOT_POWER, "重型": SLOT_POWER, "power": SLOT_POWER,
}

AMMO_ALIASES: dict[str, int] = {
    "白弹": 1, "白弹药": 1, "主武器弹药": 1, "主弹药": 1, "主武器": 1, "primary": 1,
    "绿弹": 2, "绿弹药": 2, "特殊": 2, "特殊武器": 2, "特殊弹药": 2,
    "特殊武器弹药": 2, "special": 2,
    "紫弹": 3, "紫弹药": 3, "重弹": 3, "重弹药": 3, "重型弹药": 3, "heavy": 3,
}

DAMAGE_ALIASES: dict[str, int] = {
    "电弧": 2, "电": 2, "电属性": 2, "arc": 2,
    "烈日": 3, "太阳": 3, "灼烧": 3, "阳炎": 3, "solar": 3,
    "虚空": 4, "void": 4,
    "冰影": 6, "冰": 6, "凝冰": 6, "静谧": 6, "stasis": 6,
    "缚丝": 7, "束丝": 7, "缠绕": 7, "strand": 7,
}

# 特殊来源词：真身不是「特性」也不是普通来源文案，单独处理
CRAFTABLE_ALIASES = {"锻造", "塑形", "可锻造", "图样", "已塑形", "crafted", "craftable"}
# 本版 Manifest 里**查无此数据**的关键词 → 归入「未识别」并给出原因（不硬编码、不假装筛过）
UNSUPPORTED: dict[str, str] = {
    "退环境": "Bungie 已取消日落机制，本版 Manifest 里所有武器都没有该字段（新旧武器完全一致）",
    "日落": "同上：manifest 里已无日落/退环境的任何标记",
    "sunset": "同上：manifest 里已无日落/退环境的任何标记",
}

# 来源文案优先词（先按来源文案匹配，避免「突袭」这类词被误当成同名特性）
SOURCE_HINTS = (
    "突袭", "地牢", "打击", "熔炉", "智谋", "铁旗", "试炼", "季票", "赛季",
    "至日", "英灵日", "永恒之诗", "预言", "梦魇", "玻璃拱顶", "门徒誓约",
    "国王的陨落", "救赎花园", "克洛塔", "最后一愿", "探索", "世界掉落", "活动",
    "商人", "班西", "萨瓦拉", "沙克斯", "浪客", "萨拉丁", "蛛族", "记忆水晶",
)

# ---------------------------------------------------------------------------
# 二、进程内武器索引（首次调用时建一次，之后零成本）
# ---------------------------------------------------------------------------
_index_lock = asyncio.Lock()
_index_rows: list[dict[str, Any]] | None = None
_craftable_names: set[str] = set()


def _num(value: Any) -> int:
    return int(value) & 0xFFFFFFFF if value else 0


def _build_weapon_index_sync(db_path: Path) -> tuple[list[dict[str, Any]], set[str]]:
    """扫本地 Manifest 建武器索引（同步，供 to_thread 调用）。

    只查窄表里的 2208 个武器 id（走主键），**不**全表扫 600k 行 —— 实测快一个量级。
    返回 (rows, 可锻造武器名集合)；rows 每条：
        {hash, name, type, tier, damage_type, icon, slot, ammo, rpm, source}
    """
    connection = sqlite3.connect(f"file:{db_path.as_posix()}?mode=ro", uri=True)
    try:
        base = connection.execute(
            f"SELECT id, name, type_display, tier, damage_type, icon "
            f"FROM {manifest_db.INDEX_TABLE} WHERE item_type_id = ?",
            (ITEM_TYPE_WEAPON,),
        ).fetchall()
        ids = [int(r[0]) for r in base]

        # 原表：槽位 / 弹药 / RPM / collectibleHash
        detail: dict[int, dict[str, Any]] = {}
        for start in range(0, len(ids), 400):
            chunk = ids[start : start + 400]
            placeholders = ",".join("?" * len(chunk))
            rows = connection.execute(
                f"SELECT id, json FROM DestinyInventoryItemDefinition "
                f"WHERE id IN ({placeholders})",
                chunk,
            ).fetchall()
            for item_id, blob in rows:
                try:
                    definition = json.loads(blob)
                except (TypeError, ValueError):
                    continue
                equipping = definition.get("equippingBlock") or {}
                stats = ((definition.get("stats") or {}).get("stats") or {})
                rpm_entry = stats.get(str(RPM_STAT_HASH)) or stats.get(RPM_STAT_HASH) or {}
                detail[int(item_id)] = {
                    "slot": _num(equipping.get("equipmentSlotTypeHash")),
                    "ammo": int(equipping.get("ammoType") or 0),
                    "rpm": int((rpm_entry or {}).get("value") or 0),
                    "collectible": _num(definition.get("collectibleHash")),
                }

        # 收藏品：sourceString（本版 Manifest 唯一的「来源」真身）
        collectible_ids = [d["collectible"] for d in detail.values() if d["collectible"]]
        source_by_collectible: dict[int, str] = {}
        for start in range(0, len(collectible_ids), 400):
            chunk = collectible_ids[start : start + 400]
            placeholders = ",".join("?" * len(chunk))
            rows = connection.execute(
                f"SELECT id, json_extract(json, '$.sourceString') "
                f"FROM DestinyCollectibleDefinition WHERE id IN ({placeholders})",
                chunk,
            ).fetchall()
            for cid, source in rows:
                source_by_collectible[_num(cid)] = str(source or "")

        # 可锻造武器名（图样记录）
        craftable: set[str] = set()
        for (blob,) in connection.execute(
            "SELECT json FROM DestinyRecordDefinition WHERE json LIKE ?",
            (f"%{PATTERN_MARK}%",),
        ).fetchall():
            try:
                name = ((json.loads(blob).get("displayProperties") or {}).get("name") or "").strip()
            except (TypeError, ValueError):
                continue
            if name:
                craftable.add(name)

        out: list[dict[str, Any]] = []
        for item_id, name, type_display, tier, damage_type, icon in base:
            extra = detail.get(int(item_id)) or {}
            out.append(
                {
                    "hash": _num(item_id),
                    "name": name or "",
                    "type": type_display or "武器",
                    "tier": tier or "",
                    "damage_type": damage_type,
                    "icon": icon or "",
                    "slot": extra.get("slot") or 0,
                    "ammo": extra.get("ammo") or 0,
                    "rpm": extra.get("rpm") or 0,
                    "source": source_by_collectible.get(extra.get("collectible") or 0, ""),
                }
            )
    finally:
        connection.close()

    logger.info(
        f"[武器筛选] 索引就绪 | 武器={len(out)} | 有来源文案={sum(1 for r in out if r['source'])} "
        f"| 可锻造={len(craftable)}"
    )
    return out, craftable


async def _weapon_index() -> tuple[list[dict[str, Any]], set[str]]:
    """取（或建）进程内武器索引；Manifest 不在位时抛 ManifestNotReady。"""
    global _index_rows, _craftable_names
    if _index_rows is not None:
        return _index_rows, _craftable_names
    async with _index_lock:
        if _index_rows is not None:  # 双检：等锁期间别人可能已建好
            return _index_rows, _craftable_names
        db_path = manifest_db.manifest_db_path()
        if db_path is None:
            raise manifest_db.ManifestNotReady("manifest 库不在位")
        rows, craftable = await asyncio.to_thread(_build_weapon_index_sync, db_path)
        _index_rows, _craftable_names = rows, craftable
        return rows, craftable


# ---------------------------------------------------------------------------
# 三、关键词解析
# ---------------------------------------------------------------------------
def _tokenize(text: str) -> list[str]:
    """空格切词（兼容全角空格与中英文逗号分隔）。"""
    normalized = text.replace("　", " ").replace(",", " ").replace("，", " ")
    return [t for t in (piece.strip() for piece in normalized.split()) if t]


def _split_target(raw: str) -> tuple[str, str]:
    """「榴弹 波形 名字#1234」→ (榴弹 波形, 名字#1234)。

    判据：末段含「#」且 # 后是纯数字（Bungie ID 固定形态）。武器名里几乎不会有 #。
    """
    parts = raw.rsplit(" ", 1)
    if len(parts) == 2:
        head, tail = parts[0].strip(), parts[1].strip()
        if "#" in tail and tail.rsplit("#", 1)[1].isdigit():
            return head, tail
    return raw, ""


def _classify_known(token: str) -> tuple[str, Any] | None:
    """纯字典识别（不发 IO）。返回 (类别, 值) 或 None。"""
    key = token.strip()
    low = key.lower()

    if key.isdigit():
        return ("rpm", int(key))
    tier = gear_catalog.TIER_ALIASES.get(low) or gear_catalog.TIER_ALIASES.get(key)
    if tier:
        return ("tier", tier)
    if key in TYPE_ALIASES or low in TYPE_ALIASES:
        return ("type", TYPE_ALIASES.get(key) or TYPE_ALIASES[low])
    if key in SLOT_ALIASES or low in SLOT_ALIASES:
        return ("slot", SLOT_ALIASES.get(key) or SLOT_ALIASES[low])
    if key in AMMO_ALIASES or low in AMMO_ALIASES:
        return ("ammo", AMMO_ALIASES.get(key) or AMMO_ALIASES[low])
    if key in DAMAGE_ALIASES or low in DAMAGE_ALIASES:
        return ("damage", DAMAGE_ALIASES.get(key) or DAMAGE_ALIASES[low])
    if key in CRAFTABLE_ALIASES or low in CRAFTABLE_ALIASES:
        return ("craftable", True)
    return None


async def _resolve_tokens(tokens: list[str], index: list[dict[str, Any]]) -> dict[str, Any]:
    """把词表 → 结构化筛选计划；认不出的词进 unknown（附原因）。"""
    plan: dict[str, Any] = {
        "type": [], "tier": [], "slot": [], "ammo": [], "damage": [],
        "rpm": [], "craftable": [], "sources": [], "perks": [], "unknown": [],
        "raw": [],  # [(类别, 用户原词)] 按输入顺序 —— 卡片 chip 回显原词，不做「翻译」
    }
    for token in tokens:
        known = _classify_known(token)
        if known:
            kind, value = known
            if kind == "craftable":
                plan["craftable"].append(token)  # 保留原词，卡片上按用户写法回显
            else:
                plan[kind].append(value)
            plan["raw"].append((kind, token))
            continue
        if token in UNSUPPORTED or token.lower() in UNSUPPORTED:
            plan["unknown"].append((token, UNSUPPORTED.get(token) or UNSUPPORTED[token.lower()]))
            plan["raw"].append(("unknown", token))
            continue
        # 来源文案优先（「突袭」这类词不该被同名特性抢走）
        if token in SOURCE_HINTS:
            plan["sources"].append(token)
            plan["raw"].append(("source", token))
            continue
        # 特性反查（PlugSet 反向索引）
        perks = await gear_catalog.find_perks(token)
        if perks:
            hashes = [manifest_db.to_unsigned_hash(p.get("hash") or 0) for p in perks]
            plan["perks"].append((token, set(await _perk_weapon_hashes(hashes))))
            plan["raw"].append(("perk", token))
            continue
        # 兜底：当来源文案处理（有命中才算数，否则进未识别）
        if any(token in (row.get("source") or "") for row in index):
            plan["sources"].append(token)
            plan["raw"].append(("source", token))
        else:
            reason = "不是已知的类型/槽位/弹药/RPM/稀有度/属性，也不是任何特性、来源或武器名"
            plan["unknown"].append((token, reason))
            plan["raw"].append(("unknown", token))
    return plan


async def _perk_weapon_hashes(plug_hashes: list[int]) -> list[int]:
    """特性 → 武器 hash 集合（复用 core 的 PlugSet 反向索引）。"""
    rows = await gear_catalog.weapons_with_perk(plug_hashes)
    return [manifest_db.to_unsigned_hash(r.get("hash") or 0) for r in rows]


# ---------------------------------------------------------------------------
# 四、筛选
# ---------------------------------------------------------------------------
def _matches(row: dict[str, Any], plan: dict[str, Any], perk_sets: list[set[int]]) -> bool:
    """类别之间 AND；同类别多值 OR。"""
    if plan["type"] and row["type"] not in plan["type"]:
        return False
    if plan["tier"] and row["tier"] not in plan["tier"]:
        return False
    if plan["slot"] and row["slot"] not in plan["slot"]:
        return False
    if plan["ammo"] and row["ammo"] not in plan["ammo"]:
        return False
    if plan["damage"] and row["damage_type"] not in plan["damage"]:
        return False
    if plan["rpm"] and row["rpm"] not in plan["rpm"]:
        return False
    if plan["craftable"] and row["name"] not in _craftable_names:
        return False
    if plan["sources"]:
        source = row.get("source") or ""
        if not any(word in source for word in plan["sources"]):
            return False
    if perk_sets and not all(row["hash"] in hs for hs in perk_sets):
        return False
    return True


def _dedupe_sort(rows: list[dict[str, Any]]) -> list[dict[str, Any]]:
    """同名同类型只留一条（A499 后同一把枪在库里有多份定义），再按稀有度→类型→名排序。"""
    seen: set[tuple[str, str]] = set()
    out: list[dict[str, Any]] = []
    for row in rows:
        key = (row["name"], row["type"])
        if key in seen:
            continue
        seen.add(key)
        out.append(row)
    out.sort(key=lambda r: (TIER_ORDER.get(r["tier"] or "", 9), r["type"], r["name"]))
    return out


def _condition_chips(plan: dict[str, Any], tokens: list[str]) -> list[str]:
    """把解析结果翻成 chips：**按输入顺序回显用户原词**，只补一个类别前缀。

    不把「重弹」显示成「紫弹」—— 用户会以为自己打错了字。类别前缀用来表明
    「我按什么理解的」（比如「突袭」被判成了「来源」而不是同名特性）。
    """
    prefix = {
        "tier": "稀有度", "type": "类型", "slot": "槽位",
        "ammo": "弹药", "damage": "属性", "rpm": "RPM",
    }
    chips: list[str] = []
    for kind, token in plan.get("raw") or []:
        if kind in prefix:
            chips.append(f"{prefix[kind]} {token}")
        elif kind == "craftable":
            chips.append(f"可锻造（{token}）")
        elif kind == "source":
            chips.append(f"来源 {token}")
        elif kind == "perk":
            chips.append(f"特性 {token}")
        else:
            chips.append(f"未识别 {token}")
    return chips or tokens


def _has_valid_condition(plan: dict[str, Any]) -> bool:
    return any(
        (
            plan["type"], plan["tier"], plan["slot"], plan["ammo"], plan["damage"],
            plan["rpm"], plan["craftable"], plan["sources"], plan["perks"],
        )
    )


# ---------------------------------------------------------------------------
# 五、指令入口
# ---------------------------------------------------------------------------
@wf_cmd.handle()
async def handle_weapon_filter(event: MessageEvent, arg: Message = CommandArg()) -> None:
    raw = str(arg).strip()
    if not raw:
        await wf_cmd.finish(Message(USAGE))
        return
    if not manifest_db.manifest_ready():
        await wf_cmd.finish(Message("本地武器库还没就绪（首次启动正在后台下载 Manifest），稍后再试。"))
        return

    expression, target_arg = _split_target(raw)
    tokens = _tokenize(expression)

    started = time.perf_counter()
    try:
        index, _craftable = await _weapon_index()
        plan = await _resolve_tokens(tokens, index)
        banner = await _safe_banner(event.get_user_id(), target_arg)
    except manifest_db.ManifestNotReady:
        await wf_cmd.finish(Message("本地武器库还没就绪，稍后再试。"))
        return
    except ResourceNotFoundError as exc:
        logger.warning(f"[武器筛选] Bungie 资源不存在 | {exc}")
        await wf_cmd.finish(Message("Bungie 上找不到这个档案。"))
        return
    except BungieError as exc:
        logger.warning(f"[武器筛选] 目标解析失败 | {exc}")
        await wf_cmd.finish(Message(f"查询失败：{exc}"))
        return
    except Exception as exc:  # noqa: BLE001 - 任何异常都不能让指令静默
        logger.exception(f"[武器筛选] 组装异常 | {type(exc).__name__}: {exc}")
        await wf_cmd.finish(Message("查询出错了，稍后再试试。"))
        return

    if not _has_valid_condition(plan):
        if plan["unknown"]:
            reasons = "；".join(f"{w}（{r}）" for w, r in plan["unknown"])
            await wf_cmd.finish(Message(f"没有识别到有效条件：\n{reasons}\n\n{USAGE}"))
        else:
            await wf_cmd.finish(Message(USAGE))
        return

    perk_sets = [hs for _w, hs in plan["perks"]]
    hits = _dedupe_sort([r for r in index if _matches(r, plan, perk_sets)])
    elapsed = time.perf_counter() - started
    logger.info(
        f"[武器筛选] 命中 {len(hits)} 把 | 词={'/'.join(tokens)} | "
        f"未识别={[w for w, _ in plan['unknown']]} | 耗时={elapsed:.2f}s"
    )

    if not hits:
        reasons = "；".join(f"{w}（{r}）" for w, r in plan["unknown"])
        extra = f"\n另外：{reasons}" if reasons else ""
        await wf_cmd.finish(Message(f"没有符合这些条件的武器，换个词试试。{extra}"))
        return

    data = await _build_card_data(plan, tokens, hits, banner, elapsed)
    fallback = str(data.get("text_fallback") or "筛选结果异常")
    try:
        png: bytes = await img_renderer.render_template(
            "weapon_filter_card.html",
            _trim(data),
            width=config.IMG_RENDER_WIDTH,
            timeout=config.IMG_RENDER_TIMEOUT,
        )
    except img_renderer.RenderError as exc:
        logger.error(f"[武器筛选] 卡片渲染失败，回退纯文本 | {exc}")
        await wf_cmd.finish(Message(fallback[:900]))
        return

    await wf_cmd.finish(Message([MessageSegment.file_image(png, "weapon_filter_card.png")]))


async def _safe_banner(qq_id: str, target_arg: str) -> dict[str, Any]:
    """顶部名片：拿不到就退回空名片 —— 装饰性数据绝不能挡住筛选结果。

    带玩家名时按常规解析（查不到会抛 ResourceNotFoundError，交给上层提示）；
    不带名字时若未绑定，也**不报错**，只是名片留空（这条指令本身不依赖玩家）。
    """
    try:
        target = await activity_catalog.resolve_card_target(
            target_arg, qq_id, "weapon_filter", "武器筛选"
        )
        if target.get("data_pending"):
            # 档案还在建 ⇒ 不出数据图（建档卡片 /「正在建档，请稍等」已由 resolve_card_target 发出）
            if not target.get("building_card_sent") and not target.get("progress_replied"):
                await wf_cmd.send(Message(guardian_card.pending_hint_text(target["display_name"])))
            return

    except BungieError:
        if target_arg:
            raise
        logger.info("[武器筛选] 未绑定且未指定玩家，顶部名片留空（不影响筛选）")
        return {}
    try:
        return await build_player_banner(
            target["membership_type"],
            target["membership_id"],
            target["display_name"],
            target["access_token"],
        )
    except Exception as exc:  # noqa: BLE001
        logger.warning(f"[武器筛选] 名片取数失败，留空 | {type(exc).__name__}: {exc}")
        return {}


async def _build_card_data(
    plan: dict[str, Any],
    tokens: list[str],
    hits: list[dict[str, Any]],
    banner: dict[str, Any],
    elapsed: float,
) -> dict[str, Any]:
    """组装模板数据（名片 + 条件 chips + 物品格子）。"""
    visible = [dict(r) for r in hits[:RENDER_LIMIT]]
    await _attach_icons(visible)

    unknown = [w for w, _ in plan["unknown"]]
    hints = [
        f"未识别：{'、'.join(unknown)}" + (f"（{plan['unknown'][0][1]}）" if plan["unknown"] else "")
    ] if unknown else []
    truncated = len(hits) > len(visible)

    return {
        "title": banner.get("name") or "武器库",
        "banner_emblem_src": banner.get("banner_emblem_src") or "",
        "player_meta": banner.get("player_meta") or {},
        "subtitle": "本地武器库 · 关键词筛选",
        "chips": [f"命中 {len(hits)} 件", f"耗时 {elapsed:.1f}s"],
        "query": " ".join(tokens),
        "conditions": _condition_chips(plan, tokens),
        "hints": hints,
        "weapons": visible,
        "total": len(hits),
        "truncated": truncated,
        "footer_left": "机灵大哥 · 数据来自本地 Manifest",
        "footer_right": "FILTER · weapons",
        "text_fallback": (
            (("；".join(hints) + "\n") if hints else "")
            + f"命中 {len(hits)} 把："
            + "、".join(f"{w['name']}（{w['tier']}{w['type']}）" for w in hits[:30])
        ),
    }


async def _attach_icons(rows: list[dict[str, Any]]) -> None:
    """批量落地武器图标（file:// URL）。**不走首字兜底**：拿不到就留空，模板不画占位。"""
    wanted = [r.get("icon") for r in rows if r.get("icon")]
    mapping = await image_cache.ensure_many(wanted, image_cache.KIND_ICONS) if wanted else {}
    for row in rows:
        local = mapping.get(row.get("icon") or "")
        row["icon_src"] = Path(local).as_uri() if local else ""
        row.pop("icon", None)


def _trim(data: dict[str, Any]) -> dict[str, Any]:
    """渲染入口兜底：缺字段补空值，避免 StrictUndefined 把卡打死。"""
    for key, default in (
        ("title", ""), ("banner_emblem_src", ""), ("player_meta", {}), ("subtitle", ""),
        ("query", ""), ("chips", []), ("conditions", []), ("hints", []),
        ("weapons", []), ("total", 0), ("truncated", False),
        ("footer_left", ""), ("footer_right", ""), ("text_fallback", ""),
    ):
        data.setdefault(key, default)
    return data
