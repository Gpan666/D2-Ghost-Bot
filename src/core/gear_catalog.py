# -*- coding: utf-8 -*-
"""机灵大哥 · 装备与称号静态数据（本地 Manifest 侧）

这一个模块服务三条**纯 Manifest** 的查询链路（不需要 Bungie 账号）：

    /perk查询 回转弹药     → find_perks() + weapons_with_perk()
    /武器筛选 类型=手炮 …  → filter_weapons()
    /称号（称号目录部分）   → load_title_catalog()

为什么要有「磁盘缓存」
----------------------
Manifest 是 347 MB 的大库，几个反查必须扫全表：

    · plug(perk) → 武器 反向索引：5422 个 PlugSet + 2208 把武器，实测 3.2s
    · 称号目录（RecordDefinition 6168 条 + PresentationNodeDefinition 全表）：约 4s

这两个都是**只跟 Manifest 版本有关**的派生数据，与玩家无关。于是全部扫一遍 →
写 `data/manifest/gear_*.json` → 之后每次启动直接读 JSON（毫秒级）。
缓存键 = Manifest 版本（version + language + 库文件 mtime），换库自动重建。

⚠️ 两条实测结论（2026-09-22 探针）
--------------------------------
1. **窄表 item_name_index 没有弹药类型**（列只有 id/name/item_type_id/
   type_display/tier/damage_type/icon）。所以「弹药=主武器」这条筛选必须回原表
   读 `equippingBlock.ammoType`（1 主武器 / 2 特殊武器 / 3 重型武器）。
2. **称号的「传承」判定不在 titleInfo 里**：titleInfo 只有
   `{hasTitle, titlesByGender, titlesByGenderHash, gildingTrackingRecordHash}`。
   真正的分类在展示树 —— 账号接口返回的 `recordSealsRootNodeHash = 616318467`
   （现有称号根），另一个同级根 `1881970629` 就是「传承称号」。
   判据：封印名出现在**现有树**的一级子节点里 → 现有；只出现在传承树 → 传承。
"""

from __future__ import annotations

import asyncio
import json
import sqlite3
from pathlib import Path
from typing import Any

from nonebot.log import logger

from core import config, manifest_db
from core.manifest_db import to_signed_hash, to_unsigned_hash

# ---------------------------------------------------------------------------
# 一、常量：各字段的取值字典（中英双写，用户怎么写都能认）
# ---------------------------------------------------------------------------
ITEM_TYPE_WEAPON = 3  # DestinyItemType.Weapon
WEAPON_TYPE_LABEL = "武器"

# 稀有度：窄表 tier 列存的是**中文**（传说/异域/稀有/罕见/普通）
TIER_ALIASES: dict[str, str] = {
    "异域": "异域", "奇异": "异域", "exotic": "异域",
    "传说": "传说", "传奇": "传说", "legendary": "传说",
    "稀有": "稀有", "rare": "稀有",
    "罕见": "罕见", "uncommon": "罕见",
    "普通": "普通", "common": "普通",
}

# 弹药类型（DestinyAmmoType）—— 只有原表有，窄表没有
AMMO_TYPE_LABELS: dict[int, str] = {1: "主武器", 2: "特殊武器", 3: "重型武器"}
AMMO_ALIASES: dict[str, int] = {
    "主武器": 1, "主弹药": 1, "白弹药": 1, "主要武器": 1, "primary": 1,
    "特殊武器": 2, "特殊弹药": 2, "绿弹药": 2, "special": 2,
    "重型武器": 3, "重武器": 3, "重弹药": 3, "紫弹药": 3, "威能": 3, "heavy": 3,
}

# 伤害类型（DestinyDamageType）—— 窄表 damage_type 列就是它
DAMAGE_TYPE_LABELS: dict[int, str] = {
    1: "动能", 2: "电弧", 3: "烈日", 4: "虚空", 6: "冰影", 7: "缚丝",
}
DAMAGE_ALIASES: dict[str, int] = {
    "动能": 1, "kinetic": 1,
    "电弧": 2, "电报": 2, "arc": 2,
    "烈日": 3, "太阳": 3, "灼烧": 3, "solar": 3,
    "虚空": 4, "void": 4,
    "冰影": 6, "凝冰": 6, "静谧": 6, "stasis": 6,
    "缚丝": 7, "束丝": 7, "strand": 7,
}

# 表头别名：让 `/武器筛选 类型=手炮 稀有度=异域 弹药=主武器` 这类自然写法都能进
FIELD_ALIASES: dict[str, str] = {
    "类型": "type", "种类": "type", "武器类型": "type", "type": "type",
    "稀有度": "tier", "品质": "tier", "rarity": "tier", "tier": "tier",
    "弹药": "ammo", "弹药类型": "ammo", "ammo": "ammo",
    "伤害": "damage", "伤害类型": "damage", "元素": "damage",
    "damage": "damage", "element": "damage",
    "名称": "name", "名字": "name", "name": "name", "关键词": "name",
}

# 卡片最多排版多少条（数据侧不截断，只是「不画出来」，并在卡上标明总数）
RENDER_LIMIT = 500

# 现有称号 / 传承称号两个展示树根（账号接口 recordSealsRootNodeHash 实测 = 现有根）
PRESENTATION_ROOT_CURRENT = 616318467
PRESENTATION_ROOT_LEGACY = 1881970629

# 磁盘缓存文件名
_PERK_INDEX_CACHE = "gear_perk_weapon_index.json"
_TITLE_CACHE = "gear_title_catalog.json"
_CACHE_SCHEMA = 9  # 9 = 封印徽章取节点图标优先 + seal_label 定稿（2026-09-24 修突袭称号）

# ---------------------------------------------------------------------------
# 二、缓存基础设施（内存 + 磁盘，键 = Manifest 指纹）
# ---------------------------------------------------------------------------
_lock = asyncio.Lock()
_memo: dict[str, tuple[str, Any]] = {}


def _manifest_fingerprint() -> str:
    """Manifest 指纹：版本 + 语言 + 库文件 mtime。

    换库（版本升级 / 手工替换文件）后指纹必变 → 磁盘缓存自动失效重建。
    """
    path = manifest_db.manifest_db_path()
    info = manifest_db.manifest_info()
    mtime = int(path.stat().st_mtime) if path else 0
    return f"{info.get('version') or 'unknown'}|{info.get('language') or '?'}|{mtime}"


def _cache_path(name: str) -> Path:
    return config.MANIFEST_DIR / name


def _disk_load(name: str, fingerprint: str) -> Any | None:
    path = _cache_path(name)
    if not path.is_file():
        return None
    try:
        payload = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, ValueError) as exc:
        logger.warning(f"[gear] 派生缓存读失败，将重建 | {path.name} | {exc}")
        return None
    if not isinstance(payload, dict) or payload.get("schema") != _CACHE_SCHEMA:
        return None
    if payload.get("fingerprint") != fingerprint:
        logger.info(f"[gear] 派生缓存过期（Manifest 已更新）| {path.name}")
        return None
    return payload.get("data")


def _disk_save(name: str, fingerprint: str, data: Any) -> None:
    """写派生缓存；失败只记日志 —— 缓存是加速手段，坏了不能影响查询。"""
    path = _cache_path(name)
    try:
        tmp = path.with_suffix(path.suffix + ".tmp")
        tmp.write_text(
            json.dumps(
                {"schema": _CACHE_SCHEMA, "fingerprint": fingerprint, "data": data},
                ensure_ascii=False,
                separators=(",", ":"),
            ),
            encoding="utf-8",
        )
        tmp.replace(path)
        logger.info(f"[gear] 派生缓存已写入 | {path.name} | {path.stat().st_size // 1024} KB")
    except OSError as exc:
        logger.warning(f"[gear] 派生缓存写失败（忽略）| {path.name} | {exc}")


async def _cached(name: str, builder: Any) -> Any:
    """内存 → 磁盘 → 现扫 三级取数。builder 是同步函数（走 to_thread）。"""
    fingerprint = _manifest_fingerprint()
    hit = _memo.get(name)
    if hit is not None and hit[0] == fingerprint:
        return hit[1]
    async with _lock:
        hit = _memo.get(name)
        if hit is not None and hit[0] == fingerprint:
            return hit[1]
        db_path = manifest_db.manifest_db_path()
        if db_path is None:
            raise manifest_db.ManifestNotReady("本地 Manifest 尚未就绪")
        data = _disk_load(name, fingerprint)
        if data is None:
            data = await asyncio.to_thread(builder, db_path)
            _disk_save(name, fingerprint, data)
        _memo[name] = (fingerprint, data)
        return data


# ---------------------------------------------------------------------------
# 三、perk 查找 + perk → 武器 反向索引
# ---------------------------------------------------------------------------
def _is_plug(definition: dict) -> bool:
    """是不是一个「插件」（perk / 特性 / 框架）。

    判据：itemType ∈ {19 Mod, 20 Dummy} 且 plug 是非空对象 —— 同名物品里
    （例如「回转弹药」既有特性定义，也有一个 type=20 但 plug=null 的壳）只有
    plug 非空的才是能插进武器插槽的东西。
    """
    if definition.get("itemType") not in (19, 20):
        return False
    plug = definition.get("plug")
    return isinstance(plug, dict) and bool(plug.get("plugCategoryIdentifier"))


def _plug_sort_key(definition: dict) -> tuple:
    """排序：普通特性 → 强化特性；同名同类别时 hash 大的优先（新版本通常更靠后）。"""
    name = ((definition.get("displayProperties") or {}).get("name") or "")
    type_name = definition.get("itemTypeDisplayName") or ""
    return (1 if "强化" in type_name else 0, name, -to_unsigned_hash(definition.get("hash")))


async def find_perks(keyword: str) -> list[dict[str, Any]]:
    """按名字找插件定义（perk / 特性），返回完整定义列表（相关度排序）。

    窗口比 /武器 宽：名字完全相同的候选可能有多个（普通特性 / 强化特性 /
    各版本各一条），全部返回，由调用方决定用哪个展示、用哪些去反查武器。
    """
    keyword = (keyword or "").strip()
    if not keyword:
        return []
    definitions = await manifest_db.get_item_by_name(keyword, limit=40)
    plugs = [d for d in definitions if _is_plug(d)]
    exact = [d for d in plugs if ((d.get("displayProperties") or {}).get("name") or "").strip() == keyword]
    return sorted(exact or plugs, key=_plug_sort_key)


def _build_perk_weapon_index(db_path: Path) -> dict[str, list[int]]:
    """扫全表建「插件 hash → 武器 hash 列表」反向索引（同步，供 to_thread）。

    做法（覆盖武器拿到 perk 的三条结构路径）：
        1) socketEntry.randomizedPlugSetHash / reusablePlugSetHash → PlugSet 内容
        2) socketEntry.reusablePlugItems（内联池）
        3) socketEntry.singleInitialItemHash

    只扫 itemType=3（武器）—— /perk查询 要的就是「哪些武器有这个特性」，
    护甲上的同名强化特征不在需求内（上了反而会误导）。

    返回 JSON 友好的 {str(plug_hash): [武器 hash, ...]}（键必须是字符串）。
    """
    connection = sqlite3.connect(f"file:{db_path.as_posix()}?mode=ro", uri=True)
    try:
        set_to_plugs: dict[int, list[int]] = {}
        for pid, blob in connection.execute("SELECT id, json FROM DestinyPlugSetDefinition"):
            try:
                definition = json.loads(blob)
            except (TypeError, ValueError):
                continue
            plugs = [
                to_unsigned_hash(item.get("plugItemHash"))
                for item in (definition.get("reusablePlugItems") or [])
                if item.get("plugItemHash")
            ]
            if plugs:
                set_to_plugs[to_unsigned_hash(pid)] = plugs

        index: dict[int, set[int]] = {}

        def _add(plug_hash: int, weapon_hash: int) -> None:
            if plug_hash:
                index.setdefault(plug_hash, set()).add(weapon_hash)

        weapon_count = 0
        for wid, blob in connection.execute(
            "SELECT id, json FROM DestinyInventoryItemDefinition "
            "WHERE json_extract(json, '$.itemType') = 3"
        ):
            try:
                definition = json.loads(blob)
            except (TypeError, ValueError):
                continue
            weapon_hash = to_unsigned_hash(wid)
            weapon_count += 1
            for entry in ((definition.get("sockets") or {}).get("socketEntries") or []):
                plug_set_hash = entry.get("randomizedPlugSetHash") or entry.get("reusablePlugSetHash")
                if plug_set_hash:
                    for plug_hash in set_to_plugs.get(to_unsigned_hash(plug_set_hash), ()):
                        _add(plug_hash, weapon_hash)
                for item in entry.get("reusablePlugItems") or []:
                    if item.get("plugItemHash"):
                        _add(to_unsigned_hash(item["plugItemHash"]), weapon_hash)
                single = entry.get("singleInitialItemHash")
                if single:
                    _add(to_unsigned_hash(single), weapon_hash)
    finally:
        connection.close()

    logger.info(
        f"[gear] perk→武器 索引构建完成 | 武器={weapon_count} | 插件键={len(index)}"
    )
    return {str(plug): sorted(weapons) for plug, weapons in index.items()}


async def _perk_weapon_index() -> dict[int, list[int]]:
    raw = await _cached(_PERK_INDEX_CACHE, _build_perk_weapon_index)
    # 内存里用 int 键（JSON 只能存字符串键）
    return {int(key): value for key, value in raw.items()}


async def weapons_with_perk(plug_hashes: list[int]) -> list[dict[str, Any]]:
    """反查「拥有指定插件（perk）的武器」，返回窄表字段（图标/名称/稀有度/类型）。

    plug_hashes 传**同名插件的全部 hash**（普通 + 强化），它们各自的武器取并集：
    强化特性与普通特性掉在同一把枪上，任一条路径命中就算命中。

    返回按「异域优先 → 类型 → 名称」排序、按名字去重的完整列表（不截断 ——
    截断交给渲染层，见 RENDER_LIMIT）。
    """
    wanted = [to_unsigned_hash(h) for h in plug_hashes if h]
    if not wanted:
        return []
    index = await _perk_weapon_index()
    weapon_ids: set[int] = set()
    for plug_hash in wanted:
        weapon_ids.update(index.get(plug_hash) or ())
    if not weapon_ids:
        return []

    ids = sorted(weapon_ids)
    rows: list[dict[str, Any]] = []
    async with manifest_db.get_manifest_db() as conn:
        for start in range(0, len(ids), 400):
            chunk = ids[start : start + 400]
            placeholders = ",".join("?" * len(chunk))
            cursor = await conn.execute(
                "SELECT id, name, type_display, tier, damage_type, icon "
                f"FROM {manifest_db.INDEX_TABLE} WHERE id IN ({placeholders})",
                [to_signed_hash(i) for i in chunk],
            )
            for row in await cursor.fetchall():
                rows.append(
                    {
                        "hash": to_unsigned_hash(row[0]),
                        "name": row[1] or "",
                        "type": row[2] or WEAPON_TYPE_LABEL,
                        "tier": row[3] or "",
                        "damage_type": row[4],
                        "icon": row[5] or "",
                    }
                )
    return _dedupe_and_sort(rows)


def _tier_rank(tier: str) -> int:
    """排序权重：异域最前，其余按稀有度递减。"""
    return {"异域": 0, "传说": 1, "稀有": 2, "罕见": 3, "普通": 4}.get(tier or "", 5)


def _dedupe_and_sort(rows: list[dict[str, Any]]) -> list[dict[str, Any]]:
    """同名同类型只留一条（A499 之后同一把枪在库里有多份定义）。"""
    seen: set[tuple[str, str]] = set()
    out: list[dict[str, Any]] = []
    for row in rows:
        key = (row.get("name") or "", row.get("type") or "")
        if key in seen:
            continue
        seen.add(key)
        out.append(row)
    out.sort(key=lambda r: (_tier_rank(r.get("tier") or ""), r.get("type") or "", r.get("name") or ""))
    return out


# ---------------------------------------------------------------------------
# 四、/武器筛选
# ---------------------------------------------------------------------------
def parse_filter_expression(text: str) -> tuple[dict[str, str], list[str]]:
    """解析 `类型=手炮 稀有度=异域` 这种键值串。

    支持中英文键名（见 FIELD_ALIASES）、中英文冒号、全角等号；
    不认识的条件原样回抛，让插件在卡上提示「这条没生效」——
    静默忽略是这类指令最糟糕的失败方式（用户以为筛过了）。

    Returns: (conditions, unknown) —— conditions 是 {type/tier/ammo/damage/name: 值}
    """
    conditions: dict[str, str] = {}
    unknown: list[str] = []
    for token in (text or "").replace("：", "=").replace("＝", "=").split():
        if not token:
            continue
        if "=" not in token:
            # 裸词（例如 `/武器筛选 手炮`）当成「类型」
            if token in ("type", "tier", "ammo", "damage"):
                continue
            conditions.setdefault("type", token)
            continue
        raw_key, _, raw_value = token.partition("=")
        key = FIELD_ALIASES.get(raw_key.strip().lower()) or FIELD_ALIASES.get(raw_key.strip())
        value = raw_value.strip()
        if key is None or not value:
            unknown.append(token)
            continue
        conditions[key] = value
    return conditions, unknown


async def filter_weapons(conditions: dict[str, str]) -> dict[str, Any]:
    """在窄表上筛选武器；返回 {rows, total, unknown_fields, hint}。

    实现顺序（先窄表后原表，尽量少解析大 JSON）：
        1) 窄表过滤 name / type_display / tier / damage_type；
        2) 命中集合上再取原表，按 equippingBlock.ammoType 过滤「弹药」（窄表没有）；
        3) 无任何有效条件 → rows=[] 并给出用法提示。
    """
    sql = [
        f"SELECT id, name, type_display, tier, damage_type, icon FROM {manifest_db.INDEX_TABLE}",
        "WHERE item_type_id = ?",
    ]
    params: list[Any] = [ITEM_TYPE_WEAPON]
    unknown: list[str] = []

    if conditions.get("type"):
        sql.append("AND type_display LIKE ?")
        params.append(f"%{conditions['type']}%")
    if conditions.get("tier"):
        tier = TIER_ALIASES.get(conditions["tier"].strip().lower()) or TIER_ALIASES.get(
            conditions["tier"].strip()
        )
        if tier is None:
            unknown.append(f"稀有度={conditions['tier']}")
        else:
            sql.append("AND tier = ?")
            params.append(tier)
    if conditions.get("damage"):
        damage = DAMAGE_ALIASES.get(conditions["damage"].strip().lower()) or DAMAGE_ALIASES.get(
            conditions["damage"].strip()
        )
        if damage is None:
            unknown.append(f"伤害={conditions['damage']}")
        else:
            sql.append("AND damage_type = ?")
            params.append(damage)
    if conditions.get("name"):
        sql.append("AND name LIKE ?")
        params.append(f"%{conditions['name']}%")

    ammo = None
    if conditions.get("ammo"):
        ammo = AMMO_ALIASES.get(conditions["ammo"].strip().lower()) or AMMO_ALIASES.get(
            conditions["ammo"].strip()
        )
        if ammo is None:
            unknown.append(f"弹药={conditions['ammo']}")

    if not params[1:] and ammo is None and not unknown:
        return {
            "rows": [],
            "total": 0,
            "unknown_fields": [],
            "hint": "请至少给一个条件，例如：/武器筛选 类型=手炮 稀有度=异域",
        }

    rows: list[dict[str, Any]] = []
    async with manifest_db.get_manifest_db() as conn:
        cursor = await conn.execute(" ".join(sql), params)
        for row in await cursor.fetchall():
            rows.append(
                {
                    "hash": to_unsigned_hash(row[0]),
                    "name": row[1] or "",
                    "type": row[2] or WEAPON_TYPE_LABEL,
                    "tier": row[3] or "",
                    "damage_type": row[4],
                    "icon": row[5] or "",
                }
            )

    if ammo is not None and rows:
        rows = await _filter_by_ammo(rows, ammo)

    rows = _dedupe_and_sort(rows)
    return {
        "rows": rows,
        "total": len(rows),
        "unknown_fields": unknown,
        "hint": "",
    }


async def _filter_by_ammo(rows: list[dict[str, Any]], ammo: int) -> list[dict[str, Any]]:
    """按弹药类型过滤（窄表无此列，只能回原表读 equippingBlock.ammoType）。"""
    wanted = [to_unsigned_hash(r["hash"]) for r in rows]
    matched: set[int] = set()
    async with manifest_db.get_manifest_db() as conn:
        for start in range(0, len(wanted), 400):
            chunk = wanted[start : start + 400]
            placeholders = ",".join("?" * len(chunk))
            cursor = await conn.execute(
                "SELECT id, json_extract(json, '$.equippingBlock.ammoType') "
                f"FROM DestinyInventoryItemDefinition WHERE id IN ({placeholders})",
                [to_signed_hash(i) for i in chunk],
            )
            for row_id, ammo_type in await cursor.fetchall():
                if ammo_type == ammo:
                    matched.add(to_unsigned_hash(row_id))
    return [r for r in rows if r["hash"] in matched]


def ammo_label(ammo_type: int | None) -> str:
    return AMMO_TYPE_LABELS.get(int(ammo_type or 0), "未知")


# ---------------------------------------------------------------------------
# 五、称号目录（/称号 的静态部分）
# ---------------------------------------------------------------------------
def _seal_label(title: str, record_name: str, node_name: str) -> str:
    """卡片「封印名」的显示值（2026-09-24 定稿）。

    · 封印节点名优先（权威的证章名 / 归属）；
    · 若节点名恰等于称号名（如「送葬者」）⇒ 重复无信息，退回 record 名
      （给出母归属，如「送葬者」的 record 名 =「反叛」赛季）；
    · 节点名缺失时退回 record 名；两者都空则留空（模板显示 —）。
    """
    node_name = (node_name or "").strip()
    record_name = (record_name or "").strip()
    if node_name and node_name != title:
        return node_name
    return record_name or node_name


def _build_title_catalog(db_path: Path) -> list[dict[str, Any]]:
    """扫 RecordDefinition + PresentationNodeDefinition，产出称号目录（同步）。

    分类依据（见模块头部说明）：封印名命中「现有树」一级子节点 → 现有称号；
    只命中「传承树」→ 传承称号；两棵树都没命中 → 归入现有（宁可少分不可错分）。

    `forTitleGilding=True` 的条目是同一称号的**镀金追踪记录**（titleInfo 里另有
    gildingTrackingRecordHash 指向它），会和本体重名 —— 同一个称号名的条目里
    只要存在非镀金版本，就把镀金版本丢掉，避免卡上出现两个「荣耀」。

    图标来源（2026-09-22 实测）：77 个称号里有 26 个的 RecordDefinition
    `displayProperties.icon` **本来就是空**（`hasIcon=False`），但同名/同封印名的
    PresentationNodeDefinition 通常带图标。所以先取 record 图标，取不到就按
    「封印名 → 称号名 → 所属记录节点 → completionRecordHash 节点」的顺序退回展示
    节点图标。退回用的节点索引必须扫**全量**展示节点 —— 这些节点不在「现有/传承」
    两棵封印树的子树里（实测：领域行者 / 机灵写手 / 狙击兵 / 潜水员 的节点挂在熔炉、
    智谋等其它分支下），只在两棵树里走是找不到的（0 命中）。
    ★ 最隐蔽的一类（证悟者 / 钢铁匠人）：title 记录的 icon / name / parentNodeHashes
    全空，`children.records[]` 里也没有它，唯一链接是封印节点的 `completionRecordHash`。
    所以额外建 `completionRecordHash → 节点图标` 索引。
    """
    connection = sqlite3.connect(f"file:{db_path.as_posix()}?mode=ro", uri=True)
    try:
        node_children: dict[int, list[int]] = {}
        node_names: dict[int, str] = {}
        node_icon_by_name: dict[str, str] = {}
        # 记录 → 所属展示节点的图标。用于「按封印名/称号名都匹配不到节点」的兜底：
        # 一个称号的记录一定挂在某个展示节点（就是封印那格）下，那个节点的图标
        # 就是玩家看到的证章 —— 比按名字猜更可靠。
        node_icon_by_record: dict[int, str] = {}
        # ★ 2026-09-22 实测补充：一部分称号（证悟者/钢铁匠人 …）的 title 记录
        #   `displayProperties.icon` 为空、`name` 为空、`parentNodeHashes` 也为空，
        #   它和封印节点之间**唯一的链接**是封印节点的 `completionRecordHash`
        #   （救赎花园 1827854727 → 证悟者 2909250963；黑色军武 450166688 → 钢铁匠人 317521250）。
        #   `children.records[]` 里**不含**这条记录，所以只扫 children 会漏。
        node_icon_by_completion: dict[int, str] = {}
        # ★ 2026-09-24：封印节点名（completionRecordHash → 节点 displayProperties.name）。
        #   卡片上「封印名」一律取它（权威），record 自己的 displayProperties.name 只兜底。
        #   实测 78 条里 4 条 record 名不可信：魅痕克星=「突袭」(泛称，真归属=最后一愿)、
        #   证悟者/钢铁匠人=空（真归属=救赎花园/黑色军武）、送葬者=「反叛」(母赛季)。
        node_name_by_completion: dict[int, str] = {}
        # 展示节点 → 它的 completionRecordHash（用来把「封印节点 ↔ 称号记录」对上）
        node_completion: dict[int, int] = {}
        for raw in connection.execute("SELECT json FROM DestinyPresentationNodeDefinition"):
            try:
                definition = json.loads(raw[0])
            except (TypeError, ValueError):
                continue
            node_hash = to_unsigned_hash(definition.get("hash"))
            display = definition.get("displayProperties") or {}
            name = (display.get("name") or "").strip()
            node_names[node_hash] = name
            icon = display.get("icon") or ""
            if name and icon and not node_icon_by_name.get(name):
                node_icon_by_name[name] = icon
            completion_hash = to_unsigned_hash(definition.get("completionRecordHash"))
            if completion_hash:
                node_completion[node_hash] = completion_hash
                if name and completion_hash not in node_name_by_completion:
                    node_name_by_completion[completion_hash] = name
            if icon:
                if completion_hash and completion_hash not in node_icon_by_completion:
                    node_icon_by_completion[completion_hash] = icon
                for child in ((definition.get("children") or {}).get("records") or []):
                    record_hash = to_unsigned_hash(child.get("recordHash"))
                    if record_hash and record_hash not in node_icon_by_record:
                        node_icon_by_record[record_hash] = icon
            children = [
                to_unsigned_hash(c.get("presentationNodeHash"))
                for c in ((definition.get("children") or {}).get("presentationNodes") or [])
            ]
            node_children[node_hash] = children

        def child_names(root: int) -> set[str]:
            return {node_names.get(h, "") for h in node_children.get(root, [])} - {""}

        current_seals = child_names(PRESENTATION_ROOT_CURRENT)
        legacy_seals = child_names(PRESENTATION_ROOT_LEGACY)

        # ---- 游戏内顺序索引（用户 2026-09-23 要求：按游戏内称号列表顺序，不按完成度/名称）----
        # 两棵封印树的一级子节点顺序 **就是** 游戏里称号列表的顺序。
        # 每个封印节点用 completionRecordHash 指向它的称号记录 ⇒ 记录 hash → 序号。
        # 键里带 **树标记**（False=现有树 / True=传承树）：同一个名字在另一棵树里
        # 可能排在别的序号上，不隔离就会把序号串到错误的区块里。
        # 少量节点（改名 / 补记录）没有 completionRecordHash，就退回按节点名记序号。
        order_by_record: dict[tuple[bool, int], int] = {}
        order_by_node_name: dict[tuple[bool, str], int] = {}
        for tree_legacy, root in (
            (False, PRESENTATION_ROOT_CURRENT),
            (True, PRESENTATION_ROOT_LEGACY),
        ):
            for index, child_hash in enumerate(node_children.get(root, [])):
                completion = node_completion.get(child_hash) or 0
                if completion and (tree_legacy, completion) not in order_by_record:
                    order_by_record[(tree_legacy, completion)] = index
                child_name = node_names.get(child_hash, "")
                if child_name and (tree_legacy, child_name) not in order_by_node_name:
                    order_by_node_name[(tree_legacy, child_name)] = index
        _ORDER_UNKNOWN = 10**6  # 两棵树都定位不到的（极少数）排在各自区块末尾

        # ---- 占位图标判定（2026-09-23 用户实测：7 个称号显示成「副本 logo」）----
        # 探针 T6 定论：探索者/释放/食尸鬼/通缉/分离者 5 条 + MMXIX/暗影 2 条的
        # title record `displayProperties.icon` **不是空**，但它们是 Bungie 侧的
        # 共用占位图（1406f929… 被 117 条记录引用；d08f27b6… 被暗影崛起 2 条共用），
        # 真徽章在各自封印节点上（守望者尖塔/分离教义/二象性/深渊机灵/晚星之主/…）。
        # 判据：**同一张 icon 被 ≥2 条 hasTitle 记录引用 ⇒ 视为占位，不可作称号图标**。
        # （全部真徽章两两不同——审计 78 条里仅这两组共享，且组内 seal_node 图标互异。）
        record_icon_count: dict[str, int] = {}
        for _rid, _blob in connection.execute("SELECT id, json FROM DestinyRecordDefinition"):
            try:
                _def = json.loads(_blob)
            except (TypeError, ValueError):
                continue
            if not ((_def.get("titleInfo") or {}).get("hasTitle")):
                continue
            _icon = ((_def.get("displayProperties") or {}).get("icon") or "").strip()
            if _icon:
                record_icon_count[_icon] = record_icon_count.get(_icon, 0) + 1

        catalog: list[dict[str, Any]] = []
        for rid, blob in connection.execute("SELECT id, json FROM DestinyRecordDefinition"):
            try:
                definition = json.loads(blob)
            except (TypeError, ValueError):
                continue
            title_info = definition.get("titleInfo") or {}
            if not title_info.get("hasTitle"):
                continue
            display = definition.get("displayProperties") or {}
            title = ((title_info.get("titlesByGender") or {}).get("Male") or "").strip()
            seal = (display.get("name") or "").strip()
            if not title:
                # 少数镀金追踪记录 titleInfo 有名但 titlesByGender 为空 —— 跳过
                continue
            record_hash = to_unsigned_hash(rid)
            # ---- 图标（2026-09-24 修正优先级）----
            # ★ 封印徽章 = **封印展示节点的图标**（该节点用 completionRecordHash 唯一
            #   指向本称号记录），这是游戏内真正显示的证章，优先级最高。
            #   2026-09-24 实测：梦境战士/弑神者/门徒刺客/光影后裔 等突袭称号的
            #   `title record displayProperties.icon` 是「突袭 logo / 白色水印占位图」
            #   （0.7~10KB，近全白），真徽章在封印节点上（55~74KB 金色盾牌）。
            #   旧逻辑 record 优先 ⇒ 这些突袭称号显示成突袭 logo（用户反馈的 bug）。
            # ① 封印节点图标（completionRecordHash → 节点）
            # ② title record 自身的 displayProperties.icon（非共享时可信；
            #    共享（≥2 条引用）的是 Bungie 占位图，见下方注释）
            # ③ 按封印名匹配到的展示节点图标
            # ④ 按称号名匹配到的展示节点图标
            # ⑤ children.records 里挂着本记录的展示节点图标
            # ⚠️ 实测（探针 _probe_t4）：101 条 hasTitle 记录里 43 条 hasIcon=False 且
            #    icon 为空，其中 26 条非镀金 → Bungie 侧**确实没有**这张「称号图标」
            #    （record 上没有、任何节点上也没有），必然落到 ①/③。这是规格允许的退路。
            record_icon = display.get("icon") or ""
            # record 图标被多条称号记录共享 ⇒ Bungie 侧的占位图（见上方注释），不可信
            record_icon_shared = (
                bool(record_icon) and record_icon_count.get(record_icon, 0) >= 2
            )
            seal_node_icon = node_icon_by_completion.get(record_hash) or ""
            seal_name_icon = node_icon_by_name.get(seal) or ""
            title_name_icon = node_icon_by_name.get(title) or ""
            parent_node_icon = node_icon_by_record.get(record_hash) or ""
            if seal_node_icon:
                icon, icon_source = seal_node_icon, "seal_node"
            elif record_icon and not record_icon_shared:
                icon, icon_source = record_icon, "record"
            elif seal_name_icon:
                icon, icon_source = seal_name_icon, "node_by_seal"
            elif title_name_icon:
                icon, icon_source = title_name_icon, "node_by_title"
            elif parent_node_icon:
                icon, icon_source = parent_node_icon, "node_by_record"
            elif record_icon:
                icon, icon_source = record_icon, "record_shared_fallback"
            else:
                icon, icon_source = "", "none"
            # 分类：先按封印名落树；封印名为空（少数镀金/老记录）再按称号名落树；
            # 两棵树都没命中 → 归入现有（宁可少分不可错分）。
            # ⚠️ 为什么不改成「按 completionRecordHash 落树」：同一个称号名在两棵树里
            #    都挂着封印（如 征服者 / 天下无双 / 不羁者 —— 现有树有新赛季版本、
            #    传承树留着旧版本），按记录落树会让**同一个称号同时出现在两个区块**
            #    （实测 78 → 81，多出 3 条重复）。按名字落树是稳定的一对一。
            if seal:
                legacy = seal not in current_seals and seal in legacy_seals
            elif title:
                legacy = title not in current_seals and title in legacy_seals
            else:
                legacy = False
            # 游戏内序号：① 本记录 ← 封印节点 completionRecordHash（可证关联）
            #            ② 本树（按分类结果选）里按封印名 / 称号名匹配到的节点
            # 只查**本树**：跨树取序号会把另一棵树的位序搬到本区块里（实测「钢铁匠人」
            # 的记录只挂在传承树的黑色军武节点上，跨树取到序号 33 后插进现有区块中段，
            # 看着像乱序）。定位不到就排到本区块末尾，并记 warning 便于复查。
            index = order_by_record.get((legacy, record_hash))
            if index is None:
                index = order_by_node_name.get((legacy, seal))
            if index is None:
                index = order_by_node_name.get((legacy, title))
            catalog.append(
                {
                    "hash": record_hash,
                    "title": title,
                    "seal": seal,
                    "seal_label": _seal_label(title, seal, node_name_by_completion.get(record_hash, "")),
                    "icon": icon,
                    "icon_source": icon_source,
                    "legacy": legacy,
                    "order": _ORDER_UNKNOWN if index is None else index,
                    "gilding": bool(definition.get("forTitleGilding")),
                }
            )
    finally:
        connection.close()

    # 同名去重：优先保留非镀金版本；同为非镀金时优先保留带图标的那个
    best: dict[tuple[str, bool], dict[str, Any]] = {}
    for entry in catalog:
        key = (entry["title"], entry["legacy"])
        current = best.get(key)
        if current is None:
            best[key] = entry
            continue
        if current["gilding"] and not entry["gilding"]:
            best[key] = entry
        elif current["gilding"] == entry["gilding"] and not current["icon"] and entry["icon"]:
            best[key] = entry
    # ★ 排序 = 游戏内顺序（两棵树的 children 顺序），**不再**按完成度/名称排
    out = sorted(best.values(), key=lambda e: (e["legacy"], e["order"], e["title"]))
    sources: dict[str, int] = {}
    for entry in out:
        sources[entry["icon_source"]] = sources.get(entry["icon_source"], 0) + 1
    fallback = [e["title"] for e in out if e["icon_source"] != "record"]
    logger.info(
        f"[gear] 称号目录构建完成 | 现有={sum(1 for e in out if not e['legacy'])} "
        f"传承={sum(1 for e in out if e['legacy'])} | 图标来源={sources}"
    )
    if fallback:
        # 这些称号的 title record 没有图标，按规格退到封印展示节点图 —— 名单固定可复查
        logger.info(f"[gear] 称号图标走展示节点退路（{len(fallback)} 个）：{'、'.join(fallback)}")
    unmapped = [e["title"] for e in out if e["order"] >= _ORDER_UNKNOWN]
    if unmapped:
        logger.warning(
            f"[gear] {len(unmapped)} 个称号在两棵展示树里定位不到序号（排在区块末尾）："
            f"{'、'.join(unmapped)}"
        )
    return out


async def load_title_catalog() -> list[dict[str, Any]]:
    """全部称号定义，顺序 = 游戏内称号列表顺序。

    字段：``{hash, title, seal, seal_label, icon, icon_source, legacy, order, gilding}``
    —— ``icon_source`` 记录图标取自哪一级（seal_node / record / node_by_seal /
    node_by_title / node_by_record / none），排查「图标不对」时看日志即可定位。
    ``seal_label`` = 卡片上「封印名」用的显示名（封印节点名优先，record 名兜底）。
    """
    return await _cached(_TITLE_CACHE, _build_title_catalog)


def build_title_view(
    catalog: list[dict[str, Any]], records: dict[int, dict[str, Any]]
) -> dict[str, Any]:
    """把称号目录与账号 Records 合成卡片需要的两段列表。

    · 已获得：``state & 1``（RecordState.Redeemed）
    · 进度：``objectives[0].progress / completionValue``（900 没有
      objectiveProgress 字段，进度只能从 objectives 取）
    · 已获得显示满分（N/N），未获得显示真实进度（M/N）
    · 顺序：**沿用 catalog 的顺序 = 游戏内称号列表顺序**（用户 2026-09-23 要求）。
      以前这里按 (未获得, -完成度, 名称) 重排，会让卡片顺序和游戏里对不上 —— 去掉。
    """
    current: list[dict[str, Any]] = []
    legacy: list[dict[str, Any]] = []
    for entry in catalog:
        record = records.get(to_unsigned_hash(entry["hash"]))
        if record is None:
            # 没有这条 record 的档案（老账号 / 记录被清理）→ 按未获得、进度 0 展示
            state, progress, total = 0, 0, 0
        else:
            state = int(record.get("state") or 0)
            objectives = record.get("objectives") or []
            first = objectives[0] if objectives else {}
            progress = int(first.get("progress") or 0)
            total = int(first.get("completionValue") or 0)
        owned = bool(state & 1)
        if owned:
            progress = total or progress
        item = {
            "hash": entry["hash"],
            "title": entry["title"],
            "seal": entry.get("seal_label") or entry["seal"] or "—",
            "icon": entry["icon"],
            "owned": owned,
            "progress": progress,
            "total": total,
            "text": f"{progress}/{total}" if total else str(progress),
            "pct": round(progress * 100 / total) if total else 0,
        }
        (legacy if entry["legacy"] else current).append(item)

    return {
        "current": current,
        "legacy": legacy,
        "owned_total": sum(1 for i in current + legacy if i["owned"]),
        "total": len(current) + len(legacy),
    }
