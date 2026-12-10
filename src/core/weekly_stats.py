# -*- coding: utf-8 -*-
"""新一批指令的数据构建器：/周常 /红框 /热力图 /PVP /配装 /护甲。

与 `player_stats.py` 同源同风格（那里已 1000+ 行，本模块承接新指令，避免互相打架）：
· 每个 `build_*_card_data()` 返回 **模板可直接渲染** 的字典；
· 图片一律走 `image_cache` → `Path(...).as_uri()`（file:// 页面配 file:// 图）；
· 任何数据源缺失都给空值让模板隐藏该区块，**不做占位兜底**。
"""
from __future__ import annotations

import asyncio
import calendar
import re
import time
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Any

from nonebot.log import logger

from core import bungie_api, image_cache, img_renderer, manifest_db
from core.player_stats import (
    _base_card,
    _entry_value,
    _fmt_float,
    _fmt_int,
    build_player_banner,
    fmt_rel,
)

BJT = timezone(timedelta(hours=8))

# 周常窗口：北京时间（UTC+8）周三 01:00 刷新（与 Bungie 每周重置同刻）
WEEKLY_RESET_WEEKDAY = 2  # Monday=0 → Wednesday=2
WEEKLY_RESET_HOUR = 1

_PGCR_CONCURRENCY = 12

# 红框（塑形）相关：DestinySocketCategoryDefinition 里「塑形」类别的显示名特征
_RED_FRAME_CATEGORY_HINTS = ("塑形", "深视", "图样")


def _now_bjt() -> datetime:
    return datetime.now(BJT)


def weekly_window(now: datetime | None = None) -> tuple[datetime, datetime]:
    """返回本周周常窗口 (start, end)：周三 01:00 BJT → 下周三 01:00 BJT。"""
    moment = (now or _now_bjt()).astimezone(BJT)
    # 本周三 01:00
    start = (moment - timedelta(days=moment.weekday() - WEEKLY_RESET_WEEKDAY)).replace(
        hour=WEEKLY_RESET_HOUR, minute=0, second=0, microsecond=0
    )
    if moment < start:  # 周一/周二还没到本周三 → 窗口是上周三起
        start -= timedelta(days=7)
    return start, start + timedelta(days=7)


def _parse_utc(raw: Any) -> datetime | None:
    if not raw:
        return None
    text = str(raw).strip()
    if text.endswith("Z"):
        text = text[:-1] + "+00:00"
    try:
        parsed = datetime.fromisoformat(text)
    except ValueError:
        return None
    return parsed if parsed.tzinfo else parsed.replace(tzinfo=timezone.utc)


def _split_difficulty(name: str) -> tuple[str, str]:
    """``克洛塔的末日: 传说`` → ``('克洛塔的末日', '传说')``（无冒号则难度为空）。"""
    for sep in ("：", ":"):
        if sep in name:
            base, _, suffix = name.rpartition(sep)
            if base.strip():
                return base.strip(), suffix.strip()
    return name.strip(), ""


async def _activity_rows(
    entries: list[dict[str, Any]], membership_id: str, label: str
) -> list[dict[str, Any]]:
    """把窗口内的活动条目聚成「一行一个副本」：名称 + 难度 + 完成次数 + 封面。

    完成判定（用户规格）：逐条拉 PGCR，找 membershipId 匹配自己的 entry，
    ``values.completed.basic.value == 1`` 才算本周完成。PGCR 拉不到时
    退回活动历史自带的 ``values.completed``（宁可少算也不多算：只有 PGCR
    明确给出 completed=1 或历史明确 completed=1 才计数）。
    """
    by_hash: dict[int, dict[str, Any]] = {}
    for entry in entries:
        details = entry.get("activityDetails") or {}
        activity_hash = int(details.get("referenceId") or details.get("directorActivityHash") or 0)
        if not activity_hash:
            continue
        row = by_hash.setdefault(
            activity_hash,
            {"hash": activity_hash, "name": "", "difficulty": "", "count": 0,
             "cover": "", "pending": []},
        )
        row["pending"].append(entry)

    # 先补齐定义（一次批量取，避免逐条查库）
    if by_hash:
        try:
            definitions = await manifest_db.get_definitions(
                "DestinyActivityDefinition", list(by_hash)
            )
        except Exception as exc:  # noqa: BLE001
            logger.warning(f"[{label}] 活动定义批量取失败 | {exc}")
            definitions = {}
        for activity_hash, row in by_hash.items():
            definition = definitions.get(activity_hash) or {}
            props = definition.get("displayProperties") or {}
            name = str(props.get("name") or "").strip()
            if not name:
                name = f"活动 {activity_hash}"
            base, difficulty = _split_difficulty(name)
            row["name"] = base
            row["difficulty"] = difficulty
            row["cover"] = definition.get("pgcrImage") or ""

    # 逐条 PGCR 校验完成
    sem = asyncio.Semaphore(_PGCR_CONCURRENCY)

    async def _check(entry: dict[str, Any]) -> bool:
        instance = str((entry.get("activityDetails") or {}).get("instanceId") or "")
        if instance:
            async with sem:
                report = await bungie_api.get_pgcr(instance)
            if report:
                for item in report.get("entries") or []:
                    player = item.get("player") or {}
                    info = player.get("destinyUserInfo") or {}
                    if str(info.get("membershipId") or "") == str(membership_id):
                        value = ((item.get("values") or {}).get("completed") or {}).get("basic")
                        return int((value or {}).get("value") or 0) == 1
                return False
        value = ((entry.get("values") or {}).get("completed") or {}).get("basic")
        return int((value or {}).get("value") or 0) == 1

    for row in by_hash.values():
        results = await asyncio.gather(*(_check(e) for e in row["pending"]))
        row["count"] = sum(1 for ok in results if ok)
        logger.info(
            f"[{label}] {row['name']}{'·' + row['difficulty'] if row['difficulty'] else ''} "
            f"| 本周候选 {len(row['pending'])} 条 | 完成 {row['count']} 次"
        )

    rows = [r for r in by_hash.values() if r["count"] > 0]
    # 封面落本地（file://）
    covers = [r["cover"] for r in rows if r["cover"]]
    cover_map = await image_cache.ensure_many(covers, image_cache.KIND_ACTIVITIES) if covers else {}
    for row in rows:
        local = cover_map.get(row["cover"]) if row["cover"] else None
        row["cover_src"] = Path(local).as_uri() if local else ""
    rows.sort(key=lambda r: (r["name"], r["difficulty"]))
    return rows


async def _character_infos(
    membership_type: int, membership_id: str, access_token: str = ""
) -> list[dict[str, Any]]:
    """组件 200：角色列表 [{id, class_label, light, emblem, last_played}]，按最近游玩排序。"""
    response = await bungie_api._get_json(
        f"/Destiny2/{membership_type}/Profile/{membership_id}/?components=200", access_token
    )
    chars = (response.get("characters") or {}).get("data") or {}
    out = []
    for cid, block in chars.items():
        out.append(
            {
                "id": str(cid),
                "class_label": _class_label(block),
                "light": int(block.get("light") or 0),
                "emblem": str(block.get("emblemPath") or ""),
                "last_played": str(block.get("dateLastPlayed") or ""),
            }
        )
    out.sort(key=lambda c: c["last_played"], reverse=True)
    return out


async def _build_weekly_window(
    membership_type: int,
    membership_id: str,
    display_name: str,
    access_token: str,
    weeks_back: int,
) -> dict[str, Any]:
    """核心：组装某周（周三 01:00 BJT 起）完成的突袭 / 地牢，**按角色分组**。

    数据源：每个角色各自的活动历史（mode=4 突袭 / mode=82 地牢）→ 角色内按
    instanceId 去重 → 只留窗口内的 → 逐条 PGCR 校验 completed=1 → 按 activityHash 分组。

    ``weeks_back``：把窗口整体前移 N 周（0=本周）。
    """
    started = time.perf_counter()
    window_start, window_end = weekly_window()
    if weeks_back:
        shift = timedelta(days=7 * int(weeks_back))
        window_start, window_end = window_start - shift, window_end - shift

    banner, chars = await asyncio.gather(
        build_player_banner(membership_type, membership_id, display_name, access_token),
        _character_infos(membership_type, membership_id, access_token),
    )

    async def _char_history(cid: str, mode: int) -> list[dict[str, Any]]:
        try:
            return await bungie_api.get_activity_history(
                membership_type, membership_id, [cid], access_token, mode=mode
            )
        except Exception as exc:  # noqa: BLE001
            logger.warning(f"[周常] 活动历史拉取失败 | char={cid} mode={mode} | {exc}")
            return []

    def _in_window(entries: list[dict[str, Any]]) -> list[dict[str, Any]]:
        seen: set[str] = set()
        picked: list[dict[str, Any]] = []
        for entry in entries:
            instance = str((entry.get("activityDetails") or {}).get("instanceId") or "")
            if instance and instance in seen:
                continue
            if instance:
                seen.add(instance)
            moment = _parse_utc(entry.get("period"))
            if moment and window_start <= moment < window_end:
                picked.append(entry)
        return picked

    sections: list[dict[str, Any]] = []
    total_raid_kinds = 0
    total_dungeon_kinds = 0
    total_clears = 0
    for index, char in enumerate(chars):
        raid_raw, dungeon_raw = await asyncio.gather(
            _char_history(char["id"], bungie_api.MODE_RAID),
            _char_history(char["id"], bungie_api.MODE_DUNGEON),
        )
        raids, dungeons = await asyncio.gather(
            _activity_rows(_in_window(raid_raw), membership_id, f"周常-突继-{index}"),
            _activity_rows(_in_window(dungeon_raw), membership_id, f"周常-地牢-{index}"),
        )
        clears = sum(r["count"] for r in raids) + sum(d["count"] for d in dungeons)
        emblem_local = None
        if char["emblem"]:
            emblem_map = await image_cache.ensure_many([char["emblem"]], image_cache.KIND_EMBLEMS)
            emblem_local = emblem_map.get(char["emblem"])
        sections.append(
            {
                "class_label": char["class_label"],
                "light": char["light"],
                "emblem_src": Path(emblem_local).as_uri() if emblem_local else "",
                "raids": raids,
                "dungeons": dungeons,
                "raid_count": len(raids),
                "dungeon_count": len(dungeons),
                "clears": clears,
            }
        )
        total_raid_kinds += len(raids)
        total_dungeon_kinds += len(dungeons)
        total_clears += clears

    now = _now_bjt()
    remain = window_end - now
    days, seconds = divmod(max(0, int(remain.total_seconds())), 86400)
    hours = seconds // 3600
    if weeks_back:
        refresh_text = f"补看 {weeks_back} 周前（{window_start:%m-%d} ~ {window_end:%m-%d}）"
    else:
        refresh_text = f"距下次刷新 {days} 天 {hours} 小时"

    chips = [
        f"突袭 {total_raid_kinds} 个",
        f"地牢 {total_dungeon_kinds} 个",
        f"共 {total_clears} 次通关",
    ]
    data = _base_card(
        banner,
        f"本周完成的突袭和地牢 · {window_start:%m-%d} 至 {window_end:%m-%d}",
        chips,
        refresh_text,
    )
    data.update(
        {
            "sections": sections,
            "raid_count": total_raid_kinds,
            "dungeon_count": total_dungeon_kinds,
            "total_clears": total_clears,
            "refresh_text": refresh_text,
            "win_start": window_start,
            "win_end": window_end,
            "text_fallback": (
                f"本周（{window_start:%m-%d} ~ {window_end:%m-%d}）完成："
                f"突袭 {total_raid_kinds} 个 / 地牢 {total_dungeon_kinds} 个，共 {total_clears} 次"
            ),
        }
    )
    logger.info(
        f"[周常] 组装完成 | 角色 {len(sections)} | 突袭 {total_raid_kinds} | 地牢 {total_dungeon_kinds} | "
        f"窗口 {window_start:%F %H:%M} ~ {window_end:%F %H:%M} | 耗时={time.perf_counter() - started:.1f}s"
    )
    return data


async def build_weekly_card_data(
    membership_type: int,
    membership_id: str,
    display_name: str = "",
    access_token: str = "",
    weeks_back: int = 0,
) -> dict[str, Any]:
    """`/周常`：本周（周三 01:00 BJT 起）完成的突袭 / 地牢，**按角色分组**。

    ⚠️ 兜底（2026-09-24 修复「图片全 0 显得像坏了」）：本周窗口内 0 完成、
    但上周有完成时，自动退回展示**上周**数据并明确标注「本周暂无·显示上周」，
    避免一张全是 0 的卡让用户以为模块挂了。两周都空才真返回全 0。
    """
    data = await _build_weekly_window(
        membership_type, membership_id, display_name, access_token, weeks_back
    )
    if weeks_back == 0 and data.get("total_clears", 0) == 0:
        last = await _build_weekly_window(
            membership_type, membership_id, display_name, access_token, 1
        )
        if last.get("total_clears", 0) > 0:
            ws, we = last["win_start"], last["win_end"]
            data = last
            data["subtitle"] = f"上周完成的突袭和地牢 · {ws:%m-%d} 至 {we:%m-%d}（本周暂无）"
            data["chips"] = [f"突袭 {data['raid_count']} 个", f"地牢 {data['dungeon_count']} 个",
                             f"共 {data['total_clears']} 次通关", "本周暂无·显示上周"]
            data["refresh_text"] = "本周暂无完成，已显示上周"
            data["footer_right"] = "WEEKLY · last week"
            data["text_fallback"] = (
                f"本周暂无突袭/地牢完成；上周（{ws:%m-%d} ~ {we:%m-%d}）完成："
                f"突袭 {data['raid_count']} 个 / 地牢 {data['dungeon_count']} 个，共 {data['total_clears']} 次"
            )
            logger.info("[周常] 本周 0 完成 → 兜底展示上周数据")
    return data


# ===========================================================================
# 二、/红框 —— 图样进度（DestinyRecordDefinition「深视共振萃取」记录，账号级）
# ===========================================================================
# 取证结论（2026-09-23 探针定论）：
# · 物品侧（组件 305/309）只有「当前背包里的红框武器」才有萃取进度，且该账号
#   此刻背包里没有红框武器 → 永远空；
# · 图样进度的账号级真身在 **DestinyRecordDefinition**：description 含
#   「深视共振萃取」的记录（175 条），displayProperties.name = 武器名、icon = 武器图标，
#   objectives[0] = 提取进度（progress/completionValue），state 位 1 = 图样已解锁。
_PATTERN_DESC = "深视共振萃取"

# 六维属性 hash（全游戏稳定值，取自 DestinyStatDefinition）
# ⚠️ 中文标签在 Bungie 的 Frontiers 版本里**改过**：2026-09-24 实测
#    DestinyStatDefinition.displayProperties.name 现在是
#    武器 / 生命值 / 职业 / 手雷 / 超能 / 近战（旧一轮写成机动/韧性/恢复/纪律/智慧/力量）。
#    /护甲 已经改成直接从 DestinyStatDefinition 取名字（见 core/armor_search.py），
#    这里保留一份同步后的中文兜底，只服务于 /配装 /仓库搜索 的老路径。
ARMOR_STAT_HASHES: tuple[tuple[int, str], ...] = (
    (2996146975, "武器"),
    (392767087, "生命值"),
    (1943323491, "职业"),
    (1735777505, "手雷"),
    (144602215, "超能"),
    (4244567218, "近战"),
)

# 装备槽位 bucketHash（来自角色装备组件 205，全游戏稳定值）
BUCKET_KINETIC = 1498876634
BUCKET_ENERGY = 2465295065
BUCKET_POWER = 953998645
BUCKET_HELMET = 3448274439
BUCKET_GAUNTLETS = 3551918588
BUCKET_CHEST = 14239492
BUCKET_LEGS = 20886954
BUCKET_CLASS = 1585787867
BUCKET_SUBCLASS = 3284755031  # 职业分支（/配装 分支/技能行）


def _scan_pattern_records() -> list[dict[str, Any]]:
    """扫 Manifest：description 含「深视共振萃取」的图样记录（同步，本地库）。

    返回 [{hash(无符号), name, icon}]；数据库不在位给 []。
    """
    import sqlite3

    from core.manifest_db import manifest_db_path

    db_path = manifest_db_path()
    if db_path is None:
        return []
    connection = sqlite3.connect(f"file:{db_path.as_posix()}?mode=ro", uri=True)
    try:
        rows = connection.execute(
            "SELECT id, json FROM DestinyRecordDefinition "
            "WHERE json LIKE '%深视共振萃取%'"
        ).fetchall()
    finally:
        connection.close()
    out: list[dict[str, Any]] = []
    for rid, rjson in rows:
        definition = json_loads(rjson)
        props = definition.get("displayProperties") or {}
        name = str(props.get("name") or "").strip()
        if not name:
            continue
        out.append(
            {
                "hash": int(rid) & 0xFFFFFFFF,
                "name": name,
                "icon": str(props.get("icon") or "").strip(),
            }
        )
    return out


def json_loads(text: str) -> dict[str, Any]:
    import json

    return json.loads(text)


def _weapon_meta_by_names(names: list[str]) -> dict[str, dict[str, str]]:
    """从 item_name_index 窄表查武器品质/类型（X-2：红框格子要显示「自动步枪」等）。"""
    import sqlite3

    from core.manifest_db import INDEX_TABLE, manifest_db_path

    db_path = manifest_db_path()
    if db_path is None or not names:
        return {}
    connection = sqlite3.connect(f"file:{db_path.as_posix()}?mode=ro", uri=True)
    out: dict[str, dict[str, str]] = {}
    try:
        unique = sorted(set(names))
        for i in range(0, len(unique), 100):
            chunk = unique[i : i + 100]
            placeholders = ",".join("?" * len(chunk))
            for name, tier, type_display in connection.execute(
                f"SELECT name, tier, type_display FROM {INDEX_TABLE} "
                f"WHERE name IN ({placeholders})",
                chunk,
            ):
                out[str(name)] = {"tier": str(tier or ""), "type": str(type_display or "")}
    finally:
        connection.close()
    return out


def _rf_group_of(source: str, kind: str, tier: str) -> tuple[str, str]:
    """X-2：来源归一化成参考图口径的分组（返回 组名, 组类别）。

    · 异域武器（kind=exotic 或 tier=异域）→ 单一「异域任务」组（参考图 14/14 大组）；
    · 世界掉落 → 「世界掉落系列」；「仄的永恒宝藏窖藏」→ 30周年纪念DLC（参考图口径）；
    · 战役/资料片巡逻区 → 「XX DLC」；「XX赛季活动」→「XX赛季」；
    · 副本/地牢剥掉「突袭/地牢」后缀与引号（「救赎花园」突袭 → 救赎花园）。
    """
    src = (source or "").strip()
    if kind == "exotic" or tier == "异域":
        return "异域任务", "exotic"
    if kind == "world":
        return "世界掉落系列", "world"
    if "宝藏窖藏" in src:
        return "30周年纪念DLC", "campaign"
    if src.startswith("泉源首领"):
        return "邪姬魅影DLC", "campaign"
    if src.startswith("探索"):
        area_map = {
            "苍白之心": "终焉之形DLC",
            "王座世界": "邪姬魅影DLC",
            "内欧姆那": "光陨之秋DLC",
            "开普勒": "宿命边缘DLC",
        }
        area = src[2:]
        return area_map.get(area, f"{area}DLC"), "campaign"
    if src.endswith("战役"):
        return f"{src[:-2]}DLC", "campaign"
    if "期间完成赛季活动" in src:
        match = re.search(r"在(.+?)期间", src)
        if match:
            return match.group(1), "season"
    if src.endswith("赛季活动"):
        return src[:-2], "season"
    name = src
    for quote in ("「", "」", "\u201c", "\u201d"):
        name = name.replace(quote, "")
    if name.startswith("地牢"):
        name = name[2:]
    if name.startswith("异域任务"):
        return "异域任务", "exotic"
    if name.endswith("突袭") or name.endswith("地牢"):
        name = name[:-2]
    return name or "其他来源", kind or "other"


def _load_red_frame_sources() -> dict[str, dict[str, str]]:
    """读 config/data/red_frame_sources.json（武器名 → {source, kind}）。"""
    from core import config

    for candidate in (
        Path(config.CONFIG_DIR) / "data" / "red_frame_sources.json",
        Path(config.CONFIG_DIR) / "red_frame_sources.json",
    ):
        if not candidate.is_file():
            continue
        try:
            raw = json_loads(candidate.read_text(encoding="utf-8"))
        except Exception as exc:  # noqa: BLE001
            logger.warning(f"[红框] 来源映射读取失败 | {candidate} | {exc}")
            continue
        weapons = raw.get("weapons") or {}
        if isinstance(weapons, dict):
            return weapons
    return {}


async def build_red_frame_card_data(
    membership_type: int, membership_id: str, display_name: str = "", access_token: str = ""
) -> dict[str, Any]:
    """`/红框`：全部武器图样的提取进度（账号级，来自 900 Records 组件）。"""
    started = time.perf_counter()
    banner, records, patterns = await asyncio.gather(
        build_player_banner(membership_type, membership_id, display_name, access_token),
        bungie_api.get_records_detail(membership_type, membership_id, access_token=access_token),
        asyncio.to_thread(_scan_pattern_records),
    )
    if not patterns:
        logger.warning("[红框] Manifest 里没有图样记录，卡片留空")

    icons = [p["icon"] for p in patterns if p["icon"]]
    icon_map = (
        await image_cache.ensure_many(sorted(set(icons)), image_cache.KIND_ICONS)
        if icons
        else {}
    )

    # 来源映射（本地 JSON；取证结论：Manifest 不含锻造来源字段，见 _gen_rf_sources.py）
    sources = _load_red_frame_sources()
    meta_map = await asyncio.to_thread(
        _weapon_meta_by_names, [p["name"] for p in patterns]
    )

    frames: list[dict[str, Any]] = []
    for pattern in patterns:
        # get_records_detail 返回 {int_hash: entry}；双写法都查防键型漂移
        entry = records.get(pattern["hash"]) or records.get(str(pattern["hash"])) or {}
        state = int(entry.get("state") or 0)
        objectives = entry.get("objectives") or []
        first = objectives[0] if objectives else {}
        progress = int(first.get("progress") or 0)
        target = int(first.get("completionValue") or 0)
        done = bool(state & 1) or (bool(objectives) and all(bool(o.get("complete")) for o in objectives))
        if not target and not done:
            continue  # 定义或玩家侧都没有可展示的进度（不该出现，防御）
        local = icon_map.get(pattern["icon"]) if pattern["icon"] else None
        info = sources.get(pattern["name"]) or {}
        meta = meta_map.get(pattern["name"]) or {}
        # v4 JSON 已烘入 starside 参考图口径分组（group/gkind）；旧数据走 _rf_group_of 兜底
        fb_name, fb_kind = _rf_group_of(
            str(info.get("source") or ""), str(info.get("kind") or "season"), meta.get("tier", "")
        )
        group_name = str(info.get("group") or "") or fb_name
        group_kind = str(info.get("gkind") or "") or fb_kind
        frames.append(
            {
                "name": pattern["name"],
                "pct": 100 if done else min(100, round(progress * 100 / target) if target else 0),
                "text": f"{progress}/{target}",
                "done": done,
                "icon_src": Path(local).as_uri() if local else "",
                "type": meta.get("type") or "",
                "source": str(info.get("source") or "其他来源"),
                "group": group_name,
                "kind": group_kind,
                "sub": str(info.get("sub_group") or ""),
            }
        )

    # 分组顺序：突袭 → 地牢 → 异域任务 → 仄出售 → 资料片 → 赛季 → 活动 → 世界
    kind_order = {
        "raid": 0, "dungeon": 1, "exotic": 2, "xur": 3, "campaign": 4,
        "activity": 5, "season": 6, "world": 7, "other": 8,
    }

    def _sort_key(f: dict[str, Any]) -> tuple:
        return (
            kind_order.get(f["kind"], 3), f["group"], f["sub"],
            f["done"], 0 if f["done"] else -f["pct"], f["name"],
        )

    frames.sort(key=_sort_key)
    groups: list[dict[str, Any]] = []
    for f in frames:
        if not groups or groups[-1]["name"] != f["group"]:
            groups.append(
                {
                    "name": f["group"], "kind": f["kind"], "done": 0,
                    "frames": [],  # 组内全量（进度统计用）
                    "sections": [{"name": f["sub"], "frames": []}],  # 小节（仄出售内分组）
                }
            )
        g = groups[-1]
        sec = g["sections"][-1]
        if sec["name"] != f["sub"]:
            sec = {"name": f["sub"], "frames": []}
            g["sections"].append(sec)
        sec["frames"].append(f)
        g["frames"].append(f)
        g["done"] += 1 if f["done"] else 0
    for g in groups:
        g["all_done"] = g["done"] == len(g["frames"])

    done_count = sum(1 for f in frames if f["done"])
    data = _base_card(
        banner,
        f"进行中 {len(frames) - done_count} / 已完成 {done_count}",
        [f"图样 {len(frames)} 把", f"已完成 {done_count}", f"来源 {len(groups)} 组"],
        "红框武器 · 深视萃取",
    )
    data.update(
        {
            "groups": groups,
            "total": len(frames),
            "done_count": done_count,
            "text_fallback": (
                f"红框图样：共 {len(frames)} 把，已完成 {done_count}，"
                f"进行中 {len(frames) - done_count}"
            ),
        }
    )
    logger.info(
        f"[红框] 组装完成 | 图样 {len(frames)} | 已完成 {done_count} "
        f"| 耗时={time.perf_counter() - started:.1f}s"
    )
    return data


# ===========================================================================
# 三、/红框获取 —— 本地指南 JSON（config/data/red_frame_guide.json，可手工维护）
# ===========================================================================
def load_red_frame_guide(name: str) -> dict[str, Any] | None:
    """读本地指南 JSON；无该武器返回 None（插件据此提示「暂未收录」）。"""
    from core import config

    for candidate in (
        Path(config.CONFIG_DIR) / "data" / "red_frame_guide.json",
        Path(config.CONFIG_DIR) / "red_frame_guide.json",
    ):
        if not candidate.is_file():
            continue
        try:
            guide = json_loads(candidate.read_text(encoding="utf-8"))
        except Exception as exc:  # noqa: BLE001
            logger.warning(f"[红框获取] 指南 JSON 读取失败 | {candidate} | {exc}")
            continue
        entry = guide.get(name.strip())
        if entry:
            # 生成器可能带冗余前缀 / 与 source 重复的首步 —— 这里统一清洗
            source = str(entry.get("source") or "").strip().removeprefix("来源：").strip()
            steps = []
            for raw in (entry.get("steps") or []):
                text = str(raw).strip()
                if not text or text.startswith("获取来源"):
                    continue  # 来源由 chips / 首步统一表达，不重复
                if text in steps:
                    continue
                steps.append(text)
            if not steps and source:
                steps = [f"完成「{name.strip()}」的红框（深视）提取"]
            if steps:
                steps.insert(0, f"获取来源：{source}" if source else "获取来源：见游戏内收藏")
            if steps and source:
                return {"name": name.strip(), "source": source, "steps": steps}
    return None


def build_red_frame_guide_data(name: str) -> dict[str, Any] | None:
    """`/红框获取`：本地指南 JSON → 时间线卡（无玩家名片，静态卡）。"""
    entry = load_red_frame_guide(name)
    if not entry:
        return None
    steps = [
        {"no": f"{i:02d}", "text": text}
        for i, text in enumerate(entry["steps"], start=1)
    ]
    return {
        "title": f"红框获取 · {entry['name']}",
        "subtitle": "红框武器获取指南",
        "chips": [f"来源：{entry['source']}", f"共 {len(steps)} 步"],
        "screenshot_src": "",
        "steps": steps,
        "footer_left": "机灵大哥 · 手工维护指南",
        "footer_right": "RED FRAME · guide",
        "text_fallback": (
            f"{entry['name']} 获取途径（{entry['source']}）："
            + "；".join(f"{s['no']}. {s['text']}" for s in steps)
        ),
    }


# ===========================================================================
# 四、/热力图 —— 最近 12 个月（每月一个独立区域，口径 = 游玩时长 timePlayedSeconds）
# ===========================================================================
def _heatmap_level(hours: float) -> int:
    """按**当日游玩时长**分 7 档（2026-09-27 从 5 档加档，用户要求更好区分）：

        0h 灰 / (0,0.5] / (0.5,1] / (1,2] / (2,4] / (4,7] / >7 小时+

    颜色映射写死在 heatmap_card.html 的 ``hm-0 ~ hm-6``，改档位必须两边同步。
    """
    if hours <= 0:
        return 0
    if hours <= 0.5:
        return 1
    if hours <= 1:
        return 2
    if hours <= 2:
        return 3
    if hours <= 4:
        return 4
    if hours <= 7:
        return 5
    return 6


async def build_heatmap_card_data(
    membership_type: int, membership_id: str, display_name: str = "", access_token: str = ""
) -> dict[str, Any]:
    """`/热力图`：最近 12 个月逐日**游玩时长**，每月一个独立区域。

    12 个月的数据量远超 /生涯 共用的 `_all_activity_history`（8 页兜底），
    所以这里**单独翻页**：max_pages=16（4000 条/角色）+ stop_before 到窗口起点
    提前停翻，不动 /生涯 /PVP 的缓存行为。

    ★ 时长口径 = ``timePlayedSeconds``（**游玩**时长），与 /生涯 赛季墙同源。
      **不可**用 ``activityDurationSeconds``：它是活动实例的墙钟时长，突袭挂机 /
      长时间不结算的实例会飙到 100h+（实测单条目 494770s = 137h），按天求和会
      出现「一天 156 小时」这种不可能值（2026-09-24 探针定论）。
    """
    started = time.perf_counter()
    window_start = (today0 := _now_bjt().replace(hour=0, minute=0, second=0, microsecond=0)) - timedelta(days=365)
    character_ids = await bungie_api.get_character_ids(
        membership_type, membership_id, access_token
    )
    banner, entries = await asyncio.gather(
        build_player_banner(membership_type, membership_id, display_name, access_token),
        bungie_api.get_activity_history(
            membership_type,
            membership_id,
            character_ids,
            access_token,
            mode=None,
            max_pages=16,
            stop_before=window_start.strftime("%Y-%m-%d"),
        ),
    )
    today = today0

    per_day: dict[str, dict[str, float]] = {}
    seen_instance: set[str] = set()
    dup = 0
    for entry in entries:
        moment = _parse_utc(entry.get("period"))
        if moment is None:
            continue
        local = moment.astimezone(BJT).replace(hour=0, minute=0, second=0, microsecond=0)
        if local < window_start or local > today:
            continue
        # 历史接口会把同一实例重复返回（实测 2000 条里 88 条重复）⇒ 按 instanceId 去重，
        # 否则该天的时长/场次会被算了两次。
        iid = str((entry.get("activityDetails") or {}).get("instanceId") or "")
        if iid:
            if iid in seen_instance:
                dup += 1
                continue
            seen_instance.add(iid)
        bucket = per_day.setdefault(local.strftime("%Y-%m-%d"), {"count": 0, "seconds": 0.0})
        bucket["count"] += 1
        bucket["seconds"] += _entry_value(entry, "timePlayedSeconds")

    # 每个月 = 一个独立区域（周对齐月历块），升序排列（旧→新）。
    # 色深与"每月 N 小时"全部走**游玩时长**口径（用户 2026-09-24 要求）。
    months: list[dict[str, Any]] = []
    cursor = window_start.replace(day=1)
    while cursor <= today:
        month_days = calendar.monthrange(cursor.year, cursor.month)[1]
        days: list[dict[str, Any]] = []
        month_seconds = 0.0
        month_active = 0
        # 月首补空位，让 1 号落在正确的星期列（周一=0 … 周日=6）
        for _ in range(cursor.weekday()):
            days.append({"level": -2})
        for d in range(1, month_days + 1):
            day = cursor.replace(day=d)
            if day < window_start or day > today:
                days.append({"level": -2})  # 窗口外（月首尾多余格）留空占位
                continue
            bucket = per_day.get(day.strftime("%Y-%m-%d")) or {"count": 0, "seconds": 0.0}
            if bucket["count"]:
                month_active += 1
                month_seconds += bucket["seconds"]
            # 先四舍五入到展示用的小时数，再据此分档 —— 保证 tooltip 的
            # 「N.N 小时」与色阶永远一致（否则 4.04h 会显示 4.0 却落进 >4h 档）
            hours = round(bucket["seconds"] / 3600, 1)
            days.append(
                {
                    "level": _heatmap_level(hours),
                    "hours": hours,
                    "count": int(bucket["count"]),
                    "label": day.strftime("%m-%d"),
                }
            )
        while len(days) % 7:  # 尾部补齐成整周，保证网格方正
            days.append({"level": -2})
        months.append(
            {
                "label": cursor.strftime("%Y-%m"),
                "count": month_active,  # 该月活跃天数
                "total_hours": round(month_seconds / 3600, 1),
                "days": days,
            }
        )
        cursor = (cursor + timedelta(days=32)).replace(day=1)

    total_matches = int(sum(b["count"] for b in per_day.values()))
    active_days = sum(1 for b in per_day.values() if b["count"])
    total_hours = sum(b["seconds"] for b in per_day.values()) / 3600
    best_label = "—"
    if per_day:
        best_key, best = max(per_day.items(), key=lambda kv: kv[1]["seconds"])
        if best["seconds"]:
            best_dt = datetime.strptime(best_key, "%Y-%m-%d")
            best_label = f"{best_dt:%m-%d}（{best['seconds'] / 3600:.1f} 小时）"

    data = _base_card(
        banner,
        f"最近 12 个月 · 共 {total_hours:.0f} 小时",
        [f"游玩 {total_hours:.0f} 小时", f"活跃 {active_days} 天", f"最活跃 {best_label}"],
        "HEATMAP · 12mo",
    )
    data.update(
        {
            "rows": months,
            "weekdays": ["一", "二", "三", "四", "五", "六", "日"],
            "legend": ["0 小时", "7 小时+"],
            "text_fallback": (
                f"最近 12 个月：共 {total_hours:.0f} 小时，活跃 {active_days} 天，"
                f"总计 {_fmt_int(total_matches)} 场，最活跃 {best_label}"
            ),
        }
    )
    logger.info(
        f"[热力图] 组装完成 | {len(months)} 个月区 | 游玩 {total_hours:.0f}h | 活跃 {active_days} 天 "
        f"| 场次 {total_matches} | 条目 {len(entries)}（去重 {dup}） | 耗时={time.perf_counter() - started:.1f}s"
    )
    return data


# ===========================================================================
# 五、/PVP —— 熔炉竞技场生涯统计
# ===========================================================================
PVP_MODE = 5
# ★ 2026-09-25 性能实测优化：PGCR 拉取量 50 → 20。
#   下游三处消费全部只用 20：柱形图 PVP_CHART_GAMES=20、对局行 PVP_MATCH_LIMIT=20、
#   武器击杀窗口同批 20 ⇒ 原 50 里有 30 场（60%）从未被任何区块使用，纯属白拉。
#   改动后卡面「近 N 场」标签会自适应成「近 20 场」（f"近 {len(reports)} 场 …"），无需改模板。
#   ⚠️ 实测校正：重复查询时这 50 场多已命中 7 天 DB 缓存（生产 17:31 那次 50 场仅 0.67s），
#      所以本项主要省的是**首次查询/新对局**的冷拉取，对已缓存的重复查询收益很小。
PVP_RECENT = 20
PVP_CHART_GAMES = 20

# 最近对局明细（用户 2026-09-24 定稿版式）：每行最多显示几把武器 / 最多几行
PVP_MATCH_GUNS = 2
PVP_MATCH_LIMIT = 20

# /PVP 成就 = 游戏内成就页的 4 条 record（用户 2026-09-23 点名；zh manifest 查证 hash）
# 四条同属「黄金级」展示节点 2342388818（W-2 复核：第七砥柱修正为勋章型 1110690562，
# 1905505605 是「高塔」节点的另一条同名 record，图标/语义都不对）
PVP_ACHIEVEMENTS = (
    (380324143, "为你而做"),
    (1110690562, "第七砥柱"),
    (1582949833, "万夫莫敌"),
    (3354992513, "黑夜鬼魂"),  # int32 -939974783
)


def _svg_icon(name: str, color: str = "#ceae33") -> str:
    """PVP stat 小图标：自绘单色线性 SVG → data URI。

    为什么不用 Manifest 图标：这些是 UI 记分图标（击杀/胜场/时钟…），
    Bungie 不在定义表里提供对应资源；也不做首字徽标 —— 手绘矢量是唯一合规路线。
    """
    paths: dict[str, str] = {
        # 总局数：旗帜（游戏内生涯页「场数」语义）
        "games": "M6 3 V21 M6 4 H18 L15.5 7.5 L18 11 H6",
        # 胜场：奖杯（双耳+底座）
        "wins": "M8 4 H16 V10 A4 4 0 0 1 8 10 Z M8 6 H5 A2.6 2.6 0 0 0 8.5 9 M16 6 H19 A2.6 2.6 0 0 1 15.5 9 M12 14 V17 M9 20 H15 M9.5 17 H14.5 L15 20 H9 Z",
        # 胜率：上升折线 + 箭头
        "winrate": "M4 18 L10 11 L14 14 L20 6 M20 6 H15 M20 6 V11",
        # 时长：时钟
        "time": "M12 3 A9 9 0 1 1 11.9 3 Z M12 7 V12 L16 14",
        # 总击杀：交叉双剑
        "kills": "M5 4 L16.5 15.5 M19 4 L7.5 15.5 M5 4 H8.5 M5 4 V7.5 M19 4 H15.5 M19 4 V7.5 M6.5 17.5 L4 20 M17.5 17.5 L20 20 M5.5 14.5 L9.5 18.5 M18.5 14.5 L14.5 18.5",
        # 总死亡：骷髅
        "deaths": "M12 3 A7 6 0 0 1 19 9 V12 A3 3 0 0 1 16 15 H8 A3 3 0 0 1 5 12 V9 A7 6 0 0 1 12 3 Z M9 10 m-1 0 a1 1 0 1 0 2 0 a1 1 0 1 0 -2 0 M15 10 m-1 0 a1 1 0 1 0 2 0 a1 1 0 1 0 -2 0 M10 18 V21 M14 18 V21 M12 12 L11 14 H13 Z",
        # KD：同心靶环
        "kd": "M12 12 m-8 0 a8 8 0 1 0 16 0 a8 8 0 1 0 -16 0 M12 12 m-4 0 a4 4 0 1 0 8 0 a4 4 0 1 0 -8 0 M12 12 m-1 0 a1 1 0 1 0 2 0 a1 1 0 1 0 -2 0",
        # KDA：奖章（绶带+章面）
        "kda": "M12 15 m-4.5 0 a4.5 4.5 0 1 0 9 0 a4.5 4.5 0 1 0 -9 0 M12 13.2 L12.8 14.8 L14.5 15 L13.3 16.2 L13.6 17.9 L12 17.1 L10.4 17.9 L10.7 16.2 L9.5 15 L11.2 14.8 Z M8.5 3.5 L10.5 9.5 M15.5 3.5 L13.5 9.5 M8.5 3.5 H11 M13 3.5 H15.5",
        # ---- 六维（/配装 角色属性小图标，V-3）----
        # 机动：奔跑人形（简形：头 + 迈步）
        "mobility": "M13 4 m-2 0 a2 2 0 1 0 4 0 a2 2 0 1 0 -4 0 M11 8 L15 10 L13 14 L16 20 M11 8 L8 12 L10 15 M11 8 L7 9",
        # 韧性：盾
        "resilience": "M12 3 L20 6 V12 C20 17 16 20 12 21 C8 20 4 17 4 12 V6 Z M12 7 V17",
        # 恢复：十字 + 心
        "recovery": "M12 20 C7 16 4 13 4 9.5 A3.5 3.5 0 0 1 12 7 A3.5 3.5 0 0 1 20 9.5 C20 13 17 16 12 20 Z M12 10 V15 M9.5 12.5 H14.5",
        # 纪律：手雷
        "discipline": "M10 3 H14 V6 H10 Z M12 6 V8 M8 9 A4.5 5.5 0 1 1 16 9 C16 12 15 14 14 16 A2 2 0 0 1 10 16 C9 14 8 12 8 9 Z",
        # 智慧：闪电
        "intellect": "M13 3 L6 13 H11 L10 21 L18 10 H13 Z",
        # 力量：臂弯/拳（简形剑柄）
        "strength": "M6 20 V10 A6 6 0 0 1 18 10 V12 M4 14 H9 V20 H4 Z M9 17 H20",
    }
    body = paths.get(name, paths["games"])
    svg = (
        f'<svg xmlns="http://www.w3.org/2000/svg" viewBox="0 0 24 24" width="24" height="24" '
        f'fill="none" stroke="{color}" stroke-width="1.8" stroke-linecap="round" '
        f'stroke-linejoin="round"><path d="{body}"/></svg>'
    )
    from urllib.parse import quote

    return "data:image/svg+xml," + quote(svg)


async def _pvp_achievements(
    membership_type: int, membership_id: str, access_token: str
) -> list[dict[str, Any]]:
    """/PVP 成就区：游戏内 4 条成就 record 的真实进度（PVP_ACHIEVEMENTS）。

    取数口径（2026-09-24 探针 `_probe_pvp_ach*.py` 定论）
    ----------------------------------------------------
    这 4 条都在**黄金级勋章节点 2342388818**（「可获得的最高阶勋章」，20 条全是
    ``recordTypeName='勋章'``），结构完全一致：**单目标 + completionValue=1 +
    allowOvercompletion=true** ⇒ ``objectives[0].progress`` 就是**获得次数**。

    实测（<示例玩家>#0000）：灭绝 28 次 / 无敌 22 次 / 势不可当 12 次 / 黑夜鬼魂 2 次 /
    独孤求败·纹章霸王·不可触碰 1 次；**其余 13 条为 0 次 = 从未获得**。

    ⚠️ 旧实现在这里踩了坑：把「cv=1」一律当成「可重复计数」，于是 0 次渲染成
    「完成 0 次」、1 次也只是「已达成 · N 次」—— 用户报「4 个成就的计数是错误的」。
    正确口径：**0 次 = 未达成**（不写数字），≥1 次才写「已达成 · N 次」。

    其它形态（多目标 record）走「已完成目标数 / 目标总数」的通用分支。
    任何一层失败都降级为「未达成」行，不让整卡挂掉。
    """
    hashes = [h for h, _ in PVP_ACHIEVEMENTS]
    try:
        defs = await manifest_db.get_definitions("DestinyRecordDefinition", hashes)
    except manifest_db.ManifestNotReady:
        defs = {}
    icons = [
        ((defs.get(h) or {}).get("displayProperties") or {}).get("icon") or ""
        for h, _ in PVP_ACHIEVEMENTS
    ]
    icon_map = (
        await image_cache.ensure_many(sorted({i for i in icons if i}), image_cache.KIND_ICONS)
        if any(icons)
        else {}
    )
    try:
        records = await bungie_api.get_records_detail(
            membership_type, membership_id, access_token=access_token
        )
    except Exception as exc:  # noqa: BLE001
        logger.warning(f"[PVP] 成就 records 拉取失败，成就区显示未达成 | {exc}")
        records = {}

    out: list[dict[str, Any]] = []
    for (rhash, fallback_name), icon in zip(PVP_ACHIEVEMENTS, icons):
        rdef = defs.get(rhash) or {}
        name = str((rdef.get("displayProperties") or {}).get("name") or fallback_name)
        entry = records.get(rhash) or records.get(str(rhash)) or {}
        state = int(entry.get("state") or 0)
        objectives = entry.get("objectives") or []
        local = icon_map.get(icon) if icon else None

        if len(objectives) == 1:
            # 勋章型：cv=1，progress = 获得次数（0 = 从未获得 → 写「未达成」，不写「0 次」）
            only = objectives[0]
            count = int(only.get("progress") or 0)
            done = bool(only.get("complete")) or bool(state & 1) or count > 0
            text = f"已达成 · {count} 次" if done and count > 0 else "未达成"
        else:
            done_count = sum(1 for obj in objectives if obj.get("complete"))
            done = bool(state & 1) or (bool(objectives) and done_count == len(objectives))
            text = f"{done_count} / {len(objectives)}" if objectives else "未达成"

        out.append(
            {
                "name": name,
                "icon_src": Path(local).as_uri() if local else "",
                "unlocked": done,
                "text": text,
            }
        )
        logger.info(f"[PVP] 成就 | {name} | state={state} | {text}")
    return out


async def build_pvp_card_data(
    membership_type: int, membership_id: str, display_name: str = "", access_token: str = ""
) -> dict[str, Any]:
    """`/PVP`：生涯口径 = 账号统计 allPvP；近 20 场 = 活动历史 mode=5 → PGCR。

    队友/对手判定：PGCR 没有显式队伍字段，用 ``standing``（0=胜 1=负）与
    自己相同 → 队友，不同 → 对手（两大阵营模式下可靠，混战模式近似）。
    """
    from core.player_stats import _all_activity_history, _entry_value

    started = time.perf_counter()
    banner, stats, entries, modes = await asyncio.gather(
        build_player_banner(membership_type, membership_id, display_name, access_token),
        bungie_api.get_account_stats(membership_type, membership_id),
        _all_activity_history(membership_type, membership_id, access_token),
        manifest_db.list_activity_mode_definitions(),
    )
    mode_name: dict[int, str] = {}
    mode_icon: dict[int, str] = {}
    for item in modes:
        mode_type = int(item.get("mode_type") or 0)
        if item.get("name") and mode_type not in mode_name:
            mode_name[mode_type] = str(item["name"])
        if item.get("icon") and mode_type not in mode_icon:
            mode_icon[mode_type] = str(item["icon"])

    pvp = stats.get("pvp") or {}
    career_kills = float(pvp.get("kills") or 0)
    career_deaths = float(pvp.get("deaths") or 0)
    career_assists = float(pvp.get("assists") or 0)
    career_games = int(pvp.get("activities") or 0)
    career_wins = int(pvp.get("wins") or 0)
    kd = pvp.get("kd")
    kda = pvp.get("kda")

    # ---- 最近 20 场（⚠️ 必须自己排序！）----
    # `_all_activity_history` 是**按角色逐段**拼接的（每个角色内部 新→旧），
    # 整体**不是**全局有序 —— 早期直接 `[-PVP_RECENT:]` 取尾部，实际拿到的是
    # 「最后一个角色的最旧 20 场」（2026-09-24 探针实测：显示成 6 年前的比赛，
    # 新加的「最近对局」一眼就能看出来）。这里显式按 period 倒序再取前 50。
    pvp_entries = [
        e
        for e in entries
        if (e.get("activityDetails") or {}).get("instanceId")
        and PVP_MODE in [int(m or 0) for m in ((e.get("activityDetails") or {}).get("modes") or [])]
    ]
    pvp_entries.sort(key=lambda e: str(e.get("period") or ""), reverse=True)  # 新 → 旧
    recent = pvp_entries[:PVP_RECENT]

    sem = asyncio.Semaphore(_PGCR_CONCURRENCY)

    async def _pull(entry: dict[str, Any]) -> dict[str, Any] | None:
        instance = str((entry.get("activityDetails") or {}).get("instanceId") or "")
        async with sem:
            report = await bungie_api.get_pgcr(instance)
        if not report:
            return None
        submodes = [
            int(m)
            for m in ((entry.get("activityDetails") or {}).get("modes") or [])
            if int(m or 0) not in (0, PVP_MODE)
        ]
        duration = _entry_value(entry, "activityDurationSeconds")
        rows = []
        for item in report.get("entries") or []:
            values = item.get("values") or {}

            def _v(name: str, _values=values) -> float:
                return float((((_values.get(name) or {}).get("basic")) or {}).get("value") or 0)

            info = (item.get("player") or {}).get("destinyUserInfo") or {}
            rows.append(
                {
                    "mid": str(info.get("membershipId") or ""),
                    "kills": _v("kills"),
                    "deaths": _v("deaths"),
                    "assists": _v("assists"),
                    "standing": int(_v("standing")),
                    "team_score": _v("teamScore"),
                    "weapons": [
                        {
                            "hash": int(w.get("referenceId") or 0) & 0xFFFFFFFF,
                            "kills": float(
                                ((((w.get("values") or {}).get("uniqueWeaponKills") or {}).get("basic")) or {}).get("value") or 0
                            ),
                            # 2026-09-24 用户要求：单武器击杀 + 爆头数 → 卡上显示「爆头/击杀 爆头率%」
                            "precision": float(
                                ((((w.get("values") or {}).get("uniqueWeaponPrecisionKills") or {}).get("basic")) or {}).get("value") or 0
                            ),
                        }
                        for w in (item.get("extended") or {}).get("weapons") or []
                    ],
                }
            )
        mine_row = next((r for r in rows if r["mid"] == str(membership_id)), None)
        if mine_row is None:
            return None
        mine_row["weapons"] = [w for w in mine_row["weapons"] if w["hash"] and w["kills"] > 0]
        # 对方队伍比分：PGCR 每人都带 teamScore，取 standing 与自己不同的那些人的最大值
        opp_score = max(
            [r["team_score"] for r in rows if r["standing"] != mine_row["standing"]] or [0.0]
        )
        mine = {
            "kills": mine_row["kills"], "deaths": mine_row["deaths"],
            "assists": mine_row["assists"], "standing": mine_row["standing"],
            "kd": mine_row["kills"] / mine_row["deaths"] if mine_row["deaths"] else mine_row["kills"],
            "weapons": mine_row["weapons"],
            "submode": submodes[0] if submodes else 0,
            "submodes": submodes,
            "duration": duration,
            "team_score": mine_row["team_score"],
            "opp_score": opp_score,
            "reference_id": int((entry.get("activityDetails") or {}).get("referenceId") or 0),
            "period": str(entry.get("period") or ""),
        }
        # standing 与自己相同 → 队友，不同 → 对手
        mates = [r["kills"] / r["deaths"] if r["deaths"] else r["kills"]
                 for r in rows if r["mid"] != str(membership_id) and r["standing"] == mine["standing"]]
        foes = [r["kills"] / r["deaths"] if r["deaths"] else r["kills"]
                for r in rows if r["mid"] != str(membership_id) and r["standing"] != mine["standing"]]
        return {"mine": mine, "mates": mates, "foes": foes}

    reports = await asyncio.gather(*(_pull(e) for e in recent))
    reports = [r for r in reports if r]

    # ---- 聚合 ----
    kills = sum(r["mine"]["kills"] for r in reports)
    deaths = sum(r["mine"]["deaths"] for r in reports)
    assists = sum(r["mine"]["assists"] for r in reports)
    wins = sum(1 for r in reports if r["mine"]["standing"] == 0)

    # KD 柱形图取**最近 20 场**；reports 现在是「新→旧」，图里按时间顺序画（左旧右新）
    chart_reports = list(reversed(reports[:PVP_CHART_GAMES]))
    scale = max(
        [1.0]
        + [r["mine"]["kd"] for r in chart_reports]
        + [
            (sum(r["mates"]) / len(r["mates"])) if r["mates"] else 0.0
            for r in chart_reports
        ]
        + [
            (sum(r["foes"]) / len(r["foes"])) if r["foes"] else 0.0
            for r in chart_reports
        ]
    )
    bars = [
        {
            "mate": round(min(100.0, (sum(r["mates"]) / len(r["mates"])) / scale * 100)) if r["mates"] else 0,
            "self": round(min(100.0, r["mine"]["kd"] / scale * 100)),
            "foe": round(min(100.0, (sum(r["foes"]) / len(r["foes"])) / scale * 100)) if r["foes"] else 0,
        }
        for r in chart_reports
    ]

    # 武器击杀占比（**最近 20 把**窗口，前 12）——用户 2026-09-24：
    #   ① 窗口从「近 50 场」改成与「最近对局」**同一批最近 20 把**（口径一致，两个区块对得上）；
    #   ② 显示改成参考图那种：图标 + 名称 + 爆头/击杀 + 爆头率，字体放大。
    window_reports = [r for r in reports if r["mine"].get("period")][:PVP_MATCH_LIMIT]
    weapon_totals: dict[int, float] = {}
    weapon_precision: dict[int, float] = {}
    for r in window_reports:
        for w in r["mine"]["weapons"]:
            weapon_totals[w["hash"]] = weapon_totals.get(w["hash"], 0.0) + w["kills"]
            weapon_precision[w["hash"]] = weapon_precision.get(w["hash"], 0.0) + w["precision"]

    weapon_rows: list[dict[str, Any]] = []
    total_weapon_kills = sum(weapon_totals.values())
    if weapon_totals:
        top = sorted(weapon_totals.items(), key=lambda kv: -kv[1])[:12]
        defs = await manifest_db.get_definitions(
            "DestinyInventoryItemDefinition", [h for h, _ in top]
        )
        icons = [((defs.get(h) or {}).get("displayProperties") or {}).get("icon") or "" for h, _ in top]
        icon_map = (
            await image_cache.ensure_many(sorted({i for i in icons if i}), image_cache.KIND_ICONS)
            if any(icons)
            else {}
        )
        for (whash, wkills), icon in zip(top, icons):
            definition = defs.get(whash) or {}
            props = definition.get("displayProperties") or {}
            local = icon_map.get(icon) if icon else None
            kills = int(wkills)
            precision = int(weapon_precision.get(whash, 0.0))
            weapon_rows.append(
                {
                    "name": (props.get("name") or f"#{whash}").strip(),
                    "kills": kills,
                    "precision": precision,
                    # 参考图口径：爆头/击杀 + 爆头率（如 15/18 83.3%）
                    "hs": f"{precision * 100 / kills:.1f}%" if kills else "0%",
                    # 该武器在最近 20 把全部武器击杀里的占比
                    "pct": f"{wkills * 100 / total_weapon_kills:.1f}%" if total_weapon_kills else "0%",
                    "icon_src": Path(local).as_uri() if local else "",
                }
            )

    # ---- 模式归类（2026-09-24 改版）----
    # ⚠️ 原「模式明细」区块（赛季聚合 + 每模式采样 ≤20 场 PGCR）已被**「最近对局」**取代
    #    （用户：不按模式采样了，直接显示最近打的 20 把）⇒ 那部分重活已整块删除，
    #    这里只留对局行仍需要的两样：**家族判定**（决定模式名）与**模式图标**。
    # ⚠️ 分类必须按「最具体模式」优先，不能取第一个子模式 —— 玩家实测组合：
    #    (5,37,69)=生存、(5,69,88)=轮换·裂缝、(5,59,69)=轮换·较量、(5,10,70,73)=占领，
    #    先命中通用号 69 会把整局分错桶。
    IRON_BANNER_MODES = {19, 43, 44, 45, 68, 90, 91}
    TRIALS_MODES = {39, 41, 42, 84}
    ROTATOR_MODES = {59, 88, 89, 93, 80, 81, 76}  # 轮换池：较量/裂缝/区域占领/无序边界/灭绝/蓄势待发/大清算
    GENERIC_MODES = {69, 70, 71, 72, 73, 74}      # 通用/快速游戏包装号，不单独成桶
    ROTATOR_FAM = 5900                            # 「轮换」伪家族号（非真实 modeType）

    # 显示名按用户的叫法（Manifest 94=赛雀联赛、84=奥斯里斯试炼，跟游戏内叫法不一致）
    FAM_LABELS = {
        84: "试炼", 19: "铁旗", 37: "生存", 10: "占领", ROTATOR_FAM: "轮换",
        25: "鏖战", 48: "混战", 12: "死斗", 94: "快雀竞速",
    }

    def _family(mset: set[int]) -> int:
        for m in mset:
            if m in TRIALS_MODES:
                return 84
        for m in mset:
            if m in IRON_BANNER_MODES:
                return 19
        if 94 in mset:
            return 94
        if 37 in mset:
            return 37
        if mset & ROTATOR_MODES:
            return ROTATOR_FAM
        for m in (25, 48, 12, 10):
            if m in mset:
                return m
        rest = mset - GENERIC_MODES
        return min(rest) if rest else 70  # 纯快速游戏包装 → 快速游戏桶

    # 模式图标（对局行第一列用；一次落地全量，按 modeType 查）
    mode_icons_local = (
        await image_cache.ensure_many(sorted(set(mode_icon.values())), image_cache.KIND_ICONS)
        if mode_icon
        else {}
    )

    # ---- 最近对局明细（用户 2026-09-24 定稿版式，对齐参考图 V-3）----
    #   [模式logo / 相对时间] [模式名 / 地图名] [胜负 / 比分] [KDA / KD] [武器①② 图标+名+爆头/击杀+爆头率]
    # ⚠️ 数据全部来自上面已拉好的 PGCR（reports），不额外打 API；
    #    只有「地图名」和「武器名/图标」要查 Manifest，各批量一次。
    match_rows: list[dict[str, Any]] = []
    play_reports = window_reports
    if play_reports:
        act_hashes = sorted(
            {r["mine"]["reference_id"] for r in play_reports if r["mine"]["reference_id"]}
        )
        act_defs: dict[int, dict[str, Any]] = {}
        if act_hashes:
            try:
                act_defs = await manifest_db.get_definitions(
                    manifest_db.ACTIVITY_TABLE, act_hashes
                )
            except (manifest_db.ManifestNotReady, ValueError) as exc:
                logger.warning(f"[PVP] 对局地图定义缺失 | {type(exc).__name__}: {exc}")

        gun_hashes: list[int] = []
        for report in play_reports:
            for weapon in sorted(report["mine"]["weapons"], key=lambda w: -w["kills"])[
                :PVP_MATCH_GUNS
            ]:
                if weapon["hash"] not in gun_hashes:
                    gun_hashes.append(weapon["hash"])
        gun_defs: dict[int, dict[str, Any]] = {}
        gun_icons: dict[int, str] = {}
        if gun_hashes:
            gun_defs = await manifest_db.get_definitions(
                "DestinyInventoryItemDefinition", gun_hashes
            )
            icon_paths = sorted(
                {
                    ((gun_defs.get(h) or {}).get("displayProperties") or {}).get("icon") or ""
                    for h in gun_hashes
                }
                - {""}
            )
            gun_mapping = (
                await image_cache.ensure_many(icon_paths, image_cache.KIND_ICONS)
                if icon_paths
                else {}
            )
            for h in gun_hashes:
                icon = ((gun_defs.get(h) or {}).get("displayProperties") or {}).get("icon") or ""
                local = gun_mapping.get(icon) if icon else None
                gun_icons[h] = Path(local).as_uri() if local else ""

        for report in play_reports:  # reports 已按 period 倒序 → 天然「新的在上面」
            mine = report["mine"]
            family = _family(set(mine["submodes"]))
            icon_mode = family
            if family == ROTATOR_FAM:  # 轮换桶没有自己的图标 → 取池内打得最多的那个模式
                icon_mode = next((m for m in mine["submodes"] if m in mode_icon), 59)
            icon_path = mode_icons_local.get(mode_icon.get(icon_mode, ""))
            activity = act_defs.get(manifest_db.to_unsigned_hash(mine["reference_id"])) or {}
            guns = []
            for weapon in sorted(mine["weapons"], key=lambda w: -w["kills"])[:PVP_MATCH_GUNS]:
                props = (gun_defs.get(weapon["hash"]) or {}).get("displayProperties") or {}
                kills = int(weapon["kills"])
                precision = int(weapon["precision"])
                guns.append(
                    {
                        "name": (props.get("name") or f"#{weapon['hash']}").strip(),
                        "icon_src": gun_icons.get(weapon["hash"], ""),
                        "kills": kills,
                        "precision": precision,
                        # 参考图口径：5 爆头 / 10 击杀 → 显示「5/10」+ 爆头率
                        "pct": f"{precision * 100 / kills:.1f}%" if kills else "0%",
                    }
                )
            standing = mine["standing"]
            match_rows.append(
                {
                    "mode_icon_src": Path(icon_path).as_uri() if icon_path else "",
                    "mode": FAM_LABELS.get(family) or mode_name.get(family) or "熔炉竞技场",
                    "map": ((activity.get("displayProperties") or {}).get("name") or "").strip()
                    or "熔炉竞技场",
                    "win": standing == 0,
                    "result": "胜利" if standing == 0 else ("失败" if standing == 1 else "平局"),
                    "sub": f"{int(mine['team_score'])} - {int(mine['opp_score'])}",
                    "stat1": f"{int(mine['kills'])}/{int(mine['deaths'])}/{int(mine['assists'])}",
                    "stat2": f"KD {mine['kd']:.2f}",
                    "guns": guns,
                    "time": fmt_rel(mine["period"]) or "—",
                    "period": mine["period"],  # 供排序/排查用（模板不渲染）
                }
            )
        logger.info(
            f"[PVP] 对局明细 {len(match_rows)} 行 | 地图定义 {len(act_defs)} 个 | 武器 {len(gun_defs)} 把"
        )

    winrate = career_wins * 100 / career_games if career_games else 0.0
    # 副标签对齐游戏内战绩页样式（参考图 V-2：图标 + 数字 + 名称 + 模式//生涯）
    _PVP_SUB = "熔炉竞技场//职业生涯"
    stat_groups = [
        {"label": "总局数", "sub": _PVP_SUB, "value": _fmt_int(career_games), "icon": _svg_icon("games")},
        {"label": "胜场", "sub": _PVP_SUB, "value": _fmt_int(career_wins), "icon": _svg_icon("wins")},
        {"label": "胜率", "sub": _PVP_SUB, "value": f"{winrate:.1f}%", "icon": _svg_icon("winrate")},
        {"label": "总时长", "sub": _PVP_SUB, "value": f"{(pvp.get('seconds_played') or 0) / 3600:.0f}h", "icon": _svg_icon("time")},
        {"label": "总击杀", "sub": _PVP_SUB, "value": _fmt_int(int(career_kills)), "icon": _svg_icon("kills")},
        {"label": "总死亡", "sub": _PVP_SUB, "value": _fmt_int(int(career_deaths)), "icon": _svg_icon("deaths")},
        {"label": "KD", "sub": _PVP_SUB, "value": f"{kd:.2f}" if kd else "—", "icon": _svg_icon("kd")},
        {"label": "KDA", "sub": _PVP_SUB, "value": f"{kda:.2f}" if kda else "—", "icon": _svg_icon("kda")},
    ]

    # ---- 成就：游戏内 4 条 record 的真实进度（V-1）----
    achievements = await _pvp_achievements(membership_type, membership_id, access_token)

    data = _base_card(
        banner,
        "熔炉竞技场 · 生涯统计",
        [f"总局数 {_fmt_int(career_games)}", f"胜率 {winrate:.1f}%", f"KD {kd:.2f}" if kd else "KD —"],
        f"近 {len(reports)} 场明细",
    )
    data.update(
        {
            "stat_groups": stat_groups,
            "achievements": achievements,
            "kd_chart": {
                "title": f"最近 {len(chart_reports)} 场 KD 对比（队友 / 自己 / 对手）",
                "legend": [
                    {"name": "队友平均", "color": "var(--accent)"},
                    {"name": "自己", "color": "var(--good)"},
                    {"name": "对手平均", "color": "var(--bad)"},
                ],
                "bars": bars,
            },
            "weapon_kills": weapon_rows,
            # 对局明细（2026-09-24 取代原「模式明细」，不按模式分组、逐把列出最近 20 把）
            "matches": match_rows,
            "text_fallback": (
                f"熔炉竞技场：总局数 {career_games}，胜率 {winrate:.1f}%，"
                f"KD {kd if kd else '—'}，KDA {kda if kda else '—'}；"
                f"近 {len(reports)} 场 {wins} 胜"
            ),
        }
    )
    logger.info(
        f"[PVP] 组装完成 | 生涯 {career_games} 场 | 近 {len(reports)} 场 PGCR"
        f"（{len(reports)}/{len(recent)} 成功）| 武器 {len(weapon_rows)} "
        f"| 对局行 {len(match_rows)} | 耗时={time.perf_counter() - started:.1f}s"
    )
    return data


# ===========================================================================
# 六、/配装 —— 最近游玩角色的当前装备（205 + 304）
# ===========================================================================
async def get_profile_item_components(
    membership_type: int, membership_id: str, access_token: str = "", components: str = "200,205,300,304,305"
) -> dict[str, Any]:
    """一次拉角色/装备/实例/属性/socket 组件，返回扁平字典。"""
    response = await bungie_api._get_json(
        f"/Destiny2/{membership_type}/Profile/{membership_id}/?components={components}", access_token
    )
    comps = response.get("itemComponents") or {}
    return {
        "characters": (response.get("characters") or {}).get("data") or {},
        "equipment": (response.get("characterEquipment") or {}).get("data") or {},
        "profile_inventory": (response.get("profileInventory") or {}).get("data") or {},
        "character_inventory": (response.get("characterInventories") or {}).get("data") or {},
        "instances": (comps.get("instances") or {}).get("data") or {},
        "stats": (comps.get("stats") or {}).get("data") or {},
        "sockets": (comps.get("sockets") or {}).get("data") or {},
    }


def _slot_label(bucket_hash: int) -> str:
    return {
        BUCKET_KINETIC: "动能",
        BUCKET_ENERGY: "能量",
        BUCKET_POWER: "重型",
        BUCKET_HELMET: "头盔",
        BUCKET_GAUNTLETS: "臂铠",
        BUCKET_CHEST: "胸甲",
        BUCKET_LEGS: "腿甲",
        BUCKET_CLASS: "职业物品",
    }.get(bucket_hash, "")


def _rarity_of(definition: dict[str, Any]) -> str:
    return str(((definition.get("inventory") or {}).get("tierTypeName")) or "").strip()


CLASS_LABELS = {0: "泰坦", 1: "猎人", 2: "术士", 3: "未知"}


def _class_label(block: Any) -> str:
    # 注意 classType=0（泰坦）是合法值，不能用 `or 3`（falsy 陷阱会把泰坦判成未知）
    ct = (block or {}).get("classType")
    return CLASS_LABELS.get(int(ct) if ct is not None else 3, "未知")


# 占位/装饰类模组名：不是玩家真实插的模组，全部过滤（反馈 U 批次实测）
_MOD_NOISE_NAMES = (
    "空模组插槽",
    "空插件插槽",
    "默认皮肤",
    "默认着色器",
    "升级护甲",
    "升级武器",
    "锁定的诡计插槽",
    "灰烬仪式",
)


def _item_stat_block(stats_data: dict[str, Any], iid: str) -> dict[int, int]:
    """304 组件：实例 → {statHash(u32): value}。"""
    out: dict[int, int] = {}
    block = (stats_data.get(iid) or {}).get("stats") or {}
    for _key, entry in block.items():
        try:
            stat_hash = int(entry.get("statHash") or 0) & 0xFFFFFFFF
        except (TypeError, ValueError):
            continue
        out[stat_hash] = int(entry.get("value") or 0)
    return out


async def build_loadout_card_data(
    membership_type: int, membership_id: str, display_name: str = "", access_token: str = ""
) -> dict[str, Any]:
    """`/配装`：全部职业的当前装备（反馈 U-5；V 批次按游戏内「当前配装」版式重排）。

    每职业一个区块：横幅名片（徽章背景+ID+职业+光等+上次在线+右侧六维）
    → 分支/技能行（分支 + 已选技能/碎片图标）→ 神器行（含已选神器模组图标）
    → 武器（含光等+全部已装 plug 图标）→ 护甲（含已插模组图标）。
    数据源 200+201+205+300+304+305。
    """
    started = time.perf_counter()
    banner, comps = await asyncio.gather(
        build_player_banner(membership_type, membership_id, display_name, access_token),
        get_profile_item_components(
            membership_type, membership_id, access_token, components="200,201,205,300,304,305"
        ),
    )
    characters = comps["characters"] or {}
    if not characters:
        return {}

    weapon_buckets = (BUCKET_KINETIC, BUCKET_ENERGY, BUCKET_POWER)
    armor_buckets = (BUCKET_HELMET, BUCKET_GAUNTLETS, BUCKET_CHEST, BUCKET_LEGS, BUCKET_CLASS)
    ARTIFACT_BUCKET = 1506418338

    # ---- 六维图标（X-1：弃自绘 SVG，改 DestinyStatDefinition 官方图标）----
    stat_icon_src: dict[int, str] = {}
    try:
        stat_defs = await manifest_db.get_definitions(
            "DestinyStatDefinition", [h for h, _ in ARMOR_STAT_HASHES]
        )
        stat_icon_paths = [
            (((stat_defs.get(h) or {}).get("displayProperties") or {}).get("icon") or "").strip()
            for h, _ in ARMOR_STAT_HASHES
        ]
        if any(stat_icon_paths):
            local_map = await image_cache.ensure_many(
                sorted({p for p in stat_icon_paths if p}), image_cache.KIND_ICONS
            )
            for h, icon_path in zip(ARMOR_STAT_HASHES, stat_icon_paths):
                found = local_map.get(icon_path) if icon_path else None
                if found:
                    stat_icon_src[h[0]] = Path(found).as_uri()
    except manifest_db.ManifestNotReady:
        stat_icon_src = {}

    def _equip_items(cid: str) -> list[dict[str, Any]]:
        return (comps["equipment"].get(cid) or {}).get("items") or []

    def _inv_items(cid: str) -> list[dict[str, Any]]:
        return (comps["character_inventory"].get(cid) or {}).get("items") or []

    def _artifact_item(cid: str) -> dict[str, Any] | None:
        for it in _inv_items(cid) + _equip_items(cid):
            if int(it.get("bucketHash") or 0) == ARTIFACT_BUCKET:
                return it
        return None

    all_hashes: set[int] = set()
    plug_hashes: set[int] = set()
    for cid in characters:
        for it in _equip_items(cid) + _inv_items(cid):
            all_hashes.add(int(it.get("itemHash") or 0) & 0xFFFFFFFF)
        _art = _artifact_item(cid)
        for it in _equip_items(cid) + ([_art] if _art else []):
            iid = str(it.get("itemInstanceId") or "")
            for s in (comps["sockets"].get(iid) or {}).get("sockets") or []:
                plug = int(s.get("plugHash") or 0) & 0xFFFFFFFF
                if plug:
                    plug_hashes.add(plug)
    defs = (
        await manifest_db.get_definitions("DestinyInventoryItemDefinition", sorted(all_hashes))
        if all_hashes
        else {}
    )
    plug_defs = (
        await manifest_db.get_definitions("DestinyInventoryItemDefinition", sorted(plug_hashes))
        if plug_hashes
        else {}
    )

    def _plug_row(plug: int) -> tuple[str, str, str]:
        """→ (名称, 图标, 类型标记 intrinsic/perk/mod/skip)。"""
        pl = plug_defs.get(plug) or {}
        cat = str(pl.get("plugCategoryIdentifier") or "")
        props = pl.get("displayProperties") or {}
        name = str(props.get("name") or "").strip()
        if not name:
            return "", "", "skip"
        if "shader" in cat or "ornaments" in cat or "deepsight" in cat or "masterwork" in cat:
            return "", "", "skip"
        if name in _MOD_NOISE_NAMES:
            return "", "", "skip"
        if "intrinsics" in cat or "frame" in cat:
            return name, "", "intrinsic"
        icon = props.get("icon") or ""
        is_perk = pl.get("itemTypeDisplayName") in ("特性", "异域特性", "始源特性") or "perk" in cat
        return name, icon, "perk" if is_perk else "mod"

    icon_set: set[str] = set()
    emblem_set: set[str] = set()
    for cid in characters:
        block_c = characters.get(cid) or {}
        for key in ("emblemPath", "emblemBackgroundPath"):
            if block_c.get(key):
                emblem_set.add(str(block_c[key]))
        # 装备 + 神器：两者的 socket plug 图标都要（W-3：神器模组图标此前漏收集）
        _art = _artifact_item(cid)
        for it in _equip_items(cid) + ([_art] if _art else []):
            d = defs.get(int(it.get("itemHash") or 0) & 0xFFFFFFFF) or {}
            icon = (d.get("displayProperties") or {}).get("icon") or ""
            if icon:
                icon_set.add(icon)
            iid = str(it.get("itemInstanceId") or "")
            for s in (comps["sockets"].get(iid) or {}).get("sockets") or []:
                plug = int(s.get("plugHash") or 0) & 0xFFFFFFFF
                if plug:
                    _n, _i, kind = _plug_row(plug)
                    # 武器 perk 与护甲模组都要图标（V-3）
                    if kind in ("perk", "mod") and _i:
                        icon_set.add(_i)
    icon_map = (
        await image_cache.ensure_many(sorted(icon_set), image_cache.KIND_ICONS) if icon_set else {}
    )
    emblem_map = (
        await image_cache.ensure_many(sorted(emblem_set), image_cache.KIND_EMBLEMS)
        if emblem_set
        else {}
    )

    def _weapon_row(item: dict[str, Any]) -> dict[str, Any]:
        item_hash = int(item.get("itemHash") or 0) & 0xFFFFFFFF
        definition = defs.get(item_hash) or {}
        props = definition.get("displayProperties") or {}
        local = icon_map.get(props.get("icon") or "") if props.get("icon") else None
        iid = str(item.get("itemInstanceId") or "")
        intrinsic = ""
        plug_icons: list[str] = []
        for s in (comps["sockets"].get(iid) or {}).get("sockets") or []:
            plug = int(s.get("plugHash") or 0) & 0xFFFFFFFF
            if not plug:
                continue
            name, icon, kind = _plug_row(plug)
            if kind == "intrinsic" and not intrinsic:
                intrinsic = name
            elif kind in ("perk", "mod") and icon and len(plug_icons) < 10:
                plocal = icon_map.get(icon)
                if plocal:
                    plug_icons.append(Path(plocal).as_uri())
        inst = comps["instances"].get(iid) or {}
        return {
            "name": props.get("name") or f"#{item_hash}",
            "slot": _slot_label(int(item.get("bucketHash") or 0)),
            "rarity": _rarity_of(definition),
            "icon_src": Path(local).as_uri() if local else "",
            "light": str(((inst.get("primaryStat") or {}).get("value")) or ""),
            "intrinsic": intrinsic,
            "perk_icons": plug_icons,
        }

    def _armor_row(item: dict[str, Any]) -> dict[str, Any]:
        item_hash = int(item.get("itemHash") or 0) & 0xFFFFFFFF
        definition = defs.get(item_hash) or {}
        props = definition.get("displayProperties") or {}
        local = icon_map.get(props.get("icon") or "") if props.get("icon") else None
        iid = str(item.get("itemInstanceId") or "")
        mods: list[dict[str, str]] = []
        for s in (comps["sockets"].get(iid) or {}).get("sockets") or []:
            plug = int(s.get("plugHash") or 0) & 0xFFFFFFFF
            if not plug:
                continue
            name, icon, kind = _plug_row(plug)
            if kind == "mod" and name and not any(m["name"] == name for m in mods):
                mlocal = icon_map.get(icon) if icon else None
                mods.append(
                    {
                        "name": name,
                        "icon_src": Path(mlocal).as_uri() if mlocal else "",
                    }
                )
        return {
            "name": props.get("name") or f"#{item_hash}",
            "slot": _slot_label(int(item.get("bucketHash") or 0)),
            "rarity": _rarity_of(definition),
            "icon_src": Path(local).as_uri() if local else "",
            "mods": mods[:8],
        }

    sections: list[dict[str, Any]] = []
    for cid, block in characters.items():
        light = int(block.get("light") or 0)
        class_label = _class_label(block)
        items = _equip_items(cid)
        weapons_raw = sorted(
            (it for it in items if int(it.get("bucketHash") or 0) in weapon_buckets),
            key=lambda i: weapon_buckets.index(int(i.get("bucketHash") or 0)),
        )
        armors_raw = sorted(
            (it for it in items if int(it.get("bucketHash") or 0) in armor_buckets),
            key=lambda i: armor_buckets.index(int(i.get("bucketHash") or 0)),
        )
        weapons = [_weapon_row(it) for it in weapons_raw]
        armors = [_armor_row(it) for it in armors_raw]

        stat_sums = {h: 0 for h, _ in ARMOR_STAT_HASHES}
        for item in armors_raw:
            block_stats = _item_stat_block(comps["stats"], str(item.get("itemInstanceId") or ""))
            for stat_hash, _label in ARMOR_STAT_HASHES:
                stat_sums[stat_hash] += block_stats.get(stat_hash, 0)
        stats = [
            {
                "name": label,
                "value": stat_sums[h],
                "icon_src": stat_icon_src.get(h, ""),
            }
            for h, label in ARMOR_STAT_HASHES
        ]

        # 分支/技能行（V-3）：分支物品（bucket 3284755031）+ 它 socket 里的技能/碎片 plug
        subclass: dict[str, Any] | None = None
        for it in items:
            if int(it.get("bucketHash") or 0) != BUCKET_SUBCLASS:
                continue
            shash = int(it.get("itemHash") or 0) & 0xFFFFFFFF
            sdef = defs.get(shash) or {}
            sprops = sdef.get("displayProperties") or {}
            slocal = icon_map.get(sprops.get("icon") or "") if sprops.get("icon") else None
            ability_icons: list[str] = []
            siid = str(it.get("itemInstanceId") or "")
            for s in (comps["sockets"].get(siid) or {}).get("sockets") or []:
                plug = int(s.get("plugHash") or 0) & 0xFFFFFFFF
                if not plug or not s.get("isEnabled", True) or not s.get("isVisible", True):
                    continue
                _n, picon, kind = _plug_row(plug)
                if kind in ("perk", "mod") and picon and len(ability_icons) < 14:
                    plocal = icon_map.get(picon)
                    if plocal:
                        ability_icons.append(Path(plocal).as_uri())
            subclass = {
                "name": sprops.get("name") or f"#{shash}",
                "icon_src": Path(slocal).as_uri() if slocal else "",
                "ability_icons": ability_icons,
            }
            break

        # 神器（角色背包的神器桶，退化扫装备栏）+ 已选神器模组图标
        artifact: dict[str, Any] | None = None
        it = _artifact_item(cid)
        if it is not None:
            ahash = int(it.get("itemHash") or 0) & 0xFFFFFFFF
            adef = defs.get(ahash) or {}
            aprops = adef.get("displayProperties") or {}
            alocal = icon_map.get(aprops.get("icon") or "") if aprops.get("icon") else None
            aiid = str(it.get("itemInstanceId") or "")
            ainst = comps["instances"].get(aiid) or {}
            # 已选 = socket 的 isEnabled 标记；碎片槽（后两格）不显示（W-3）
            mod_icons: list[str] = []
            for s in (comps["sockets"].get(aiid) or {}).get("sockets") or []:
                plug = int(s.get("plugHash") or 0) & 0xFFFFFFFF
                if not plug or not s.get("isEnabled", True) or not s.get("isVisible", True):
                    continue
                apl = plug_defs.get(plug) or {}
                if "fragment" in str(apl.get("plugCategoryIdentifier") or ""):
                    continue
                _n, picon, kind = _plug_row(plug)
                if kind in ("perk", "mod") and picon and len(mod_icons) < 16:
                    plocal = icon_map.get(picon)
                    if plocal:
                        mod_icons.append(Path(plocal).as_uri())
            artifact = {
                "name": aprops.get("name") or f"#{ahash}",
                "icon_src": Path(alocal).as_uri() if alocal else "",
                "light": str(((ainst.get("primaryStat") or {}).get("value")) or ""),
                "mod_icons": mod_icons,
            }

        emblem = str(block.get("emblemPath") or "")
        emblem_local = emblem_map.get(emblem) if emblem else None
        emblem_bg = str(block.get("emblemBackgroundPath") or "")
        emblem_bg_local = emblem_map.get(emblem_bg) if emblem_bg else None
        last_played = ""
        moment = _parse_utc(block.get("dateLastPlayed"))
        if moment is not None:
            last_played = moment.astimezone(BJT).strftime("%Y-%m-%d %H:%M")
        sections.append(
            {
                "class_label": class_label,
                "light": light,
                "last_played": last_played,
                "emblem_src": Path(emblem_local).as_uri() if emblem_local else "",
                "emblem_bg_src": Path(emblem_bg_local).as_uri() if emblem_bg_local else "",
                "subclass": subclass,
                "artifact": artifact,
                "weapons": weapons,
                "armors": armors,
                "stats": stats,
                "total": sum(stat_sums.values()),
            }
        )

    total_all = sum(s["total"] for s in sections)
    data = _base_card(
        banner,
        "全部职业 · 当前配装",
        [f"{len(sections)} 个职业", f"六维总和 {total_all}", "装备 + 模组 + 特性"],
        "LOADOUT · all classes",
    )
    # V-3：多职业卡片顶部不再放玩家名片横幅 —— 名片下沉到每个职业区块
    data["title"] = "当前配装"
    data["player_name"] = banner["name"]
    data.update(
        {
            "sections": sections,
            "text_fallback": (
                "配装：" + "｜".join(
                    "{cls}(光等{light},六维{total})".format(
                        cls=s["class_label"], light=s["light"], total=s["total"]
                    )
                    for s in sections
                )
            ),
        }
    )
    logger.info(
        f"[配装] 组装完成 | 职业 {len(sections)} | 六维合计 {total_all} "
        f"| 耗时={time.perf_counter() - started:.1f}s"
    )
    return data


# ===========================================================================
# 七、/护甲 —— 按名称查护甲：列出装备栏 + 仓库全部同名实例（反馈 U-6）
# ===========================================================================
async def build_armor_card_data(
    membership_type: int,
    membership_id: str,
    armor_name: str,
    display_name: str = "",
    access_token: str = "",
) -> dict[str, Any]:
    """`/护甲 <名称>`：Manifest 搜护甲 → 装备栏/仓库**全部同名实例**逐个展示六维+模组。"""
    started = time.perf_counter()
    keyword = (armor_name or "").strip()
    items = await manifest_db.get_item_by_name(keyword, limit=6, item_type=2, exact=True)
    if not items and len(keyword) >= 2:
        items = await manifest_db.get_item_by_name(keyword, limit=6, item_type=2, exact=False)
    if not items:
        return {}

    definition = items[0]
    props = definition.get("displayProperties") or {}
    armor_hash = int(definition.get("hash") or 0) & 0xFFFFFFFF

    comps = await get_profile_item_components(
        membership_type, membership_id, access_token, components="102,200,201,205,300,304,305"
    )
    characters = comps["characters"] or {}
    class_of = {cid: _class_label(block) for cid, block in characters.items()}

    # 收集全部同名实例（装备 > 角色仓库 > 账号仓库）
    found: list[tuple[str, dict[str, Any]]] = []
    for cid, block in (comps["equipment"] or {}).items():
        for item in (block or {}).get("items") or []:
            if int(item.get("itemHash") or 0) & 0xFFFFFFFF == armor_hash:
                found.append((class_of.get(cid, "未知") + " · 已装备", item))
    for cid, block in (comps["character_inventory"] or {}).items():
        for item in (block or {}).get("items") or []:
            if int(item.get("itemHash") or 0) & 0xFFFFFFFF == armor_hash:
                found.append((class_of.get(cid, "未知") + " · 仓库", item))
    for item in (comps["profile_inventory"] or {}).get("items") or []:
        if int(item.get("itemHash") or 0) & 0xFFFFFFFF == armor_hash:
            found.append(("账号仓库", item))

    plug_hashes: set[int] = set()
    for _label, item in found:
        iid = str(item.get("itemInstanceId") or "")
        for s in (comps["sockets"].get(iid) or {}).get("sockets") or []:
            plug = int(s.get("plugHash") or 0) & 0xFFFFFFFF
            if plug:
                plug_hashes.add(plug)
    plug_defs = (
        await manifest_db.get_definitions("DestinyInventoryItemDefinition", sorted(plug_hashes))
        if plug_hashes
        else {}
    )

    def _mods_of(iid: str) -> list[dict[str, str]]:
        mods: list[dict[str, str]] = []
        for s in (comps["sockets"].get(iid) or {}).get("sockets") or []:
            plug = int(s.get("plugHash") or 0) & 0xFFFFFFFF
            if not plug:
                continue
            pl = plug_defs.get(plug) or {}
            cat = str(pl.get("plugCategoryIdentifier") or "")
            if any(h in cat for h in ("intrinsics", "frame", "ornaments", "masterwork", "shader")):
                continue
            name = ((pl.get("displayProperties") or {}).get("name") or "").strip()
            if not name or name in _MOD_NOISE_NAMES or any(m["name"] == name for m in mods):
                continue
            cost = str(((pl.get("plug") or {}).get("energyCapacity") or {}).get("energyCost") or "")
            mods.append({"name": name, "cost": cost})
        return mods[:6]

    icon = props.get("icon") or ""
    local_icon = None
    if icon:
        icon_map = await image_cache.ensure_many([icon], image_cache.KIND_ICONS)
        local_icon = icon_map.get(icon)

    instances: list[dict[str, Any]] = []
    for label, item in found:
        iid = str(item.get("itemInstanceId") or "")
        block = _item_stat_block(comps["stats"], iid)
        stats = []
        total = 0
        for stat_hash, s_label in ARMOR_STAT_HASHES:
            value = block.get(stat_hash, 0)
            total += value
            stats.append({"name": s_label, "value": value, "max": 42})
        instances.append({"label": label, "stats": stats, "total": total, "mods": _mods_of(iid)})

    instances.sort(key=lambda x: -x["total"])
    best = instances[0] if instances else None

    tier = _rarity_of(definition) or "护甲"
    data = {
        "title": props.get("name") or keyword,
        "subtitle": f"{tier} · {definition.get('itemTypeDisplayName') or ''}".strip(" ·"),
        "chips": [
            f"共 {len(instances)} 件",
            f"最高六维 {best['total']}" if best else "库存无此件",
            "实例数据" if instances else "Manifest 定义数据",
        ],
        "screenshot_src": "",
        "instances": instances,
        "icon_src": Path(local_icon).as_uri() if local_icon else "",
        "footer_left": "机灵大哥 · 数据来自 Bungie API",
        "footer_right": "ARMOR · instances",
        "text_fallback": (
            f"{props.get('name') or keyword}：库存 {len(instances)} 件"
            + (f"，最高六维 {best['total']}" if best else "")
        ),
    }
    logger.info(
        f"[护甲] 组装完成 | {props.get('name')!r} | 实例 {len(instances)} "
        f"| 耗时={time.perf_counter() - started:.1f}s"
    )
    return data
