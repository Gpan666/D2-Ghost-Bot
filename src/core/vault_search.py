# -*- coding: utf-8 -*-
"""机灵大哥 · /仓库搜索 —— 在「仓库 + 三角色」里按名字搜物品。

数据源（Bungie Profile 组件，一次请求）：
    102 档案背包（＝仓库）  200 角色  201 角色背包  205 角色装备
    300 物品实例（光等）    304 物品属性（护甲六维）  305 物品插槽（perk）

版式（用户 2026-09-24 参考图定稿）：
  · 顶部 = **居中 480px 的游戏内守护者名片**（复用 .banner-id 三行结构，新修饰类放大居中，
    不碰 9 张玩家卡左对齐的终态）；
  · 物品行 = 游戏内**检视界面**那种布局：每个插槽一列，列内选项竖向堆叠成
    **金环圆形图标** —— 已装备亮金环、备选暗环；图谱(frame)/装饰为方形。
  · 护甲行 = 图标 + 六维（DestinyStatDefinition 官方图标 + 数值）。
"""

from __future__ import annotations

import time
from pathlib import Path
from typing import Any

from nonebot.log import logger

from core import image_cache, manifest_db
from core.player_stats import build_player_banner
from core.weekly_stats import (
    ARMOR_STAT_HASHES,
    BUCKET_CLASS,
    BUCKET_CHEST,
    BUCKET_ENERGY,
    BUCKET_GAUNTLETS,
    BUCKET_HELMET,
    BUCKET_KINETIC,
    BUCKET_LEGS,
    BUCKET_POWER,
    _class_label,
    _MOD_NOISE_NAMES,
    _rarity_of,
    get_profile_item_components,
)

# 仓库（档案背包）bucketHash —— Bungie 全游戏稳定值
VAULT_BUCKET = 138197802
# 一次拉齐：仓库 + 角色 + 装备 + 实例 + 属性 + 插槽
COMPONENTS = "102,200,201,205,300,304,305"

WEAPON_BUCKETS = {BUCKET_KINETIC, BUCKET_ENERGY, BUCKET_POWER}
ARMOR_BUCKETS = {BUCKET_HELMET, BUCKET_GAUNTLETS, BUCKET_CHEST, BUCKET_LEGS, BUCKET_CLASS}

# 最多展示多少件（按匹配优先级截断，剩余数量写进副标题）
MAX_ITEMS = 12

# 稀有度 → 图标底色（游戏内同款：异域金 / 传奇紫 / 稀有蓝 / 普通灰）
RARITY_COLORS: dict[str, str] = {
    "异域": "#c8a72e",
    "传奇": "#4a2d63",
    "稀有": "#4a6f9c",
    "精制": "#7a6a3a",
    "普通": "#5a5f6a",
}
_DEFAULT_RARITY_COLOR = "#5a5f6a"


def _u(h: Any) -> int:
    """Bungie 哈希是**有符号**存进 JSON 的，必须回绕成 32 位无符号再当字典键。"""
    try:
        return int(h) & 0xFFFFFFFF
    except (TypeError, ValueError):
        return 0


def _match_tier(name: str, query: str) -> int:
    """匹配优先级：2=精确同名 1=包含 0=不匹配。"""
    n = (name or "").strip().lower()
    q = (query or "").strip().lower()
    if not n or not q:
        return 0
    if n == q:
        return 2
    return 1 if (q in n or n in q) else 0


# 固定属性（静态插槽）分类关键词：瞄具 / 枪管 / 弹匣 / 电池 / 刀剑格 / 弹药
# ⚠️ 用**词根**不要用全词：真实分类名是复数（batteries / magazines / scopes / guards）
_ATTR_KEYS = ("scope", "barrel", "magazine", "batter", "guard", "ammo_perk")
# 特性（可随机成长）分类关键词：特性池 / 始源特性 / 异域催化
# （大师杰作单独一档 masterwork —— 一个槽里挂着多条属性轨道，只画已装备那一枚）
_PERK_KEYS = ("origins", "frames", "catalyst")


def _plug_role(plug: dict[str, Any], name: str) -> str:
    """插件 → 角色：frame(框架方块) / attr(固定属性) / perk(特性) / skip。

    ⚠️ **分类字段在 Manifest 里位于 `plug` 子对象内**（`$.plug.plugCategoryIdentifier`），
       顶层没有这个键。读顶层 ⇒ cat 恒为空 ⇒ 框架/着色器全被当成 perk 画成金环圆，
       而着色器是**方形实底 jpg**，被圆形容器一裁就缺角（2026-10-26 实测修掉的 bug）。

    2026-10-27 第三次定版（按参考图「物品行」）：
      · frame  框架（intrinsics / crafting.plugs.frame_identifiers）→ 方形白底块
      · attr   固定属性（scopes/barrels/magazines/batteries/guards/ammo_perk）→ 小圆
      · masterwork 大师杰作（v400.plugs.weapons.masterworks.* 多条属性轨道）→ 只画 1 枚
      · perk   特性（frames/origins/catalyst）→ 小圆（金环高亮，竖排 3 个）
      · skip   空槽位（**不要占位符**）/ 模组 / 着色器 / 外观 / 深视 / 强化器 /
               击杀特效 / 击杀记录器 → 一律不显示
    """
    cat = str(
        (plug.get("plug") or {}).get("plugCategoryIdentifier")
        or plug.get("plugCategoryIdentifier")
        or ""
    )
    if not name:
        return "skip"
    # ① 空槽位（crafting.recipes.empty_socket / v400.weapon.mod_empty / 「空…插槽」）
    #    —— 用户明确要求**不要占位符**，一律不画。
    if (
        "empty_socket" in cat
        or "mod_empty" in cat
        or ("空" in name and "插槽" in name)
    ):
        return "skip"
    # ② 框架（方形白底块）
    if "intrinsic" in cat or "frame_identifier" in cat:
        return "frame"
    # ③ 明确不显示的：模组 / 着色器 / 外观 / 深视 / 强化器 / 击杀特效 / 击杀记录器
    if (
        "shader" in cat
        or "ornament" in cat
        or "deepsight" in cat
        or "weapon.mod" in cat      # v400.weapon.mod_guns / mod_damage
        or "enhancers" in cat
        or "kill_vfx" in cat
        or "trackers" in cat
    ):
        return "skip"
    if name in _MOD_NOISE_NAMES:
        return "skip"
    # ④ 固定属性 → ⑤ 大师杰作 → ⑥ 特性
    if any(k in cat for k in _ATTR_KEYS):
        return "attr"
    if "masterwork" in cat:
        # 大师杰作：一个槽里同时挂着**多条属性轨道**（稳定性/操控性/射程…），
        # 它们不是「同一槽的 3 个备选」⇒ 只画已装备的那一枚（用户 2026-10-27 明确要求）。
        return "masterwork"
    if any(k in cat for k in _PERK_KEYS):
        return "perk"
    # 兜底：分类没接住但素材是**方形实底 jpg** 的杂件（纪念物等）不画 ——
    # 塞进圆形容器必然缺角（2026-10-26 实测教训）
    icon = str(((plug.get("displayProperties") or {}).get("icon")) or "").strip()
    if not icon:
        return "skip"
    if icon.lower().split("?")[0].endswith((".jpg", ".jpeg")):
        return "skip"
    # 其余 PNG 类插件（分类表没接住的）按特性处理（金环圆）
    return "perk"


async def build_vault_search_card_data(
    membership_type: int,
    membership_id: str,
    display_name: str,
    query: str,
    access_token: str = "",
) -> dict[str, Any]:
    """组装 /仓库搜索 卡片数据。命中 0 件时返回 {}（插件层提示「没找到」）。"""
    started = time.perf_counter()
    query = (query or "").strip()
    banner, comps = await _gather(
        membership_type, membership_id, display_name, query, access_token
    )
    characters = comps["characters"] or {}

    # ---- 归属标签：仓库 / 角色名·装备 / 角色名·背包 ----
    char_label = {
        cid: _class_label(block or {}) for cid, block in (characters or {}).items()
    }
    candidates: list[tuple[dict[str, Any], str]] = []
    for it in (comps["profile_inventory"] or {}).get("items") or []:
        candidates.append((it, "仓库"))
    for cid in characters:
        label = char_label.get(cid, "角色")
        for it in (comps["equipment"] or {}).get(cid, {}).get("items") or []:
            candidates.append((it, f"{label}·装备"))
        for it in (comps["character_inventory"] or {}).get(cid, {}).get("items") or []:
            candidates.append((it, f"{label}·背包"))

    # ---- Manifest 定义：物品本体（拿名字/图标/稀有度）----
    item_hashes = {_u(it.get("itemHash")) for it, _ in candidates}
    item_hashes.discard(0)
    defs = (
        await manifest_db.get_definitions("DestinyInventoryItemDefinition", sorted(item_hashes))
        if item_hashes
        else {}
    )

    # ---- 按名字匹配（精确 > 包含），只搜武器/护甲 ----
    # ⚠️ 槽位桶**必须取物品定义**的 `inventory.bucketTypeHash`：
    #    仓库（组件 102）里的条目 bucketHash 恒为仓库桶 138197802，
    #    拿它过滤会把整个仓库全筛掉（2026-09-24 真机踩坑）。
    hits: list[tuple[int, dict[str, Any], str, dict[str, Any]]] = []
    for it, owner in candidates:
        d = defs.get(_u(it.get("itemHash"))) or {}
        inv = d.get("inventory") or {}
        bucket = _u(inv.get("bucketTypeHash")) or _u(it.get("bucketHash"))
        if bucket not in WEAPON_BUCKETS and bucket not in ARMOR_BUCKETS:
            continue
        iid = str(it.get("itemInstanceId") or "")
        if not iid:  # 没有实例（堆叠物/凭证）无法取插槽与属性
            continue
        name = str(((d.get("displayProperties") or {}).get("name")) or "").strip()
        tier = _match_tier(name, query)
        if tier:
            hits.append((tier, it, owner, d))
    if not hits:
        logger.info(f"[仓库搜索] 没有命中 | query={query!r} 候选={len(candidates)}")
        return {}
    hits.sort(key=lambda x: (-x[0], str((((x[3].get("displayProperties") or {}).get("name")) or ""))))
    shown = hits[:MAX_ITEMS]

    # ---- 第二轮定义：插槽插件 + 备选池 + 六维图标 ----
    # 2026-10-27 用户定版（第三次）：对齐游戏**物品行**——每个插槽一列，
    # 列内竖着排该槽的**全部可能插件**（已装备亮金环 / 备选暗环），整块居中。
    # ⚠️ 组件 305 的 reusablePlugs 对随机抽取武器常常是**空的**（真机 2026-09-24 实测），
    #    备选 perk 必须从物品定义的 socketEntries → reusablePlugSetHash /
    #    randomizedPlugSetHash → DestinyReusablePlugSetDefinition.reusablePlugItems 取
    #    （DIM 同款做法，纯 Manifest 查询，零额外 API 请求）。
    socket_entries: dict[str, list[dict[str, Any]]] = {}
    plugset_hashes: set[int] = set()
    for _tier, it, _owner, d in shown:
        iid = str(it.get("itemInstanceId") or "")
        entries = ((d.get("sockets") or {}).get("socketEntries")) or []
        socket_entries[iid] = entries
        for e in entries:
            for key in ("reusablePlugSetHash", "randomizedPlugSetHash"):
                h = _u(e.get(key))
                if h:
                    plugset_hashes.add(h)
    plugset_defs = (
        await manifest_db.get_definitions("DestinyPlugSetDefinition", sorted(plugset_hashes))
        if plugset_hashes
        else {}
    )
    # 每件物品 → 每个插槽的下标对齐备选哈希列表
    options: dict[str, list[list[int]]] = {
        iid: [_plugset_options(e, plugset_defs) for e in entries]
        for iid, entries in socket_entries.items()
    }

    plug_hashes: set[int] = set()
    for _tier, it, _owner, _d in shown:
        iid = str(it.get("itemInstanceId") or "")
        for s in (comps["sockets"] or {}).get(iid, {}).get("sockets") or []:
            plug_hashes.add(_u(s.get("plugHash")))
            for rp in s.get("reusablePlugs") or []:
                plug_hashes.add(_u(rp.get("plugItemHash")))
            for op in s.get("plugOptions") or []:
                plug_hashes.add(_u(op.get("plugItemHash")))
        for col in options.get(iid) or []:
            plug_hashes.update(col)
    plug_defs = (
        await manifest_db.get_definitions("DestinyInventoryItemDefinition", sorted(plug_hashes))
        if plug_hashes
        else {}
    )
    stat_defs = await manifest_db.get_definitions(
        "DestinyStatDefinition", [h for h, _ in ARMOR_STAT_HASHES]
    )

    # ---- 图标收集 + 一次性下载 ----
    icon_set: set[str] = set()
    for _tier, it, _owner, d in shown:
        icon = ((d.get("displayProperties") or {}).get("icon") or "").strip()
        if icon:
            icon_set.add(icon)
        iid = str(it.get("itemInstanceId") or "")
        hashes: list[int] = []
        for s in (comps["sockets"] or {}).get(iid, {}).get("sockets") or []:
            hashes.extend(_socket_plug_hashes(s))
        for col in options.get(iid) or []:
            hashes.extend(col)
        for h in hashes:
            pl = plug_defs.get(h) or {}
            icon = ((pl.get("displayProperties") or {}).get("icon") or "").strip()
            if icon:
                icon_set.add(icon)
    stat_icon_paths = [
        (((stat_defs.get(h) or {}).get("displayProperties") or {}).get("icon") or "").strip()
        for h, _ in ARMOR_STAT_HASHES
    ]
    icon_set |= {p for p in stat_icon_paths if p}
    icon_map = (
        await image_cache.ensure_many(sorted(icon_set), image_cache.KIND_ICONS)
        if icon_set
        else {}
    )

    def _src(rel: str) -> str:
        local = icon_map.get(rel)
        return Path(local).as_uri() if local else ""

    # ---- 组装行 ----
    rows: list[dict[str, Any]] = []
    for _tier, it, owner, d in shown:
        iid = str(it.get("itemInstanceId") or "")
        # 槽位桶同样以定义为准（仓库条目的组件 bucketHash 是仓库桶，见上）
        bucket = _u(((d.get("inventory") or {}).get("bucketTypeHash"))) or _u(it.get("bucketHash"))
        is_weapon = bucket in WEAPON_BUCKETS
        props = d.get("displayProperties") or {}
        instance = (comps["instances"] or {}).get(iid) or {}
        light = ((instance.get("primaryStat") or {}).get("value")) or ""
        rarity = _rarity_of(d)
        row: dict[str, Any] = {
            "name": str(props.get("name") or "").strip(),
            "kind": "weapon" if is_weapon else "armor",
            "slot": _slot_label(bucket),
            "owner": owner,
            "light": light,
            "rarity": rarity,
            "rarity_color": RARITY_COLORS.get(rarity, _DEFAULT_RARITY_COLOR),
            "icon_src": _src((props.get("icon") or "").strip()),
            "type_label": str(d.get("itemTypeDisplayName") or "").strip(),
        }
        if is_weapon:
            row["weapon"] = _weapon_row(
                comps, iid, plug_defs, options.get(iid) or [], _src
            )
        else:
            row["stats"] = _armor_stats(comps, iid, stat_defs, stat_icon_paths, _src)
        rows.append(row)

    elapsed = time.perf_counter() - started
    logger.info(
        f"[仓库搜索] 就绪 | query={query!r} 命中={len(hits)} 展示={len(rows)} "
        f"耗时={elapsed:.1f}s"
    )
    hidden = len(hits) - len(rows)
    subtitle = f"仓库 + {len(characters)} 个角色 · 共命中 {len(hits)} 件"
    if hidden > 0:
        subtitle += f"（仅展示前 {MAX_ITEMS} 件）"
    return {
        "title": banner.get("name") or display_name,
        "banner_emblem_src": banner.get("banner_emblem_src") or "",
        "player_meta": banner.get("player_meta") or {},
        "query": query,
        "subtitle": subtitle,
        "chips": [f"命中 {len(hits)} 件", f"耗时 {elapsed:.1f}s"],
        "items": rows,
        "text_fallback": f"仓库搜索「{query}」：命中 {len(hits)} 件 —— "
        + "、".join(r["name"] for r in rows[:10]),
        "footer_left": "仓库搜索 · VAULT SEARCH",
        "footer_right": f"数据来源 Bungie API · {time.strftime('%Y-%m-%d %H:%M')}",
    }


async def _gather(
    membership_type: int, membership_id: str, display_name: str, query: str, access_token: str
) -> tuple[dict[str, Any], dict[str, Any]]:
    """名片与档案组件并行拉取（名片三段数据可失败，绝不让它拖垮整张卡）。"""
    import asyncio

    banner, comps = await asyncio.gather(
        build_player_banner(membership_type, membership_id, display_name, access_token),
        get_profile_item_components(
            membership_type, membership_id, access_token, components=COMPONENTS
        ),
    )
    return banner or {}, comps or {}


def _socket_plug_hashes(socket: dict[str, Any]) -> list[int]:
    """一个插槽里的全部插件哈希：已装备在前，其余选项按游戏内顺序去重追加。"""
    ordered: list[int] = []
    equipped = _u(socket.get("plugHash"))
    if equipped:
        ordered.append(equipped)
    for container in ("reusablePlugs", "plugOptions"):
        for entry in socket.get(container) or []:
            if not isinstance(entry, dict):
                continue
            h = _u(entry.get("plugItemHash"))
            if h and h not in ordered:
                ordered.append(h)
    return ordered


def _plugset_options(entry: dict[str, Any], plugset_defs: dict[int, dict[str, Any]]) -> list[int]:
    """一个 socketEntry 的全部**可选**插件哈希（Manifest 备选池，不含「已装备」概念）。

    ⚠️ 一个 socketEntry 可能同时挂 reusablePlugSetHash 与 randomizedPlugSetHash，
    且两池里有**同名不同 hash** 的插件（Bungie 为不同插槽类型各造一份），
    所以下游必须再按名字去重，否则枪管列会冒出 20+ 个重复图标。
    """
    out: list[int] = []
    for key in ("reusablePlugSetHash", "randomizedPlugSetHash"):
        pool = plugset_defs.get(_u(entry.get(key))) or {}
        for item in pool.get("reusablePlugItems") or []:
            h = _u(item.get("plugItemHash"))
            if h and h not in out:
                out.append(h)
    initial = _u(entry.get("singleInitialItemHash"))
    if initial and initial not in out:
        out.append(initial)
    return out


def _weapon_row(
    comps: dict[str, Any],
    iid: str,
    plug_defs: dict[int, dict[str, Any]],
    option_cols: list[list[int]],
    src_of,
) -> dict[str, Any]:
    """武器插槽 → 紧凑单行结构（2026-10-27 第四次定版，按用户给的规格）。

    返回：
      {
        "frame": {"name", "icon_src", "shape"} | None,  框架（方形白底块，单独一个）
        "attrs": [ {"plugs":[{name,icon_src,equipped,shape}]} ],  固定属性：每槽一组、组内竖排 2
        "perks": [ {"plugs":[{name,icon_src,equipped,shape}]} ],  特性：每槽一组、组内竖排 3（完整）
      }

    规则：
      · 固定属性（瞄具/枪管/弹匣/电池/刀剑格/弹药）→ 竖排小列 2 个，已装备亮金环；
      · 大师杰作（v400.plugs.weapons.masterworks.stat.* 多条属性轨道）→ **只画已装备那一枚**；
      · 特性（特性池/始源特性/异域催化）→ **每槽一列、竖排 3 个完整显示**，
        已装备亮金环在上、备选暗环在下（游戏里一个特性位就有 3 个可能 perk）；
      · 空插槽（plugHash=0）与空槽插件（空模组插槽等）→ **不画、不要占位符**；
      · 模组 / 着色器 / 外观等 → 不画。
    """
    frame: dict[str, Any] | None = None
    attrs: list[dict[str, Any]] = []
    perks: list[dict[str, Any]] = []
    sockets = (comps["sockets"] or {}).get(iid, {}).get("sockets") or []
    for idx, s in enumerate(sockets):
        if s.get("isVisible") is False:
            continue
        equipped = _u(s.get("plugHash"))
        if not equipped:
            continue  # 空插槽 → 不画
        hashes = _socket_plug_hashes(s)
        if idx < len(option_cols):
            for h in option_cols[idx]:
                if h not in hashes:
                    hashes.append(h)
        plugs: list[dict[str, Any]] = []
        role = "perk"
        seen_names: set[str] = set()
        for h in hashes:
            pl = plug_defs.get(h) or {}
            name = str(((pl.get("displayProperties") or {}).get("name")) or "").strip()
            r = _plug_role(pl, name)
            if r == "skip":
                continue
            # 同名去重（不同 hash 的同名插件只画一个；已装备排在最前，必被保留）
            if name in seen_names:
                continue
            seen_names.add(name)
            role = r if len(plugs) == 0 else role
            icon = ((pl.get("displayProperties") or {}).get("icon") or "").strip()
            if not icon:
                continue
            # ⚠️ Bungie 自己的「图标缺失」占位素材：只有「机密」(Classified) 这个 perk
            #    引用它（Manifest 里 7 个定义，分类字段还是空的）—— 画出来就是用户看到的
            #    那个斜杠空圆。一律剔除，不占位。
            if "missing_icon" in icon:
                continue
            plugs.append(
                {
                    "name": name,
                    "icon_src": src_of(icon),
                    "equipped": bool(h == equipped),
                    # 素材形状：jpg = 方形实底（统计图标等），png = 圆形徽章
                    "shape": "square" if icon.lower().split("?")[0].endswith((".jpg", ".jpeg")) else "circle",
                }
            )
        if not plugs:
            continue
        if role == "frame":
            # 框架：只取已装备那一枚（它是武器的固定形态，不是"可选项"）
            frame = next((p for p in plugs if p["equipped"]), plugs[0])
            frame["shape"] = "square"   # 框架素材是方形白底块
            continue
        if role == "attr":
            # 固定属性：一组竖排，已装备亮金环 + 1 个备选（参考图里枪管/弹匣列就是 2 个）
            plugs.sort(key=lambda p: not p["equipped"])
            attrs.append({"plugs": plugs[:2]})
        elif role == "masterwork":
            # 大师杰作：只画已装备的那一枚（多轨道不并列）
            plugs.sort(key=lambda p: not p["equipped"])
            perks.append({"plugs": plugs[:1]})
        else:
            # 特性：每槽一列、竖排**完整 3 行**（游戏里一个特性位就有 3 个可能 perk），
            # 已装备亮金环在上、备选暗环在下 —— 2026-10-27 用户明确要求不能截断。
            plugs.sort(key=lambda p: not p["equipped"])
            perks.append({"plugs": plugs[:3]})
    return {"frame": frame, "attrs": attrs, "perks": perks}


def _armor_stats(
    comps: dict[str, Any],
    iid: str,
    stat_defs: dict[int, dict[str, Any]],
    stat_icon_paths: list[str],
    src_of,
) -> list[dict[str, Any]]:
    """护甲六维（组件 304）→ 官方图标 + 数值。"""
    values = {}
    block = (comps["stats"] or {}).get(iid) or {}
    for _key, entry in (block.get("stats") or {}).items():
        values[_u(entry.get("statHash"))] = int(entry.get("value") or 0)
    out: list[dict[str, Any]] = []
    for (h, label), icon_path in zip(ARMOR_STAT_HASHES, stat_icon_paths):
        out.append(
            {
                "name": label,
                "value": values.get(h, 0),
                "icon_src": src_of(icon_path) if icon_path else "",
            }
        )
    return out


def _slot_label(bucket: int) -> str:
    return {
        BUCKET_KINETIC: "动能",
        BUCKET_ENERGY: "能量",
        BUCKET_POWER: "重型",
        BUCKET_HELMET: "头盔",
        BUCKET_GAUNTLETS: "臂铠",
        BUCKET_CHEST: "胸甲",
        BUCKET_LEGS: "腿甲",
        BUCKET_CLASS: "职业物品",
    }.get(bucket, "")
