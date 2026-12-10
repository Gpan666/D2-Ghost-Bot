# -*- coding: utf-8 -*-
"""机灵大哥 · 后台预取（只预取 phase + records，空间小、收益大）。

只预取两类「体积小、命中收益大」的缓存，其余一律按需拉：
    1. ``pgcr:phase:{iid}``    —— fullrun 最贵的一段（冷 ~49s → 命中 ~38ms）
    2. ``records:{mt}:{mid}``  —— /raid、/地牢、/称号 共用，省 ~2s
不预取：profile 组件（按需 ~1s）、活动历史（变化快，按需 ~3s）、完整 PGCR（体积太大）。

设计约束（来自需求）：
    · 复用现有 cache 表，**不新建表 / 不改模板 / 不改插件**；
    · 预取任何失败都只记日志，**绝不影响主流程**；
    · 名单 = users 表绑定用户 ∪ PREFETCH_PLAYERS 白名单，再剔除隐私受限 / 长期不活跃；
    · 名单为空 → 直接跳过本轮。

入口
----
    · 定时：``bot.py`` 用 nonebot-plugin-apscheduler 注册，每天 ``PREFETCH_HOUR:00`` 跑一次；
    · 手动：``python -m core.prefetch --once``（容器内 cwd 即 src，可直接跑）。

缓存键约定（全部复用 cache 表）
------------------------------
    prefetch:state:{mt}:{mid}  → {"ids": [...], "ts": iso, "last_period": iso, "name": str}
                                 TTL = 30 天（记录上次已预取的 instanceId 集合，做增量 diff）
    prefetch:skip:{mt}:{mid}   → {"reason": "privacy", "ts": iso}
                                 TTL = 30 天（隐私受限玩家的跳过标记，避免天天白打）
"""

from __future__ import annotations

import argparse
import asyncio
import time
from datetime import datetime, timedelta, timezone
from typing import Any

from sqlalchemy import func, select

from core import bungie_api, config
from core.bungie_api import BungieError
from core.database import get_cache, get_session, init_db, set_cache
from core.models import Cache, User
from nonebot.log import logger

# ---------------------------------------------------------------------------
# 常量
# ---------------------------------------------------------------------------
# 与 /raid fullrun 的生产候选口径保持一致（clear + 时长区间），mode=4 只含突袭。
_MIN_DURATION = 300.0
_MAX_DURATION = 6 * 3600.0
_MODE_RAID = 4

_STATE_TTL = 30 * 24 * 3600  # prefetch:state 存活 30 天
_SKIP_TTL = 30 * 24 * 3600   # prefetch:skip 存活 30 天
_INACTIVE_DAYS = 30          # 最近 30 天无活动 → 不预取

_UTC = timezone.utc


# ---------------------------------------------------------------------------
# 配置读取（调用时读，便于改 .env 后重启即生效）
# ---------------------------------------------------------------------------
def _enabled() -> bool:
    return config.setting_bool("PREFETCH_ENABLED", True)


def _whitelist_raw() -> str:
    return config.setting("PREFETCH_PLAYERS", "")


def _max_players() -> int:
    return config.setting_int("PREFETCH_MAX_PLAYERS", 50)


def _timeout_seconds() -> int:
    return config.setting_int("PREFETCH_TIMEOUT_SECONDS", 1800)


def _concurrency() -> int:
    return max(1, config.setting_int("PREFETCH_CONCURRENCY", 8))


def _player_gap_seconds() -> float:
    return float(config.setting_int("PREFETCH_PLAYER_GAP_SECONDS", 2))


def _sherpa_enabled() -> bool:
    """导师重算是否随预取一起跑（每场 PGCR 名单永久缓存 ⇒ 只有首轮贵）。"""
    return config.setting_bool("SHERPA_ENABLED", True) and config.setting_bool(
        "SHERPA_PREFETCH_ENABLED", True
    )


def prefetch_timezone() -> str:
    """定时任务时区（bot.py 注册 cron 时用）。"""
    return config.setting("PREFETCH_TZ", "Asia/Shanghai")


# ---------------------------------------------------------------------------
# 小工具
# ---------------------------------------------------------------------------
def _state_key(mt: int, mid: str) -> str:
    return f"prefetch:state:{mt}:{mid}"


def _skip_key(mt: int, mid: str) -> str:
    return f"prefetch:skip:{mt}:{mid}"


def _records_key(mt: int, mid: str) -> str:
    return f"records:{mt}:{mid}"


def _parse_iso(value: str) -> datetime | None:
    """解析活动历史里的 ISO 时间（形如 2024-06-10T14:22:33Z）。"""
    raw = (value or "").strip()
    if not raw:
        return None
    try:
        return datetime.fromisoformat(raw.replace("Z", "+00:00"))
    except ValueError:
        return None


def _is_candidate(entry: dict[str, Any]) -> tuple[bool, str, float, str]:
    """复刻 /raid fullrun 的候选口径：clear（完成且非失败）+ 时长区间 + 有 instanceId。"""
    vals = entry.get("values") or {}
    completed = (((vals.get("completed") or {}).get("basic") or {}).get("value")) == 1
    reason = ((vals.get("completionReason") or {}).get("basic") or {}).get("value")
    clear = completed and reason == 0
    dur = float(
        ((vals.get("activityDurationSeconds") or {}).get("basic") or {}).get("value") or 0
    )
    iid = str((entry.get("activityDetails") or {}).get("instanceId") or "")
    period = str(entry.get("period") or "")
    ok = bool(clear and iid and _MIN_DURATION <= dur <= _MAX_DURATION)
    return ok, iid, dur, period


def _is_privacy_error(exc: Exception) -> bool:
    """Bungie「隐私限制」判定：ErrorCode=36（destiny 隐私）或 HTTP 403。"""
    if isinstance(exc, BungieError):
        return exc.error_code == 36 or exc.status == 403
    return False


# ---------------------------------------------------------------------------
# 名单构建
# ---------------------------------------------------------------------------
async def _list_bindings() -> list[dict[str, Any]]:
    """从 users 表取所有「已绑定 Bungie 档案」的用户（按 (mt, mid) 去重）。"""
    out: dict[tuple[int, str], dict[str, Any]] = {}
    try:
        async with get_session() as session:
            rows = (
                await session.execute(
                    select(User).where(User.bungie_membership_id.is_not(None))
                )
            ).scalars().all()
        for u in rows:
            if not u.bungie_membership_id or u.bungie_membership_type is None:
                continue
            key = (int(u.bungie_membership_type), str(u.bungie_membership_id))
            out.setdefault(
                key,
                {"mt": key[0], "mid": key[1], "name": u.display_name or f"{key[1][-4:]}"},
            )
    except Exception as exc:  # noqa: BLE001 - 名单拿不到只是少预取，不影响主流程
        logger.warning(f"[prefetch] 读取 users 绑定失败（忽略）| {type(exc).__name__}: {exc}")
    return list(out.values())


async def _resolve_whitelist(raw: str) -> list[dict[str, Any]]:
    """解析 PREFETCH_PLAYERS 白名单。逗号分隔，token 支持两种写法：

        · "mt:mid"      直接给档案，零 API 调用（推荐）
        · "名字#数字"    走 search_player 解析（Bungie 搜索不到就跳过并告警）
    """
    out: list[dict[str, Any]] = []
    for token in (t.strip() for t in (raw or "").split(",")):
        if not token:
            continue
        if ":" in token and token.split(":", 1)[0].strip().isdigit():
            mt_s, mid = token.split(":", 1)
            out.append({"mt": int(mt_s), "mid": mid.strip(), "name": f"白名单:{mid.strip()[-4:]}"})
            continue
        try:
            hit = await bungie_api.search_player(token)
            out.append(
                {"mt": int(hit["membership_type"]), "mid": str(hit["membership_id"]),
                 "name": hit.get("display_name") or token}
            )
        except Exception as exc:  # noqa: BLE001
            logger.warning(f"[prefetch] 白名单解析失败（跳过）| {token} | {exc}")
    return out


def _merge_players(*groups: list[dict[str, Any]]) -> list[dict[str, Any]]:
    """合并多份名单并按 (mt, mid) 去重（users 绑定优先，白名单补缺）。"""
    merged: dict[tuple[int, str], dict[str, Any]] = {}
    for group in groups:
        for p in group:
            merged.setdefault((p["mt"], p["mid"]), p)
    return list(merged.values())


# ---------------------------------------------------------------------------
# 单玩家预取
# ---------------------------------------------------------------------------
async def _prefetch_one(
    player: dict[str, Any], sem: asyncio.Semaphore
) -> dict[str, Any]:
    """预取一个玩家的 phase + records，返回统计。

    失败一律吞掉并记日志 —— 单玩家失败绝不拖垮整批。
    """
    mt, mid, name = player["mt"], player["mid"], player["name"]
    started = time.perf_counter()
    stat = {"name": name, "ok": False, "phase_new": 0, "phase_skip": 0,
            "records": "fetched", "phase_seconds": 0.0, "reason": ""}

    # ---- 隐私跳过标记 ----
    async with get_session() as session:
        skip_mark = await get_cache(session, _skip_key(mt, mid))
        state = await get_cache(session, _state_key(mt, mid))
    if isinstance(skip_mark, dict):
        stat["reason"] = "隐私受限（标记跳过）"
        logger.info(f"[prefetch] {name} | 跳过（隐私受限标记）")
        return stat
    prev_ids: set[str] = set()
    if isinstance(state, dict) and isinstance(state.get("ids"), list):
        prev_ids = {str(x) for x in state["ids"]}

    # ---- 30 天不活跃：用上次预取记录的 last_period 判（本轮再刷新）----
    if isinstance(state, dict) and state.get("last_period"):
        last = _parse_iso(str(state["last_period"]))
        if last and (datetime.now(_UTC) - last) > timedelta(days=_INACTIVE_DAYS):
            stat["reason"] = "最近 30 天无活动（沿用上次状态）"
            logger.info(f"[prefetch] {name} | 跳过（上次活动 {str(state['last_period'])[:10]}）")
            return stat

    # ---- 角色 + 活动历史（命中 1h 缓存则秒回）----
    try:
        char_ids = await bungie_api.get_character_ids(mt, mid, "")
        history = await bungie_api.get_activity_history(mt, mid, char_ids, "", _MODE_RAID)
    except BungieError as exc:
        if _is_privacy_error(exc):
            async with get_session() as session:
                await set_cache(
                    session, _skip_key(mt, mid),
                    {"reason": "privacy", "ts": datetime.now(_UTC).isoformat()},
                    ttl_seconds=_SKIP_TTL,
                )
            stat["reason"] = "隐私受限（已标记）"
            logger.info(f"[prefetch] {name} | 跳过（隐私受限，已标记）")
            return stat
        stat["reason"] = f"历史拉取失败 {exc}"
        logger.warning(f"[prefetch] {name} | 历史拉取失败 | {exc}")
        return stat
    except Exception as exc:  # noqa: BLE001
        stat["reason"] = f"{type(exc).__name__}: {exc}"
        logger.warning(f"[prefetch] {name} | 预取异常 | {stat['reason']}")
        return stat

    seen: set[str] = set()
    cur_ids: list[str] = []
    newest_period = ""
    for e in history:
        ok, iid, _dur, period = _is_candidate(e)
        if period and period > newest_period:
            newest_period = period
        if ok and iid not in seen:
            seen.add(iid)
            cur_ids.append(iid)
    del history, seen

    # ---- 30 天无活动（本轮实测）：最新一条突袭也早于 30 天 → 跳过 ----
    newest_dt = _parse_iso(newest_period)
    if cur_ids and (newest_dt is None or (datetime.now(_UTC) - newest_dt) > timedelta(days=_INACTIVE_DAYS)):
        async with get_session() as session:
            await set_cache(
                session, _state_key(mt, mid),
                {"ids": cur_ids, "ts": datetime.now(_UTC).isoformat(),
                 "last_period": newest_period, "name": name},
                ttl_seconds=_STATE_TTL,
            )
        stat["reason"] = "最近 30 天无突袭记录"
        logger.info(f"[prefetch] {name} | 跳过（最近 30 天无突袭）")
        return stat

    # ---- 增量 diff：只拉新增的 phase ----
    new_ids = [i for i in cur_ids if i not in prev_ids]
    stat["phase_new"] = len(new_ids)
    stat["phase_skip"] = len(cur_ids) - len(new_ids)

    t_phase = time.perf_counter()
    if new_ids:
        done = 0
        total_new = len(new_ids)

        async def _one(iid: str) -> None:
            nonlocal done
            async with sem:
                try:
                    await bungie_api.get_pgcr_starting_phase(iid)  # 内部自跳过已缓存
                except Exception as exc:  # noqa: BLE001
                    logger.warning(f"[prefetch] {name} | phase 拉取失败 {iid} | {exc}")
                finally:
                    done += 1
                    # 长任务进度可见（30 分钟上限内也能看出是否卡住）
                    if done % 25 == 0 or done == total_new:
                        logger.info(f"[prefetch] {name} | phase 进度 {done}/{total_new}")

        await asyncio.gather(*(_one(i) for i in new_ids))
    stat["phase_seconds"] = time.perf_counter() - t_phase
    logger.info(
        f"[prefetch] {name} | phase 新增={stat['phase_new']} | "
        f"跳过={stat['phase_skip']} | 耗时={stat['phase_seconds']:.0f}s"
    )

    # ---- records（先看 L2 是否新鲜，新鲜则跳过）----
    try:
        async with get_session() as session:
            fresh = await get_cache(session, _records_key(mt, mid))
        if fresh is not None:
            stat["records"] = "skip"
            logger.info(f"[prefetch] {name} | records 跳过（缓存新鲜）")
        else:
            await bungie_api.get_profile_records(mt, mid)
            stat["records"] = "fetched"
            logger.info(f"[prefetch] {name} | records 已预取")
    except Exception as exc:  # noqa: BLE001
        stat["records"] = "error"
        logger.warning(f"[prefetch] {name} | records 预取失败 | {exc}")

    # ---- 导师重算（PGCR 名单永久缓存 ⇒ 增量后每轮只抓新场次）----
    if _sherpa_enabled():
        for kind in ("raid", "dungeon"):
            try:
                from core import sherpa

                res = await sherpa.scan(mt, mid, kind)
                stat[f"sherpa_{kind}"] = int(res.get("scanned") or 0)
                logger.info(
                    f"[prefetch] {name} | 导师重算 {kind} | 场次={res.get('scanned')} | "
                    f"实抓={res.get('fetched')} | 贡献行={len(res.get('credits') or {})} | "
                    f"官方={sum((res.get('official') or {}).values())} | "
                    f"自算={sum((res.get('recomputed') or {}).values())} | "
                    f"无法判定={res.get('unverifiable')} {res.get('reason_hist') or ''} | "
                    f"核验请求={((res.get('verify') or {}).get('requests'))}"
                )
            except Exception as exc:  # noqa: BLE001
                stat[f"sherpa_{kind}"] = "error"
                logger.warning(f"[prefetch] {name} | 导师重算 {kind} 失败 | {exc}")

    # ---- 写状态（本轮 instanceId 集合 + 时间 + 最新活动时间）----
    try:
        async with get_session() as session:
            await set_cache(
                session, _state_key(mt, mid),
                {"ids": cur_ids, "ts": datetime.now(_UTC).isoformat(),
                 "last_period": newest_period, "name": name},
                ttl_seconds=_STATE_TTL,
            )
    except Exception as exc:  # noqa: BLE001
        logger.warning(f"[prefetch] {name} | 状态写入失败 | {exc}")

    stat["ok"] = True
    logger.info(f"[prefetch] {name} | 完成 | 总耗时={time.perf_counter() - started:.1f}s")
    return stat


# ---------------------------------------------------------------------------
# 主流程
# ---------------------------------------------------------------------------
async def _cache_row_count() -> int:
    try:
        async with get_session() as session:
            return int((await session.execute(select(func.count()).select_from(Cache))).scalar() or 0)
    except Exception:  # noqa: BLE001
        return -1


async def run_prefetch(limit_players: int | None = None) -> dict[str, Any]:
    """跑一轮预取。返回统计字典（供 --once 打印 / 定时任务静默使用）。

    任何异常都在此收口，绝不冒泡到调度器 / 主流程。
    """
    started = time.perf_counter()
    summary: dict[str, Any] = {"players": 0, "success": 0, "failed": 0, "elapsed": 0.0}

    if not _enabled():
        logger.info("[prefetch] PREFETCH_ENABLED=false，跳过本轮")
        return summary

    try:
        await init_db()
    except Exception as exc:  # noqa: BLE001
        logger.warning(f"[prefetch] init_db 失败（继续尝试）| {exc}")

    # ---- 名单 ----
    bindings = await _list_bindings()
    whitelist = await _resolve_whitelist(_whitelist_raw())
    players = _merge_players(bindings, whitelist)
    if limit_players:
        players = players[:limit_players]
    else:
        players = players[: _max_players()]
    total = len(players)
    logger.info(f"[prefetch] 开始 | 名单={total} 人（绑定={len(bindings)} | 白名单={len(whitelist)}）")
    if total == 0:
        logger.info("[prefetch] 名单为空，跳过本轮")
        return summary

    before = await _cache_row_count()
    deadline = started + _timeout_seconds()
    sem = asyncio.Semaphore(_concurrency())
    gap = _player_gap_seconds()

    for idx, player in enumerate(players, 1):
        if time.perf_counter() > deadline:
            logger.warning(
                f"[prefetch] 超时（>{_timeout_seconds()}s），已完成 {idx - 1}/{total}，剩余留到明天"
            )
            break
        try:
            stat = await _prefetch_one(player, sem)
        except Exception as exc:  # noqa: BLE001 - 兜底，单玩家异常不影响整批
            logger.warning(f"[prefetch] {player.get('name')} | 未捕获异常 | {type(exc).__name__}: {exc}")
            stat = {"ok": False}
        if stat.get("ok"):
            summary["success"] += 1
        else:
            summary["failed"] += 1
        if idx < total and gap > 0:
            await asyncio.sleep(gap)

    summary["players"] = total
    summary["elapsed"] = time.perf_counter() - started
    after = await _cache_row_count()
    growth = (after - before) if (before >= 0 and after >= 0) else -1
    logger.info(
        f"[prefetch] 全部完成 | 成功={summary['success']} | 失败={summary['failed']} | "
        f"总耗时={summary['elapsed']:.0f}s | 缓存条数={before}→{after}"
        f"（增长={growth if growth >= 0 else '?'}）"
    )
    return summary


# ---------------------------------------------------------------------------
# CLI：python -m core.prefetch --once
# ---------------------------------------------------------------------------
def _main() -> None:
    parser = argparse.ArgumentParser(description="机灵大哥 · 后台预取（phase + records）")
    parser.add_argument("--once", action="store_true", help="立即跑一轮后退出（手动触发）")
    parser.add_argument("--limit", type=int, default=0, help="本轮最多处理 N 人（0=用配置上限）")
    args = parser.parse_args()

    async def _run() -> None:
        summary = await run_prefetch(limit_players=args.limit or None)
        print(
            f"[prefetch] summary | 名单={summary['players']} "
            f"成功={summary['success']} 失败={summary['failed']} "
            f"耗时={summary['elapsed']:.0f}s"
        )

    asyncio.run(_run())


if __name__ == "__main__":
    _main()
