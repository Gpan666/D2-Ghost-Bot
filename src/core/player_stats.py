# -*- coding: utf-8 -*-
"""机灵大哥 · 玩家卡片数据组装（Profile 侧）

服务三条「看人」的指令（都要账号数据，不是纯 Manifest）：

    /智谋   → build_gambit_card_data()
    /生涯   → build_career_card_data()
    /称号   → build_titles_card_data()

外加一个被所有卡共用的名片 banner：``build_player_banner()``。
banner 原本内联在 core/activity_catalog.build_card_data_for_member 里（/raid、/地牢
在用），2026-09-22 抽到这里供多张卡共用 —— 否则「徽章铺底 + 光等 + 上次在线」
这套逻辑要抄 5 遍，任何一次调整都会漏掉几张卡。

数据源与实测结论（2026-09-22 探针）
----------------------------------
· 守护者等级只在组件 100（profile.data.currentGuardianRank）；组件 200 的
  guardianRank 字段实测恒为 null。
· 组件 900 的 record 条目**没有 objectiveProgress**，进度在 ``objectives[0]``
  （progress / completionValue）—— /称号 从这里取。
· 「全账号累计击杀 / 死亡 / KD」只存在于 ``/Account/{mid}/Stats/``（公开端点）；
  组件 1100 的「击杀数」是按分支职业拆的成就目标（completionValue 恒 75000），
  不是真实总量，因此 /生涯 的击杀口径走账号统计端点。
· 智谋 = 活动模式 63，历史条目里 ``standing`` 0=胜利 1=失败，胜负与 KD 全都自带。

2026-09-23：/宗师 指令已整体下线（插件 + 模板 + 本模块的 build_grandmaster_card_data
一并删除），别再引用 `gild` 相关字段。
"""

from __future__ import annotations

import asyncio
import json
import time
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Any

from nonebot.log import logger

from core import bungie_api, gear_catalog, guardian, image_cache, manifest_db, season_mapping
from core.manifest_db import to_signed_hash, to_unsigned_hash

# DestinyClass：0 泰坦 / 1 猎人 / 2 术士（枚举稳定，直接写死省一次 Manifest 查询）
CLASS_LABELS: dict[int, str] = {0: "泰坦", 1: "猎人", 2: "术士"}
CLASS_SIGILS: dict[int, str] = {0: "泰", 1: "猎", 2: "术"}

GAMBIT_MODE = 63  # DestinyActivityModeType.Gambit

# 游戏内「智谋成就页」的展示节点（成就 → 游玩 → 多人竞技 → 智谋，18 条）。
# 2026-09-23 探针 G4/G5 定论：**不能**用智谋封印节点 3665267419 —— 那里面混着
# 金币/机械升级/死亡治疗古昧等非成就记录，且「滚出去」在两处是不同 hash（seal 是旧版）。
# 本节点的 children.records 顺序即游戏内成就页顺序，18 条全部带 name/icon/description。
GAMBIT_ACHIEVEMENT_NODE = 97371225

# 智谋成就最多显示几条（用户 2026-09-24：6 条；凑不满就 3~4 条，网格自适应）。
# 只统计「游戏内可多次完成」的成就（判据见 _gambit_achievements 的文档）。
GAMBIT_ACHIEVEMENT_LIMIT = 6

# 最近对局模块（用户 2026-09-24 定稿版式）：场数 / 每行最多显示几把武器 / PGCR 并发
GAMBIT_MATCH_LIMIT = 20
GAMBIT_MATCH_GUNS = 2
_MATCH_PGCR_CONCURRENCY = 12

BJT = timezone(timedelta(hours=8))  # 北京时间（+8）


# ---------------------------------------------------------------------------
# 一、通用小工具
# ---------------------------------------------------------------------------
def fmt_bjt(raw: str) -> str:
    """把 Bungie 的 UTC 时间串转成北京时间字符串（北京时间 = UTC+8）。

    Bungie 一律返回 UTC（如 ``2026-09-22T05:47:51Z``）；直接展示会让用户
    看到「早了 8 小时」的在线时间（2026-09-22 用户明确指出过这一点）。
    解析失败原样返回 —— 时间只是装饰，不能因为它把整张卡打死。
    """
    text = (raw or "").strip()
    if not text:
        return ""
    try:
        moment = datetime.fromisoformat(text.replace("Z", "+00:00"))
    except ValueError:
        return text
    if moment.tzinfo is None:
        moment = moment.replace(tzinfo=timezone.utc)
    return moment.astimezone(BJT).strftime("%Y-%m-%d %H:%M")


def fmt_rel(raw: str) -> str:
    """把 Bungie 的 UTC 时间串转成相对时间（游戏内名片口径：``19小时前``）。

    反馈 banner-3：参考图的名片写的是「上次在线： 19小时前」而不是绝对时刻。
    解析失败原样返回 —— 时间只是装饰，不能因为它把整张卡打死。
    """
    text = (raw or "").strip()
    if not text:
        return ""
    try:
        moment = datetime.fromisoformat(text.replace("Z", "+00:00"))
    except ValueError:
        return text
    if moment.tzinfo is None:
        moment = moment.replace(tzinfo=timezone.utc)
    secs = (datetime.now(timezone.utc) - moment).total_seconds()
    if secs < 60:
        return "刚刚"
    if secs < 3600:
        return f"{int(secs // 60)}分钟前"
    if secs < 86400:
        return f"{int(secs // 3600)}小时前"
    days = int(secs // 86400)
    if days < 30:
        return f"{days}天前"
    if days < 365:
        return f"{days // 30}个月前"
    return f"{days // 365}年前"


def _fmt_int(value: Any) -> str:
    """整数千分位；非数字给「—」。"""
    try:
        return f"{int(value):,}"
    except (TypeError, ValueError):
        return "—"


def _fmt_float(value: Any, digits: int = 2) -> str:
    """保留小数；非数字给「—」。"""
    try:
        return f"{float(value):.{digits}f}"
    except (TypeError, ValueError):
        return "—"


def _fmt_hours(minutes: Any) -> str:
    """分钟 → 「1,234 小时」（不足 1 小时按分钟）。"""
    try:
        total = int(minutes)
    except (TypeError, ValueError):
        return "—"
    if total < 60:
        return f"{total} 分钟"
    return f"{total // 60:,} 小时"


def _fmt_duration(seconds: Any) -> str:
    """秒 → 「12h 34m」/「34m 12s」。"""
    try:
        total = int(float(seconds))
    except (TypeError, ValueError):
        return "—"
    hours, rest = divmod(total, 3600)
    minutes, secs = divmod(rest, 60)
    if hours:
        return f"{hours}h {minutes:02d}m"
    if minutes:
        return f"{minutes}m {secs:02d}s"
    return f"{secs}s"


async def _icon_map(rows: list[dict[str, Any]], kind: str = image_cache.KIND_ICONS) -> None:
    """把 rows 里的 ``icon``（Manifest 相对路径）批量落地成 ``icon_src``（file://）。

    ⚠️ 必须 ``Path(...).as_uri()``：直接手拼 ``file://`` 在 Windows 上会因为
    盘符被当成 authority 而加载失败。拿不到图的行留空串，模板走首字徽标兜底。

    ``kind`` 决定落哪个子目录（称号走 records/，其余默认 icons/）。
    """
    wanted = [r.get("icon") for r in rows if r.get("icon")]
    mapping = await image_cache.ensure_many(wanted, kind) if wanted else {}
    for row in rows:
        local = mapping.get(row.get("icon") or "")
        row["icon_src"] = Path(local).as_uri() if local else ""
        row.pop("icon", None)


def _parse_utc(raw: Any) -> datetime | None:
    """Bungie 的 UTC 时间串 → 带时区的 datetime；解析不了给 None。"""
    text = str(raw or "").strip()
    if not text:
        return None
    try:
        moment = datetime.fromisoformat(text.replace("Z", "+00:00"))
    except ValueError:
        return None
    return moment if moment.tzinfo else moment.replace(tzinfo=timezone.utc)


def _fmt_hours_value(seconds: float) -> str:
    """秒 → 「379.8」（纯数字，模板自己补「小时」单位）。"""
    return f"{seconds / 3600:.1f}"


def _fmt_hours_short(seconds: float) -> str:
    """秒 → 「379.8h」/「26m」。用于空间紧张的小字。"""
    hours = seconds / 3600
    if hours >= 1:
        return f"{hours:.1f}h"
    return f"{int(seconds / 60)}m"


async def _single_icon(relative: str) -> str:
    """单张图 → file:// URL（失败给空串）。"""
    if not relative:
        return ""
    local = await image_cache.ensure_icon(relative)
    return Path(local).as_uri() if local else ""


# ---------------------------------------------------------------------------
# 二、名片 banner（/raid、/地牢、/智谋、/生涯、/称号 共用）
# ---------------------------------------------------------------------------
async def build_player_banner(
    membership_type: int,
    membership_id: str,
    display_name: str = "",
    access_token: str = "",
    snapshot: dict[str, Any] | None = None,
) -> dict[str, Any]:
    """组装卡片顶部的「玩家名片」：徽章铺底 + 名字 + 等级/光等/上次在线。

    Args:
        snapshot: GuardianProfile 档案直读快照（`guardian.read_profile_snapshot`
            的返回值，含 summary/characters/metrics）。传入且有效时，
            summary/characters **不再请求 API**，直接用档案数据；None 或字段
            缺失时逐段回落既有 KV 缓存链（行为与改动前完全一致）。

    Returns:
        {
          "name": 展示名（优先组件 100 的 名字#数字）,
          "banner_emblem_src": 徽章 secondaryIcon 的 file:// URL 或 "",
          "player_meta": {"light", "rank", "class_label", "last_played"},
        }

    三段数据全部**可失败**：拿不到就走渐变占位 + 空 meta，装饰性数据绝不能
    让卡片渲染不出来（这张 banner 在 5 张卡上，挂一次就是 5 个指令受影响）。
    """
    banner_emblem_src = ""
    player_meta: dict[str, Any] = {}
    name = display_name or "守护者"

    snap_summary = (snapshot or {}).get("summary") if isinstance(snapshot, dict) else None
    snap_chars = (snapshot or {}).get("characters") if isinstance(snapshot, dict) else None

    card_info = await bungie_api.get_profile_card(membership_type, membership_id, access_token)
    if card_info.get("emblem_hash"):
        try:
            item = await manifest_db.get_definition(
                "DestinyInventoryItemDefinition", card_info["emblem_hash"]
            )
        except manifest_db.ManifestNotReady:
            # Manifest 还没就绪时徽章查不到 —— 走渐变占位，不影响其余数据
            logger.info("[player_stats] Manifest 未就绪，名片徽章走渐变占位")
            item = None
        secondary = (item or {}).get("secondaryIcon") or ""
        if secondary:
            local = await image_cache.ensure_emblem(secondary)
            if local:
                banner_emblem_src = Path(local).as_uri()

    if isinstance(snap_summary, dict) and snap_summary:
        # GuardianProfile 档案直读（2026-10-14 试点）：跳过 API，仍可缺键降级
        summary = snap_summary
        logger.info(
            f"[player_stats] 名片档案直读 | {membership_type}/{membership_id}"
        )
    else:
        summary = await bungie_api.get_profile_summary(membership_type, membership_id, access_token)
    if summary.get("display_name"):
        name = summary["display_name"]

    if isinstance(snap_chars, list) and snap_chars:
        characters = snap_chars  # 档案里的角色列表（与 API 返回同构）
    else:
        characters = await bungie_api.get_character_details(membership_type, membership_id, access_token)
    if characters:
        top = characters[0]  # get_character_details 已按光等降序
        player_meta = {
            "light": str(top.get("light") or 0),
            "rank": str(summary.get("guardian_rank") or 0),
            "class_label": CLASS_LABELS.get(top.get("class_type"), ""),
            "last_played": fmt_rel(top.get("date_last_played") or "")
            or fmt_rel(summary.get("date_last_played") or ""),
        }
    elif summary:
        player_meta = {
            "light": "—",
            "rank": str(summary.get("guardian_rank") or 0),
            "class_label": "",
            "last_played": fmt_rel(summary.get("date_last_played") or ""),
        }

    logger.info(
        f"[player_stats] 名片 | {name} | 徽章={'有' if banner_emblem_src else '无'} "
        f"| meta={player_meta}"
    )
    return {"name": name, "banner_emblem_src": banner_emblem_src, "player_meta": player_meta}


def _base_card(
    banner: dict[str, Any],
    subtitle: str,
    chips: list[str],
    footer_right: str,
) -> dict[str, Any]:
    """所有玩家卡的公共骨架（title / banner / chips / footer）。"""
    return {
        "title": banner["name"],
        "subtitle": subtitle,
        "chips": chips,
        "screenshot_src": "",
        "banner_emblem_src": banner["banner_emblem_src"],
        "player_meta": banner["player_meta"],
        "footer_left": "机灵大哥 · 数据来自 Bungie API",
        "footer_right": footer_right,
    }


# ---------------------------------------------------------------------------
# 三、/智谋 —— 四模块（名片 / 成就网格 / 生涯数据 / 最近对局）
# ---------------------------------------------------------------------------
async def _objective_overcompletion(obj_hashes: list[int]) -> dict[int, bool]:
    """objectiveHash → ``allowOvercompletion``（进度能否超过目标值 = 能否累计次数）。

    ⚠️ `DestinyObjectiveDefinition` **不在** `manifest_db.ALLOWED_DEFINITION_TABLES`
    里，`get_definitions()` 会直接 raise ValueError ⇒ 只能拿公开的
    `get_manifest_db()` 自己发一条只读 SQL。且表里 id 是**带符号**存的，
    必须 `to_signed_hash`，否则负 hash 会被静默漏掉（2026-09-24 探针第一版
    因此只查到 7/31 条目标，把「可多次完成」误判成了 2 条）。
    """
    if not obj_hashes:
        return {}
    out: dict[int, bool] = {}
    async with manifest_db.get_manifest_db() as conn:
        for start in range(0, len(obj_hashes), 400):
            chunk = obj_hashes[start : start + 400]
            placeholders = ",".join("?" * len(chunk))
            cursor = await conn.execute(
                f"SELECT id, json FROM DestinyObjectiveDefinition WHERE id IN ({placeholders})",
                [to_signed_hash(h) for h in chunk],
            )
            for row_id, blob in await cursor.fetchall():
                try:
                    definition = json.loads(blob)
                except (TypeError, ValueError):
                    continue
                out[to_unsigned_hash(row_id)] = bool(definition.get("allowOvercompletion"))
    return out


async def _gambit_achievements(
    membership_type: int, membership_id: str, access_token: str
) -> list[dict[str, Any]]:
    """模块二：智谋成就 —— 只取**游戏内可多次完成**（带完成次数）的那几条。

    用户 2026-09-24 要求：
      · 最多显示 6 条（凑不满就 3~4 条，卡片网格自适应：≤4 一条排开、6 条排两排）；
      · 每条显示**完成次数**，**1 次也写「1 次」**，不再出现「已达成 / 已完成」。

    判据（真机探针 `_probe_gambit_ach.py` 定论，不再维护手写 hash 名单）：
      · 节点 97371225「智谋」共 18 条 record，顺序即游戏内成就页顺序；
      · **可多次完成** = 目标的 ``allowOvercompletion == true``（进度能超过目标值 ⇒
        游戏内以计数展示）。本账户实测 18 条里满足 9 条：精英三职业 / 黑暗纪元军械库 /
        全赛季智谋 / 狩猎鹘鹰 / 光能对决 / 保护跑手 / 神话；其余是「达成一次就完事」型。
      · **多条目标的 record** 只有各目标 ``completionValue`` 一致（同一量纲）才允许求和，
        否则略过 —— 精英三职业的 5 个目标是胜场 40 / 击杀 5000 / 萤光 2500 / … 混杂，
        求和毫无意义（这条规则把它们挡在外面，同时保留「全赛季智谋」「狩猎鹘鹰」）。
      · 排序：**单目标优先**（数字最干净），其次按节点顺序；取前 6 条。
      · **完成次数** = ``Σ progress ÷ 目标值``：目标为 1 时就是累计次数（神话=3 次），
        目标为 10 且进度 10 时是 1 次完成（光能对决）；未满一轮则显示 0 次。

    数据源：record 定义走 `get_definitions`（白名单内）；``allowOvercompletion`` 走
    上面那个只读 SQL；**完成次数**直接来自组件 900（``objectives[].progress``），
    不需要任何额外请求。整段可失败：任一步拿不到就返回 ``[]``，模块二整块隐藏。
    """
    try:
        node = await manifest_db.get_definition(
            "DestinyPresentationNodeDefinition", GAMBIT_ACHIEVEMENT_NODE
        )
    except manifest_db.ManifestNotReady as exc:
        logger.warning(f"[player_stats] 智谋成就节点缺失 | {type(exc).__name__}: {exc}")
        return []
    children = ((node or {}).get("children") or {}).get("records") or []
    ordered = [
        to_unsigned_hash(child.get("recordHash"))
        for child in children
        if child.get("recordHash")
    ]
    if not ordered:
        logger.warning("[player_stats] 智谋成就节点里没有 record，成就网格留空")
        return []

    try:
        definitions = await manifest_db.get_definitions(manifest_db.RECORD_TABLE, ordered)
    except (manifest_db.ManifestNotReady, ValueError) as exc:
        logger.warning(f"[player_stats] 智谋成就定义缺失 | {type(exc).__name__}: {exc}")
        return []

    objective_hashes: list[int] = []
    for record_hash in ordered:
        objective_hashes.extend(
            to_unsigned_hash(h)
            for h in ((definitions.get(record_hash) or {}).get("objectiveHashes") or [])
        )
    try:
        overcompletion = await _objective_overcompletion(objective_hashes)
    except Exception as exc:  # noqa: BLE001 - 判定不出来就整块隐藏，不猜
        logger.warning(f"[player_stats] 智谋成就目标定义拉取失败 | {type(exc).__name__}: {exc}")
        return []

    try:
        records = await bungie_api.get_records_detail(
            membership_type, membership_id, access_token=access_token
        )
    except Exception as exc:  # noqa: BLE001 - 成就是加分项，不能拖垮整张卡
        logger.warning(f"[player_stats] Records 组件拉取失败，成就网格留空 | {exc}")
        records = {}
    if not records:
        return []

    picked: list[tuple[int, int, dict[str, Any]]] = []
    for index, record_hash in enumerate(ordered):
        definition = definitions.get(record_hash) or {}
        props = definition.get("displayProperties") or {}
        entry = records.get(record_hash) or {}
        live = entry.get("objectives") or []
        obj_def_hashes = [
            to_unsigned_hash(h) for h in (definition.get("objectiveHashes") or [])
        ]
        if not live or not obj_def_hashes:
            continue  # 没有实时进度就没法显示次数（如「智谋比赛」只统计总场次）
        if not all(overcompletion.get(h) for h in obj_def_hashes):
            continue  # 一次性成就（不朽者/滚出去…）不进这一块
        targets = {max(1, int(obj.get("completionValue") or 0)) for obj in live}
        if len(targets) > 1:
            continue  # 多目标量纲不一致（精英三职业）⇒ 求和无意义，略过
        target = targets.pop()
        count = sum(int(obj.get("progress") or 0) for obj in live) // target
        done = bool(int(entry.get("state") or 0) & 1) or all(
            bool(obj.get("complete")) for obj in live
        )
        picked.append(
            (
                0 if len(live) == 1 else 1,  # 单目标优先
                index,
                {
                    "name": (props.get("name") or "").strip() or "未知成就",
                    "desc": (props.get("description") or "").strip(),
                    "icon": (props.get("icon") or "").strip(),
                    "done": done,
                    "count": count,
                },
            )
        )

    picked.sort(key=lambda item: (item[0], item[1]))
    selected = picked[:GAMBIT_ACHIEVEMENT_LIMIT]

    icons = [item[2]["icon"] for item in selected if item[2]["icon"]]
    icon_map = await image_cache.ensure_many(icons, image_cache.KIND_ICONS) if icons else {}

    rows: list[dict[str, Any]] = []
    for _single, _index, item in selected:
        local = icon_map.get(item["icon"]) if item["icon"] else None
        rows.append(
            {
                "name": item["name"],
                "desc": item["desc"],
                "icon_src": Path(local).as_uri() if local else "",
                "done": item["done"],
                # 用户要求：只显示次数，1 次也写「1 次」，永不显示「已达成/已完成」
                "progress": f"{item['count']} 次",
            }
        )
    logger.info(
        f"[player_stats] 智谋成就 | 可多次完成命中 {len(picked)} 条，取前 {len(rows)} 条 | "
        + "、".join(f"{r['name']}({r['progress']})" for r in rows)
    )
    return rows


async def _gambit_matches(
    entries: list[dict[str, Any]], membership_id: str = ""
) -> list[dict[str, Any]]:
    """模块四：最近 20 场智谋。

    用户 2026-09-24 定稿版式（对齐 PVP 战绩参考图）：
        [智谋 logo / 相对时间] [智谋 / 地图名] [胜·负 / 时长]
        [萤光存入 / 入侵击杀] [武器①②：图标 + 名称 + 击杀]
    ★ 口径变更：**KDA → 萤光存入 + 入侵击杀**（用户选定）。
      这两项只在 PGCR 的 ``extended.values`` 里（历史条目完全没有），所以每场都要拉一次
      PGCR —— `get_pgcr` 落数据库缓存 7 天，冷启动 20 场并发 12，实测可接受。
    """
    recent = sorted(
        entries, key=lambda e: str(e.get("period") or ""), reverse=True
    )[:GAMBIT_MATCH_LIMIT]
    if not recent:
        return []

    # 地图定义（referenceId → 活动名）
    hashes = [
        int(((entry.get("activityDetails") or {}).get("referenceId")) or 0) for entry in recent
    ]
    definitions: dict[int, dict[str, Any]] = {}
    if any(hashes):
        try:
            definitions = await manifest_db.get_definitions(
                manifest_db.ACTIVITY_TABLE, [h for h in hashes if h]
            )
        except (manifest_db.ManifestNotReady, ValueError) as exc:
            logger.warning(f"[player_stats] 智谋地图定义缺失 | {type(exc).__name__}: {exc}")

    # 模式图标（mode 63 的 Manifest 图标，一条全卡通用）
    mode_icon_src = ""
    try:
        mode_list = await manifest_db.list_activity_mode_definitions()
        icon = next(
            (
                m.get("icon")
                for m in mode_list
                if int(m.get("mode_type") or 0) == GAMBIT_MODE and m.get("icon")
            ),
            "",
        )
        if icon:
            local = (await image_cache.ensure_many([icon], image_cache.KIND_ICONS)).get(icon)
            mode_icon_src = Path(local).as_uri() if local else ""
    except (manifest_db.ManifestNotReady, ValueError):
        pass

    # 每场拉 PGCR：萤光存入 / 入侵击杀 / 使用武器
    sem = asyncio.Semaphore(_MATCH_PGCR_CONCURRENCY)

    async def _pull(entry: dict[str, Any]) -> dict[str, Any] | None:
        instance = str(((entry.get("activityDetails") or {}).get("instanceId")) or "")
        if not instance:
            return None
        async with sem:
            report = await bungie_api.get_pgcr(instance)
        mine = None
        for item in report.get("entries") or []:
            info = (item.get("player") or {}).get("destinyUserInfo") or {}
            if str(info.get("membershipId") or "") == str(membership_id):
                mine = item
                break
        if mine is None:
            return None
        extended = (mine.get("extended") or {})
        stats = extended.get("values") or {}

        def _ext(name: str) -> float:
            basic = ((stats.get(name) or {}).get("basic")) or {}
            raw = basic.get("value")
            return float(raw) if isinstance(raw, (int, float)) else 0.0

        guns: list[dict[str, int]] = []
        for weapon in extended.get("weapons") or []:
            kills = ((weapon.get("values") or {}).get("uniqueWeaponKills") or {}).get("basic") or {}
            value = kills.get("value")
            if isinstance(value, (int, float)) and value > 0:
                guns.append(
                    {
                        "hash": int(weapon.get("referenceId") or 0) & 0xFFFFFFFF,
                        "kills": int(value),
                    }
                )
        guns.sort(key=lambda g: -g["kills"])
        return {
            "motes": int(_ext("motesDeposited")),
            "invasion_kills": int(_ext("invasionKills")),
            "guns": guns[:GAMBIT_MATCH_GUNS],
        }

    pulled = await asyncio.gather(*(_pull(entry) for entry in recent))

    # 武器名 + 图标（只取每场前 N 把的并集，批量一次拿完）
    wanted: list[int] = []
    for item in pulled:
        for gun in (item or {}).get("guns") or []:
            if gun["hash"] and gun["hash"] not in wanted:
                wanted.append(gun["hash"])
    weapon_defs: dict[int, dict[str, Any]] = {}
    weapon_icons: dict[int, str] = {}
    if wanted:
        weapon_defs = await manifest_db.get_definitions("DestinyInventoryItemDefinition", wanted)
        icon_paths = sorted(
            {
                ((weapon_defs.get(h) or {}).get("displayProperties") or {}).get("icon") or ""
                for h in wanted
            }
            - {""}
        )
        if icon_paths:
            mapping = await image_cache.ensure_many(icon_paths, image_cache.KIND_ICONS)
            for h in wanted:
                icon = ((weapon_defs.get(h) or {}).get("displayProperties") or {}).get("icon") or ""
                local = mapping.get(icon) if icon else None
                weapon_icons[h] = Path(local).as_uri() if local else ""

    def _value(entry: dict[str, Any], key: str) -> float:
        basic = ((entry.get("values") or {}).get(key) or {}).get("basic") or {}
        raw = basic.get("value")
        return float(raw) if isinstance(raw, (int, float)) else 0.0

    rows: list[dict[str, Any]] = []
    for entry, item in zip(recent, pulled):
        details = entry.get("activityDetails") or {}
        definition = definitions.get(to_unsigned_hash(int(details.get("referenceId") or 0))) or {}
        standing = _value(entry, "standing")
        extra = item or {}
        rows.append(
            {
                "mode_icon_src": mode_icon_src,
                "mode": "智谋",
                "map": ((definition.get("displayProperties") or {}).get("name") or "").strip()
                or "智谋对局",
                "win": standing == 0,
                "result": "胜利" if standing == 0 else ("失败" if standing == 1 else "平局"),
                "sub": _fmt_duration(_value(entry, "activityDurationSeconds")),
                "stat1": f"萤光 {extra.get('motes', 0)}",
                "stat2": f"入侵击杀 {extra.get('invasion_kills', 0)}",
                "guns": [
                    {
                        "name": (
                            ((weapon_defs.get(gun["hash"]) or {}).get("displayProperties") or {}).get(
                                "name"
                            )
                            or f"#{gun['hash']}"
                        ).strip(),
                        "icon_src": weapon_icons.get(gun["hash"], ""),
                        "kills": gun["kills"],
                    }
                    for gun in extra.get("guns") or []
                ],
                "time": fmt_rel(str(entry.get("period") or "")) or "—",
                "period": str(entry.get("period") or ""),  # 供排序/排查用（模板不渲染）
            }
        )
    return rows


async def build_gambit_card_data(
    membership_type: int, membership_id: str, display_name: str = "", access_token: str = ""
) -> dict[str, Any]:
    """智谋生涯：总局数 / 胜率 / KD / KDA / 最长连胜（活动模式 63）。"""
    character_ids = await bungie_api.get_character_ids(membership_type, membership_id, access_token)
    entries = await bungie_api.get_activity_history(
        membership_type, membership_id, character_ids, access_token, mode=GAMBIT_MODE
    )

    def value(entry: dict[str, Any], key: str) -> float:
        basic = ((entry.get("values") or {}).get(key) or {}).get("basic") or {}
        raw = basic.get("value")
        return float(raw) if isinstance(raw, (int, float)) else 0.0

    total = len(entries)
    wins = losses = kills = deaths = assists = 0.0
    seconds = 0.0
    for entry in entries:
        standing = value(entry, "standing")
        if standing == 0:
            wins += 1
        elif standing == 1:
            losses += 1
        kills += value(entry, "kills")
        deaths += value(entry, "deaths")
        assists += value(entry, "assists")
        seconds += value(entry, "timePlayedSeconds")

    # 最长连胜：按时间正序，数 standing==0 的最长连续段
    ordered = sorted(entries, key=lambda e: str(e.get("period") or ""))
    best_streak = current = 0
    for entry in ordered:
        if value(entry, "standing") == 0:
            current += 1
            best_streak = max(best_streak, current)
        else:
            current = 0

    draws = max(0, total - int(wins) - int(losses))
    win_rate = (wins * 100 / total) if total else 0.0
    kd = (kills / deaths) if deaths else float(kills)
    kda = ((kills + assists) / deaths) if deaths else float(kills + assists)

    banner = await build_player_banner(membership_type, membership_id, display_name, access_token)
    data = _base_card(
        banner,
        "智谋 · 生涯统计",
        [f"{total} 场", f"胜率 {win_rate:.0f}%", f"KD {kd:.2f}"],
        "GAMBIT · career",
    )
    last_played = fmt_bjt(str((ordered[-1].get("period") if ordered else "") or ""))
    achievements, matches = await asyncio.gather(
        _gambit_achievements(membership_type, membership_id, access_token),
        _gambit_matches(entries, membership_id),
    )
    data.update(
        {
            "core": [
                {"label": "总局数", "value": _fmt_int(total)},
                {"label": "胜率", "value": f"{win_rate:.1f}%" if total else "—"},
                {"label": "KD", "value": _fmt_float(kd) if total else "—"},
                {"label": "KDA", "value": _fmt_float(kda) if total else "—"},
            ],
            "details": [
                {"label": "最长连胜", "value": f"{best_streak} 连" if best_streak else "—"},
                {"label": "战绩", "value": f"{int(wins)} 胜 {int(losses)} 负" + (f" {draws} 平" if draws else "")},
                {"label": "累计时长", "value": _fmt_duration(seconds)},
                {"label": "场均击杀", "value": _fmt_float(kills / total, 1) if total else "—"},
                {"label": "场均助攻", "value": _fmt_float(assists / total, 1) if total else "—"},
                {"label": "场均死亡", "value": _fmt_float(deaths / total, 1) if total else "—"},
            ],
            "achievements": achievements,
            "matches": matches,
            "total_kills": _fmt_int(int(kills)),
            "total_deaths": _fmt_int(int(deaths)),
            "last_played": last_played or "—",
            "text_fallback": (
                f"智谋生涯：{total} 场，胜率 {win_rate:.1f}%，KD {kd:.2f}，KDA {kda:.2f}，"
                f"最长连胜 {best_streak}"
            ),
        }
    )
    return data


# ---------------------------------------------------------------------------
# 五、/生涯 —— 三区块（赛季历程 / 职业明细 / 活动类型拆分）
# ---------------------------------------------------------------------------
# 三个区块都要「按时间 / 按模式」聚合活动历史，而全量历史一次要翻
# 3 角色 × 最多 8 页（实测重度账号 ~5600 条、20+ 次请求），绝不能每次指令都重来
# ⇒ 加 TTL 缓存（同一账号 10 分钟内复用）。
_HISTORY_TTL = 3600.0  # Y 批：翻页深度上去后冷启动 ~1 分钟，缓存延长到 1 小时
_HISTORY_CACHE_MAX = 3  # 最多缓存 3 个账号，防内存无界
_history_cache: dict[str, tuple[float, list[dict[str, Any]]]] = {}

# 活动类型归并：把细碎的活动模式并成玩家心智里的「大类」。
# 只归并两族（打击系 / 熔炉系），其余一律沿用 Manifest 的 modeType 名 ——
# 归并太狠会把「永恒挑战」「无序边界」这类独立玩法也吞掉，反而看不出玩过什么。
_ACTIVITY_TYPE_GROUPS: dict[str, set[int]] = {
    "突袭任务": {4},
    "地牢": {82},
    "打击 / 日落": {3, 16, 18, 46},
    "熔炉竞技场": {5, 10, 25, 31, 32, 37, 43, 44, 45, 48, 59, 71, 73, 91, 93},
    "智谋": {63},
    "奥斯里斯试炼": {84},
    "探索": {6},
    "剧情": {2},
}
_ACTIVITY_TYPE_BY_MODE: dict[int, str] = {
    mode: label for label, modes in _ACTIVITY_TYPE_GROUPS.items() for mode in modes
}


# 职业图标：DestinyClassDefinition **没有图标**（hasIcon=False，实测），真正的职业
# 标记在展示节点上 —— 名字就叫「泰坦 / 猎人 / 术士」的那些节点图标（几十个节点
# 图标完全一致，是同一个文件）。第一次用时扫一次 Manifest，之后进程内缓存。
_CLASS_NODE_NAMES: dict[int, str] = {0: "泰坦", 1: "猎人", 2: "术士"}
_class_icon_cache: dict[int, str] | None = None
_class_icon_url_cache: dict[int, str] | None = None


async def _class_icons() -> dict[int, str]:
    """``{class_type: Manifest 相对图标路径}``（拿不到就返回空 dict）。"""
    global _class_icon_cache
    if _class_icon_cache is not None:
        return _class_icon_cache
    mapping: dict[int, str] = {}
    try:
        nodes = await manifest_db.list_presentation_nodes()
    except manifest_db.ManifestNotReady:
        nodes = []
    for node in nodes:
        props = node.get("displayProperties") or {}
        name = (props.get("name") or "").strip()
        icon = (props.get("icon") or "").strip()
        if not name or not icon:
            continue
        for class_type, class_name in _CLASS_NODE_NAMES.items():
            if name == class_name and class_type not in mapping:
                mapping[class_type] = icon
    if mapping:
        _class_icon_cache = mapping
        logger.info(f"[player_stats] 职业图标就绪 | {mapping}")
    else:
        logger.warning("[player_stats] 职业图标一个都没取到（Manifest 未就绪？）")
    return mapping


async def _class_icon_urls() -> dict[int, str]:
    """``{class_type: file:// URL}``（进程内缓存；某职业拿不到图给空串）。"""
    global _class_icon_url_cache
    if _class_icon_url_cache is not None:
        return _class_icon_url_cache
    relative = await _class_icons()
    mapping: dict[int, str] = {}
    if relative:
        local = await image_cache.ensure_many(
            list(relative.values()), image_cache.KIND_ICONS
        )
        for class_type, path in relative.items():
            found = local.get(path)
            mapping[class_type] = Path(found).as_uri() if found else ""
    _class_icon_url_cache = mapping
    return mapping




def _entry_value(entry: dict[str, Any], key: str) -> float:
    """活动条目 ``values.<key>.basic.value``（缺失给 0）。"""
    basic = ((entry.get("values") or {}).get(key) or {}).get("basic") or {}
    raw = basic.get("value")
    return float(raw) if isinstance(raw, (int, float)) else 0.0


async def _all_activity_history(
    membership_type: int, membership_id: str, access_token: str
) -> list[dict[str, Any]]:
    """拉取全模式活动历史（带 TTL 缓存）。任何失败都降级成空列表，不抛。

    Y 批 2026-09-23：职业五分类改**全生涯**口径 —— max_pages 提到 24
    （250×24=6000 条/角色，重度玩家也够），TTL 10 分钟 → 1 小时
    （翻页深度上去之后冷启动 ~1 分钟，不能让用户每小时付多次）。
    """
    key = f"{membership_type}:{membership_id}"
    now = time.monotonic()
    cached = _history_cache.get(key)
    if cached and now - cached[0] < _HISTORY_TTL:
        return cached[1]
    try:
        character_ids = await bungie_api.get_character_ids(
            membership_type, membership_id, access_token
        )
        entries = await bungie_api.get_activity_history(
            membership_type,
            membership_id,
            character_ids,
            access_token,
            mode=None,
            max_pages=24,  # 全生涯口径：250×24=6000 条/角色（默认 8 页会截断老记录）
        )
    except Exception as exc:  # noqa: BLE001 - 历史拉不到只是三个区块留空，不打死亡牌
        logger.warning(
            f"[player_stats] 全量活动历史拉取失败（/生涯 分区块将留空）| "
            f"{type(exc).__name__}: {exc}"
        )
        entries = []
    if len(_history_cache) >= _HISTORY_CACHE_MAX:
        oldest = min(_history_cache, key=lambda k: _history_cache[k][0])
        _history_cache.pop(oldest, None)
    _history_cache[key] = (now, entries)
    logger.info(f"[player_stats] /生涯 活动历史就绪 | {key} | 条目={len(entries)}")
    return entries


async def _season_rows(
    entries: list[dict[str, Any]],
    characters: list[dict[str, Any]],
    membership_type: int = 0,
    membership_id: str = "",
    access_token: str = "",
) -> list[dict[str, Any]]:
    """区块一：赛季历程（四列海报墙）——按赛季从旧到新铺满。

    版式（用户 2026-09-23 定稿）：一行四列，每格
    ``[海报（铺满、无边框无圆角）] [赛季名 13px 加粗] [Lv.XX + 时长] [日均 · 挂机]``。
    ``Lv.XX`` = 该赛季**季票等级**（组件 202）：一个赛季可能有多段季票（约半年一段），
    取各段最大等级；历史赛季的等级 Bungie 也留档，所以每格都能显示真实 Lv。

    海报**只读本地** ``data/images/season_posters/<赛季名>.jpg``（压缩件 720px），
    零网络请求；没有海报文件的赛季走深色兜底格（不造假图、不留空白）。

    口径（2026-09-22 探针定论，未变）：
    · 游玩 = Σ timePlayedSeconds；
    · 挂机 = Σ max(0, 活动时长 − 游玩时长)，**只统计真正打完（completed=1）的对局**；
    · 未玩过的赛季照样占一格（0 场 / 0.0 小时），保证赛季墙完整。
    """
    try:
        seasons = await manifest_db.list_season_definitions()
    except manifest_db.ManifestNotReady:
        logger.info("[player_stats] Manifest 未就绪，/生涯 赛季历程留空")
        return []
    if not seasons:
        return []
    # ★ 按季票窗口拆分「一条定义含多段」的赛季：Bungie 从 S28 起把一整年打包成一条
    #   SeasonDefinition，内部两段季票（2025-12-02→2026-06-09→2099）分别是
    #   「赛季：反叛」与「凯旋纪念碑」—— 不拆的话赛季墙会少一格（用户 2026-09-23 报缺）。
    #   拆分表见 season_mapping.SEASON_SPLITS，未登记的赛季原样返回。
    seasons = season_mapping.expand_seasons(seasons)

    ordered = [
        s for s in seasons if _parse_utc(s.get("start")) and _parse_utc(s.get("end"))
    ]
    windows: list[tuple[datetime, datetime, dict[str, Any]]] = []
    for idx, season in enumerate(ordered):
        start = _parse_utc(season.get("start"))
        end = _parse_utc(season.get("end"))
        # ★ Bungie 对「当前 / 未来赛季」的 end 给的是**远期占位**（S28 = 2099-01-01）。
        #   若后面还接了更新的赛季（S29），这个占位会把 S29 的时段整段吞掉 ——
        #   匹配是「按 start 升序、命中即停」，S28 永远排在 S29 前面。
        #   ⇒ 跨度 > 400 天（＝占位）的一律用**下一个赛季的 start** 截断；
        #     只有最后一个赛季才允许保留远期 end（它本来就是「尚未结束」）。
        if (end - start).days > 400 and idx + 1 < len(ordered):
            nxt = _parse_utc(ordered[idx + 1].get("start"))
            if nxt and start < nxt <= end:
                end = nxt
        windows.append((start, end, season))

    buckets: dict[str, dict[str, Any]] = {}
    for season in seasons:
        buckets[season["name"]] = {
            "n": 0,
            "play": 0.0,
            "idle": 0.0,
            "first": None,
            "last": None,
        }
    for entry in entries:
        moment = _parse_utc(entry.get("period"))
        if moment is None:
            continue
        matched = None
        for start, end, season in windows:
            if start <= moment <= end:
                matched = season["name"]
                break
        bucket = buckets.get(matched) if matched else None
        if bucket is None:
            continue
        play = _entry_value(entry, "timePlayedSeconds")
        bucket["n"] += 1
        bucket["play"] += play
        if _entry_value(entry, "completed") >= 1:
            bucket["idle"] += max(0.0, _entry_value(entry, "activityDurationSeconds") - play)
        if bucket["first"] is None or moment < bucket["first"]:
            bucket["first"] = moment
        if bucket["last"] is None or moment > bucket["last"]:
            bucket["last"] = moment

    # 赛季等级（Lv.XX）：每段季票一个 rewardProgressionHash，Profile 里全部留档
    # ⇒ 历史赛季等级**也拿得到**（2026-09-23 探针定论）。一次 202 查询取全部哈希。
    wanted: set[int] = set()
    for season in seasons:
        wanted.update(season.get("pass_progressions") or [])
    levels: dict[int, int] = {}
    if membership_type and membership_id and wanted:
        levels = await bungie_api.get_progression_levels(
            membership_type, membership_id, wanted, access_token
        )

    rows: list[dict[str, Any]] = []
    missing: list[str] = []
    for season in seasons:  # seasons 已按开始时间升序 → 旧 → 新
        bucket = buckets[season["name"]]
        start = _parse_utc(season["start"])
        end = _parse_utc(season["end"])
        days = 1
        if bucket["n"] and bucket["first"] and bucket["last"]:
            lo = max(start, bucket["first"]) if start else bucket["first"]
            hi = min(end, bucket["last"]) if end else bucket["last"]
            days = max(1, (hi - lo).days + 1) if (lo and hi) else 1
        # 赛季总天数：Bungie 对「当前 / 未来赛季」的 end 会给远期占位值
        # （S28 end 实测远期）—— 超过 400 天视为占位，置 0 不展示假数据。
        season_days = 0
        if start and end:
            span = (end - start).days
            if 0 <= span <= 400:
                season_days = span + 1
        # ★ 海报只认本地压缩件（data/images/season_posters/<赛季名>.jpg，720px），
        # 不走网络；缺文件就交给模板的深色兜底格（并打印缺失清单）。
        poster = season_mapping.poster_path_for_season(season)
        if not poster:
            missing.append(f"{season['name']}(S{season.get('number')})")
        # 该赛季各段季票等级取最大（一段季票 ≈ 半年，S27/S28 各两段）
        season_level = max(
            (levels.get(int(h), 0) for h in (season.get("pass_progressions") or [])),
            default=0,
        )
        rows.append(
            {
                "name": season["name"],
                "number": season.get("number") or 0,
                "poster_src": Path(poster).as_uri() if poster else "",
                # 参考图口径：[N天] = 赛季总天数；开始日期 = 赛季 start 的年-月-日
                "season_days": season_days,
                "start_date": start.strftime("%Y-%m-%d") if start else "—",
                "plays": bucket["n"],
                "play_hours": _fmt_hours_value(bucket["play"]),
                "daily": f"{bucket['play'] / 3600 / days:.1f}" if bucket["n"] else "0.0",
                "idle": _fmt_hours_value(bucket["idle"]),
                # 季票等级（0 = 无记录，模板自动省略 Lv. 前缀）
                "level": season_level,
            }
        )
    if missing:
        logger.info("[player_stats] 赛季海报缺失（走深色兜底）：" + "、".join(missing))
    return rows


async def _class_rows(
    banner: dict[str, Any],
    characters: list[dict[str, Any]],
    entries: list[dict[str, Any]],
) -> list[dict[str, Any]]:
    """区块二：三职业块（X-3：删「总计」，时长改四大分类）。

    每块 = **该角色当前佩戴徽章的横幅名片**（组件 200 的 emblemHash →
    DestinyInventoryItemDefinition.secondaryIcon，全宽游戏内比例）
    + 职业图标 + 职业名 + 游玩时长 / 挂机时长 + 四大分类时长 chips。

    · 游玩时长取组件 200 的 ``minutesPlayedTotal``（Bungie 的权威累计值）；
    · 挂机时长按活动历史口径（completed=1 的对局里 活动时长−游玩时长）；
    · chips（X-3 用户：不要细分，就四类）= 先锋 / 突袭 / 熔炉 / 智谋，
      按活动历史 ``activityDetails.modes`` 集合判定（最具体优先），
      时长为该角色该类别生涯累计（历史条目聚合口径）；
    · 「总计」块已删（X-3 用户要求）。
    """
    # 五大分类（Y 批 2026-09-23 用户：加地牢；突袭含众神殿；各类含全部对应模式）：
    # modes 集合命中即归（互斥，按最具体优先：智谋→突袭→地牢→熔炉→先锋）。
    # · 突袭=4：众神殿（Pantheon）活动的 activityModeTypes 就是 [4,7]，天然包含；
    # · 地牢=82；
    # · 熔炉=5（AllPvP 汇总模式，试炼/铁旗/快速游戏等条目全带 5）；
    # · 智谋=63/64/75（智谋 + 智谋Prime）；
    # · 先锋=3/16/17/18/46/47/86（打击 / 日落 / 巅峰日落 / 打击任务 / 计分日落 / 攻势）。
    _CAT_ORDER = ("vanguard", "raid", "dungeon", "pvp", "gambit")
    _CAT_LABEL = {
        "vanguard": "先锋",
        "raid": "突袭",
        "dungeon": "地牢",
        "pvp": "熔炉",
        "gambit": "智谋",
    }
    _CAT_ICON_MODE = {"vanguard": 3, "raid": 4, "dungeon": 82, "pvp": 5, "gambit": 63}
    _CAT_MODES = {
        "gambit": {63, 64, 75},
        "raid": {4},
        "dungeon": {82},
        "pvp": {5},
        "vanguard": {3, 16, 17, 18, 46, 47, 86},
    }

    def classify(modes: set[int]) -> str:
        for cat in ("gambit", "raid", "dungeon", "pvp", "vanguard"):
            if modes & _CAT_MODES[cat]:
                return cat
        return ""

    per_char: dict[str, dict[str, Any]] = {}
    for entry in entries:
        character_id = str(entry.get("characterId") or "")
        if not character_id:
            continue
        bucket = per_char.setdefault(
            character_id,
            {
                "idle": 0.0,
                "cats": {
                    "vanguard": 0.0,
                    "raid": 0.0,
                    "dungeon": 0.0,
                    "pvp": 0.0,
                    "gambit": 0.0,
                },
            },
        )
        play = _entry_value(entry, "timePlayedSeconds")
        if _entry_value(entry, "completed") >= 1:
            bucket["idle"] += max(0.0, _entry_value(entry, "activityDurationSeconds") - play)
        raw_modes = (entry.get("activityDetails") or {}).get("modes") or []
        try:
            mode_set = {int(m) for m in raw_modes}
        except (TypeError, ValueError):
            mode_set = set()
        cat = classify(mode_set)
        if cat:
            bucket["cats"][cat] += play

    # ---- 分类图标（模式 Manifest 图标，四类各一）----
    mode_icon_src: dict[int, str] = {}
    try:
        modes = await manifest_db.list_activity_mode_definitions()
        icon_by_type: dict[int, str] = {}
        for item in modes:
            mode_type = int(item.get("mode_type") or 0)
            if item.get("icon") and mode_type not in icon_by_type:
                icon_by_type[mode_type] = item["icon"]
        wanted = [_CAT_ICON_MODE[c] for c in _CAT_ORDER]
        local_map = await image_cache.ensure_many(
            [icon_by_type[m] for m in wanted if icon_by_type.get(m)], image_cache.KIND_ICONS
        )
        for m in wanted:
            found = local_map.get(icon_by_type.get(m, ""))
            if found:
                mode_icon_src[m] = Path(found).as_uri()
    except manifest_db.ManifestNotReady:
        mode_icon_src = {}

    # ---- 徽章横幅：每角色（组件 200 emblemHash → secondaryIcon）----
    async def _emblem_banner(emblem_hash: int) -> str:
        if not emblem_hash:
            return ""
        try:
            item = await manifest_db.get_definition(
                "DestinyInventoryItemDefinition", emblem_hash
            )
        except manifest_db.ManifestNotReady:
            return ""
        secondary = ((item or {}).get("secondaryIcon") or "").strip()
        if not secondary:
            return ""
        local = await image_cache.ensure_emblem(secondary)
        return Path(local).as_uri() if local else ""

    class_icon_src = await _class_icon_urls()

    rows: list[dict[str, Any]] = []
    for char in characters:
        character_id = str(char.get("character_id") or "")
        bucket = per_char.get(character_id) or {
            "idle": 0.0,
            "cats": {
                "vanguard": 0.0,
                "raid": 0.0,
                "dungeon": 0.0,
                "pvp": 0.0,
                "gambit": 0.0,
            },
        }
        try:
            banner_src = await _emblem_banner(int(char.get("emblem_hash") or 0))
        except Exception:  # noqa: BLE001 - 名片是装饰，坏了不能拖垮整块
            banner_src = ""
        cats = [
            {
                "name": _CAT_LABEL[cat],
                "hours": _fmt_hours_short(bucket["cats"][cat]),
                "icon_src": mode_icon_src.get(_CAT_ICON_MODE[cat], ""),
            }
            for cat in _CAT_ORDER
        ]
        rows.append(
            {
                "name": CLASS_LABELS.get(char.get("class_type"), "未知"),
                "banner_src": banner_src,
                "icon_src": class_icon_src.get(char.get("class_type"), ""),
                # Z 批 2026-09-23 参考图版式：右侧时长列统一「数值+h」（_fmt_hours_short），
                # 模板不再拼单位；「生涯时长」更名「游玩时长」对齐参考图。
                "hours": _fmt_hours_short((char.get("minutes_played_total") or 0) * 60),
                "idle": _fmt_hours_short(bucket["idle"]),
                "modes": cats,
            }
        )
    return rows


async def _career_characters(
    membership_type: int,
    membership_id: str,
    access_token: str,
    snap_chars: list[dict[str, Any]] | None,
) -> list[dict[str, Any]]:
    """/生涯 的角色明细来源：档案直读优先，miss 回落 API（与试点前一致）。

    `snap_chars` 是 guardian.read_profile_snapshot 校验过形状的角色列表
    （与 bungie_api.get_character_details 返回同构）；为空/None 时走原路径。
    """
    if snap_chars:
        return snap_chars
    return await bungie_api.get_character_details(
        membership_type, membership_id, access_token
    )


async def build_career_card_data(
    membership_type: int, membership_id: str, display_name: str = "", access_token: str = ""
) -> dict[str, Any]:
    """生涯两区块（2026-09-23 按用户参考图二次重做）：赛季历程（两列小格）+ 职业块。

    数据源：
    · 组件 100（档案）—— 守护者等级 / 名字（名片用）
    · 组件 200（角色）—— 职业 / 光等 / 累计时长 / 当前佩戴徽章（职业块名片横幅）
    · 组件 900（成就）—— 已获得成就数（banner chip）
    · 账号统计端点 —— 累计击杀 / 最高光等（banner chip）
    · 全模式活动历史 —— 两个区块的聚合底座（TTL 缓存 10 分钟）

    性能：冷启动要翻 3 角色 × 最多 8 页活动历史（~24 次请求，实测 ~25s），
    所以①所有请求并发发（gather），②历史结果按账号 TTL 缓存 10 分钟。
    热调用（10 分钟内第二次）只要 ~1s。

    GuardianProfile 档案直读试点（2026-10-14）：档案 ACTIVE 且 24h 内更新 ⇒
    身份/角色数据（summary + characters）直读 player_data，跳过对应 API；
    miss / 过期 / 形状不符自动回落既有链路（`guardian.read_profile_snapshot`
    只读、永不抛，认不出就返回 None）。其余数据源（records/stats/history）不变。
    """
    # 档案直读快照（None ⇒ 全部走既有链路，与试点前逐行为一致）
    snapshot = await guardian.read_profile_snapshot(membership_type, membership_id)
    if snapshot:
        logger.info(
            f"[career] 档案直读生效 | {membership_type}/{membership_id} | "
            f"角色={len(snapshot.get('characters') or [])} | "
            f"metrics={'有' if snapshot.get('metrics') else '无'}"
        )
    snap_chars = (snapshot or {}).get("characters") if snapshot else None

    banner, characters, records, stats, entries = await asyncio.gather(
        build_player_banner(
            membership_type, membership_id, display_name, access_token, snapshot=snapshot
        ),
        # 档案角色列表新鲜 ⇒ 免一次组件 200 请求；否则原路径（KV 缓存兜底）
        _career_characters(membership_type, membership_id, access_token, snap_chars),
        bungie_api.get_records_detail(
            membership_type, membership_id, access_token=access_token
        ),
        bungie_api.get_account_stats(membership_type, membership_id),
        _all_activity_history(membership_type, membership_id, access_token),
    )

    seasons, classes = await asyncio.gather(
        _season_rows(
            entries, characters, membership_type, membership_id, access_token
        ),
        _class_rows(banner, characters, entries),
    )
    total_minutes = sum(c.get("minutes_played_total") or 0 for c in characters)
    max_light = max((c.get("light") or 0 for c in characters), default=0)
    redeemed = sum(1 for entry in records.values() if int(entry.get("state") or 0) & 1)
    pve = stats.get("pve") or {}

    chips = [
        f"总时长 {_fmt_hours(total_minutes)}",
        f"当前光等 {_fmt_int(max_light)}" if max_light else "守护者",
    ]
    if pve.get("kills"):
        chips.append(f"总击杀 {_fmt_int(int(pve['kills']))}")
    chips.append(f"已获成就 {_fmt_int(redeemed)}")

    data = _base_card(banner, "生涯总览", chips, "CAREER · summary")
    data.update(
        {
            "seasons": seasons,
            "classes": classes,
            "text_fallback": (
                f"生涯：总时长 {_fmt_hours(total_minutes)}，当前光等 {max_light}，"
                f"赛季 {len(seasons)} 个，角色 {max(0, len(classes) - 1)} 个"
            ),
        }
    )
    return data


# ---------------------------------------------------------------------------
# 六、/称号
# ---------------------------------------------------------------------------
async def build_titles_card_data(
    membership_type: int, membership_id: str, display_name: str = "", access_token: str = ""
) -> dict[str, Any]:
    """称号与封印：现有称号（活跃）+ 传承称号（历史赛季），含各自进度。"""
    catalog = await gear_catalog.load_title_catalog()
    records = await bungie_api.get_records_detail(
        membership_type, membership_id, access_token=access_token
    )
    view = gear_catalog.build_title_view(catalog, records)

    for bucket in ("current", "legacy"):
        await _icon_map(view[bucket], image_cache.KIND_RECORDS)

    # 用户要求：图标缺失（Manifest 里没路径，或下载失败）必须能查出来是哪几个称号
    missing = [
        item["title"]
        for item in view["current"] + view["legacy"]
        if not item.get("icon_src")
    ]
    have = len(view["current"]) + len(view["legacy"]) - len(missing)
    if missing:
        logger.warning(
            f"[称号] 图标缺失 {len(missing)} / {have + len(missing)} 个（已回退首字徽标）"
            f" | 缺失名单：{'、'.join(missing)}"
        )
    else:
        logger.info(f"[称号] 全部 {have} 个称号图标就绪")

    # 当前佩戴的称号（组件 200 的 titleRecordHash → 称号名）
    equipped = ""
    try:
        characters = await bungie_api.get_character_details(
            membership_type, membership_id, access_token
        )
        equipped_hash = next(
            (c.get("title_record_hash") for c in characters if c.get("title_record_hash")), 0
        )
        if equipped_hash:
            for item in view["current"] + view["legacy"]:
                if item["hash"] == equipped_hash:
                    equipped = item["title"]
                    break
    except Exception as exc:  # noqa: BLE001 - 只影响一个 chip，不能让它打死整张卡
        logger.warning(f"[player_stats] 佩戴称号解析失败（忽略）| {type(exc).__name__}: {exc}")

    banner = await build_player_banner(membership_type, membership_id, display_name, access_token)
    chips = [
        f"已获得 {view['owned_total']} / {view['total']}",
        f"现有 {len(view['current'])} · 传承 {len(view['legacy'])}",
    ]
    if equipped:
        chips.append(f"当前佩戴 {equipped}")

    data = _base_card(banner, "称号与封印", chips, "TITLES · seals")
    data.update(
        {
            "current": view["current"],
            "legacy": view["legacy"],
            "owned_total": view["owned_total"],
            "total": view["total"],
            "equipped": equipped,
            "text_fallback": (
                f"称号：已获得 {view['owned_total']}/{view['total']}"
                + (f"，当前佩戴 {equipped}" if equipped else "")
            ),
        }
    )
    return data
