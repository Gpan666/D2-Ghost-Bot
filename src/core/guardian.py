# -*- coding: utf-8 -*-
"""机灵大哥 · GuardianProfile 玩家档案系统。

一句话：**查过一次的玩家，数据留在档案里；没查过的玩家，后台悄悄补全。**
用户从不为建档等待——`ensure_profile()` 只做一次快速建档（INSERT/UPDATE，毫秒级），
真正的数据抓取全部交给后台 asyncio task 分阶段执行。

为什么单独建模块（而不是塞进 prefetch.py）
------------------------------------------
prefetch 是「每日批预取已知名单」；本模块是「按需建档 + 状态机 + 清理」，
触发源（OAuth 回调 / 首次查询）、生命周期（BUILDING→ACTIVE→COLD→EXPIRED）、
失败语义（某步失败不全部回滚）都不同，混在一起会把两个都讲不清楚。

建档流程（用户规格，2026-10-14）
--------------------------------
    触发点一：`/绑定` 的 OAuth 回调成功（oauth_server.py，持 access_token）；
    触发点二：任何查询指令首次解析到未建档玩家（activity_catalog.resolve_card_target）。
    两步都调 `ensure_profile()`：建档 + 刷 last_query_at + 按需拉后台构建，
    **绝不 await 构建过程**，用户该多快拿到卡片还多快。

    阶段 1（立即，≤10s）  profile   组件 100/200：身份 + 角色列表
    阶段 2（后台）        metrics   组件 1100：账号指标摘要
    阶段 3（后台）        raid_history   突袭事件扫描（sherpa.scan，繁重）
    阶段 4（后台）        dungeon_history 地牢事件扫描（sherpa.scan，繁重）
    阶段 5（后台）        sherpa    导师贡献（复用 3/4 的扫描结果，不重跑）
    阶段 6（后台）        dayone    组件 900 成就状态（DayOne 判定的数据源）
    阶段 7（后台）        titles    组件 900 明细（称号进度，与 6 共用一份缓存）

    每步**独立保存**（player_data 一行一类型）：第 5 步导师失败，第 1 步的
    生涯数据照样在。任何一步的失败只追加进 profile.build_error，
    **不会**让其他步骤回滚，更不会让档案写坏。

缓存策略（用户规格）：Profile/Metrics 24h 刷新（ACTIVE 且 last_build_at
超过 24h 的档案在下次查询时自动触发轻量刷新）；PGCR/导师等派生数据由
bungie_api / sherpa 既有的 KV 缓存承载（永久或长 TTL），本模块负责在建档时
**预热**它们，查询时直接命中，不在请求路径上重复抓取。

自动清理（用户规格，由 bot.py 注册每日定时任务 / CLI 手动执行）：
    90 天无查询  → COLD   ：清 PGCR/导师等需重抓的派生数据与派生 JSON，保留身份；
    180 天无查询 → EXPIRED：删全部 player_data 与 KV 缓存，只留档案身份行，
                  避免用户重新绑定；下次被查询时自动整档重建。
    卡在 BUILDING 超过 30 分钟 → 判为异常中断，转 EXPIRED 等下次查询重建。

日志：全部 `[GuardianProfile]` 前缀（建档开始 / 各步骤完成 / 失败 / 清理）。
"""

from __future__ import annotations

import argparse
import asyncio
import time
from datetime import timedelta
from typing import Any

from nonebot.log import logger

from core.database import (
    create_profile,
    delete_member_cache_rows,
    delete_player_data,
    get_cache,
    get_player_data_row,
    get_profile,
    get_session,
    list_profiles,
    pop_cache,
    purge_expired_cache,
    set_cache,
    set_player_data,
    update_profile_status,
)
from core.models import utcnow

# ---------------------------------------------------------------------------
# 一、常量与可调参数（环境变量可配，默认值即用户规格）
# ---------------------------------------------------------------------------
TAG = "[GuardianProfile]"

# 档案状态机
STATUS_BUILDING = "BUILDING"  # 后台构建进行中
STATUS_ACTIVE = "ACTIVE"      # 数据就绪、90 天内有查询
STATUS_COLD = "COLD"          # 90 天无查询，已清派生数据，保留身份
STATUS_EXPIRED = "EXPIRED"    # 180 天无查询，已清全部数据，只留身份行

# player_data.data_type 取值
DATA_PROFILE = "profile"
DATA_METRICS = "metrics"
DATA_RAID_HISTORY = "raid_history"
DATA_DUNGEON_HISTORY = "dungeon_history"
DATA_SHERPA = "sherpa"
DATA_DAYONE = "dayone"
DATA_TITLES = "titles"
#: 导师重算结果（任务 3，2026-10-14）：raid/dungeon 各一份，载荷与 sherpa 的
#: KV credit 缓存同构（{"v": _RESULT_VERSION, "credits": {"base|canon": n}, ...}），
#: 查询路径优先读它，跳过 get_or_schedule 的就地重算（首查最长等 600s）。
DATA_SHERPA_CREDITS = "sherpa_credits"
SHERPA_CREDIT_KINDS = ("raid", "dungeon")


def sherpa_credits_data_type(kind: str) -> str:
    """导师 credit 档案行的 data_type：sherpa_credits:raid / sherpa_credits:dungeon。"""
    return f"{DATA_SHERPA_CREDITS}:{kind}"

#: 全量建档的步骤顺序（阶段 1 在最前，保证身份数据最先落库）
FULL_STAGES = (
    DATA_PROFILE,
    DATA_METRICS,
    DATA_RAID_HISTORY,
    DATA_DUNGEON_HISTORY,
    DATA_SHERPA,
    DATA_DAYONE,
    DATA_TITLES,
)
#: 24h 轻量刷新只跑这两个（Profile/Metrics 24h 刷新策略）
REFRESH_STAGES = (DATA_PROFILE, DATA_METRICS)

#: COLD（90 天）时清掉的派生数据类型（身份类的 profile/metrics 保留）
_COLD_DATA_TYPES = (
    DATA_RAID_HISTORY,
    DATA_DUNGEON_HISTORY,
    DATA_SHERPA,
    DATA_DAYONE,
    DATA_TITLES,
    DATA_SHERPA_CREDITS + ":raid",
    DATA_SHERPA_CREDITS + ":dungeon",
)

COLD_DAYS = 90           # 无查询多少天转 COLD
ARCHIVE_DAYS = 180       # 无查询多少天转 EXPIRED（终极清理）
PROFILE_TTL_HOURS = 24   # Profile/Metrics 刷新周期
STUCK_BUILDING_MINUTES = 30  # BUILDING 卡多久算异常中断

#: 建档预计耗时（分钟）——**实测得出，不许拍脑袋**（建档图片卡片的 ETA）。
#: 实测方法：`_measure_build_time.py` 解析生产日志里每一次「冷缓存全量 7 阶段建档」
#: 的 `构建完成 … 耗时=Xms`（零 API 调用，可复跑；报告见 `_measure_build_time.md`）。
#: 实测样本（2026-10-14，GuardianProfile 上线后全部真实账号首建，共 7 个）：
#:     <玩家A>#0001       26.9s      <示例玩家>#0000 59.7s     <玩家B>#0002   91.1s
#:     洪秀全#9714    211.4s      皮皮胖#4476    223.3s     ASH#4275       263.0s
#:     ling ping#255  317.3s
#:     ⇒ P95（线性插值）= 301.1s ⇒ ceil(301.1/60) = 6 分钟
#: ⚠️ 2026-10-14 用户实测反馈：卡片写「约 5 分钟」，实际 6 分钟+ 还没出数据图 ⇒
#:    样本从 3 个增到 7 个后 P95 越过 5 分钟档，按定档规则**如实升到 6 分钟**。
#:    最坏情况确实是单步 180s × 3 次尝试 × 7 阶段（远超 6 分钟）——所以 BUILDING 期间
#:    用户来查时，插件会明确回「正在建立中，完成后再查一次」，**绝不静默**。
#: ⚠️ P95 > 180s 时**不许**写成「约 3 分钟」（定档规则：宁如实、不美化）。
#:    若后续优化了最慢阶段（raid/dungeon 历史扫描），重跑实测脚本再改这里。
ESTIMATED_BUILD_MINUTES = 6
#: 上面那个分钟数所依据的 P95 秒数。⚠️ 2026-10-14 第三次修订（用户规格）：卡片上**不再
#: 印这行技术口径**（「按真实账号实测耗时（P95 ≈ 292s）取整，通常更快」整行删除）——
#: 该常量仍保留为**档位的推导来源**（本注释 / 测试 T25e 用），只是不再出现在用户面前。
ESTIMATED_BUILD_P95_SECONDS = 301.1

#: 档案状态的中文展示名（/我的绑定、通知文案用）
STATUS_LABELS = {
    STATUS_BUILDING: "构建中",
    STATUS_ACTIVE: "已就绪",
    STATUS_COLD: "已冷却（90 天未查询）",
    STATUS_EXPIRED: "已归档（180 天未查询）",
}


def status_label(status: str | None) -> str:
    """档案状态 → 中文展示名（未知状态原样返回，不编造）。"""
    if not status:
        return "未知"
    return STATUS_LABELS.get(status, status)


def _cfg_int(name: str, default: int) -> int:
    from core import config

    try:
        return int(config.setting_int(name, default))
    except Exception:  # noqa: BLE001 - 配置坏掉不能拖垮建档
        return default


def _max_concurrent() -> int:
    return max(1, _cfg_int("GUARDIAN_CONCURRENCY", 2))


def _stage_attempts() -> int:
    return max(1, _cfg_int("GUARDIAN_STAGE_ATTEMPTS", 3))


#: 逐阶段超时覆盖（秒）。默认 `GUARDIAN_STAGE_TIMEOUT` = 180s 对**重阶段**太短：
#: `raid_history` / `dungeon_history` 内含导师名单抓取（候选可达 245 人）与槽位核验，
#: 实测单次 200~300s 很常见 ⇒ 180s 必被 `asyncio.wait_for` 掐掉，然后**白烧两次**
#: 180s 重试（2026-10-14 生产实测：一次建档 657.8s 里有 360s 是这么烧掉的），
#: 把建档拖到 11 分钟，直接越过 QQ 被动回复的 5 分钟窗口，数据图发不出去。
#: 这里只给这两个重阶段放宽；其余阶段（profile/metrics/dayone/titles）保持默认 180s，
#: 因为「卡住」的风险主要也在重阶段，短阶段没必要跟着放宽。
#: 可用 `GUARDIAN_STAGE_TIMEOUT_RAID_HISTORY` / `..._DUNGEON_HISTORY` 单独覆盖。
_STAGE_TIMEOUT_OVERRIDE: dict[str, int] = {
    "raid_history": 600,
    "dungeon_history": 600,
}


def _stage_timeout(stage: str | None = None) -> float:
    """该阶段的超时（秒）。重阶段走覆盖表，其余走全局默认。"""
    name = str(stage or "")
    override = _STAGE_TIMEOUT_OVERRIDE.get(name)
    if override:
        return float(
            max(10, _cfg_int(f"GUARDIAN_STAGE_TIMEOUT_{name.upper()}", override))
        )
    return float(max(10, _cfg_int("GUARDIAN_STAGE_TIMEOUT", 180)))


#: 429 / 限流退避（秒）；普通失败退避 = base × attempt
_THROTTLE_BACKOFF = 60.0
_STAGE_BACKOFF_BASE = 2.0

# 后台构建任务的强引用集合：asyncio 对无人引用的 task 只保留弱引用，
# 不存起来会在构建途中被 GC（日志打了开始就没下文）。done_callback 自动摘除。
_INFLIGHT: dict[str, asyncio.Task] = {}

# 同一档案并发构建的全局信号量（NAS 上 API 与 DB 都娇气，默认 2）
_SEM: asyncio.Semaphore | None = None
_SEM_VALUE = -1


def _semaphore() -> asyncio.Semaphore:
    """懒加载全局信号量（绑定到当前事件循环；参数变化时重建）。"""
    global _SEM, _SEM_VALUE
    want = _max_concurrent()
    if _SEM is None or _SEM_VALUE != want:
        _SEM = asyncio.Semaphore(want)
        _SEM_VALUE = want
    return _SEM


def _log(level: str, message: str) -> None:
    getattr(logger, level, logger.info)(f"{TAG} {message}")


def _inflight_key(membership_type: int, membership_id: str) -> str:
    return f"{membership_type}:{membership_id}"


def _is_throttled(exc: BaseException) -> bool:
    """429 / ErrorCode=36（Bungie 限流码）判定，鸭子类型，不依赖异常类结构。"""
    status = getattr(exc, "status", None)
    error_code = getattr(exc, "error_code", None)
    return status == 429 or error_code == 36


# ---------------------------------------------------------------------------
# 二、建档入口（请求路径调用，必须快、必须不抛）
# ---------------------------------------------------------------------------
async def ensure_profile(
    membership_type: int,
    membership_id: str,
    *,
    display_name: str = "",
    access_token: str = "",
    trigger: str = "query",
) -> dict[str, Any]:
    """确保玩家档案存在，并按需拉起后台构建。**永不抛异常**（建档失败不能拖垮查询）。

    返回 {"action": ..., "status": ..., "profile_id": ...}：
        created   —— 新建档并已拉起全量构建；
        rebuilding—— COLD/EXPIRED 档案被重新激活，已拉起全量构建；
        refreshing—— ACTIVE 但超过 24h，已拉起轻量刷新；
        building  —— 已有构建在跑，跳过（去重）；
        active    —— 数据新鲜，什么都不做。

    同档案并发触发只保留一个后台任务（_INFLIGHT 去重）；调用成本 =
    一次 SELECT + 一次 UPDATE commit（毫秒级），设计上可放在每条指令的路径上。
    """
    membership_type = int(membership_type)
    membership_id = str(membership_id)
    if not membership_type or not membership_id:
        return {"action": "none", "status": "", "profile_id": None}

    try:
        action = "active"
        async with get_session() as session:
            row = await get_profile(session, membership_type, membership_id)
            if row is None:
                row = await create_profile(
                    session,
                    membership_type,
                    membership_id,
                    display_name=display_name,
                    bungie_name=display_name,
                    status=STATUS_BUILDING,
                )
                action = "created"
                _log(
                    "info",
                    f"建档开始 | trigger={trigger} | {membership_type}/{membership_id}"
                    f"({display_name or '未知'}) | 后台构建已拉起",
                )
            # 用户任何一次主动查询都刷新 last_query_at（清理判定的唯一时钟）
            row.last_query_at = utcnow()
            if display_name and display_name != row.display_name:
                row.display_name = display_name
                row.bungie_name = display_name
            await session.commit()
            status, last_build, profile_id = row.status, row.last_build_at, row.id

        need_full = action == "created" or status in (STATUS_COLD, STATUS_EXPIRED)
        need_refresh = status == STATUS_ACTIVE and (
            last_build is None
            or last_build < utcnow() - timedelta(hours=PROFILE_TTL_HOURS)
        )
        if action != "created" and status == STATUS_BUILDING:
            # 别人已经拉起构建：去重，等它跑完即可
            action = "building"
        elif action != "created" and status in (STATUS_COLD, STATUS_EXPIRED):
            # COLD/EXPIRED 档案被重新查询：拨回 BUILDING 再全量重建
            async with get_session() as session:
                await update_profile_status(session, profile_id, status=STATUS_BUILDING)
            action = "rebuilding"
            _log(
                "info",
                f"档案重新激活 | trigger={trigger} | {membership_type}/{membership_id} | "
                f"旧状态={status} | 全量重建已拉起",
            )
        elif need_refresh:
            action = "refreshing"

        if action in ("created", "rebuilding"):
            _spawn_build(membership_type, membership_id, access_token, stages=FULL_STAGES)
        elif action == "refreshing":
            _spawn_build(membership_type, membership_id, access_token, stages=REFRESH_STAGES)

        return {"action": action, "status": status, "profile_id": profile_id}
    except Exception as exc:  # noqa: BLE001 - 建档失败绝不影响用户查询
        logger.warning(
            f"{TAG} ensure_profile 失败（已忽略，不影响查询）| "
            f"{membership_type}/{membership_id} | {type(exc).__name__}: {exc}"
        )
        return {"action": "error", "status": "", "profile_id": None}


def _spawn_build(
    membership_type: int,
    membership_id: str,
    access_token: str,
    *,
    stages: tuple[str, ...],
) -> bool:
    """拉起后台构建 task（同档案去重）。返回是否真的拉起了新任务。"""
    key = _inflight_key(membership_type, membership_id)
    running = _INFLIGHT.get(key)
    if running is not None and not running.done():
        return False
    try:
        task = asyncio.create_task(
            _build_one(membership_type, membership_id, access_token, stages=stages)
        )
    except RuntimeError:
        # 没有运行中的事件循环（同步上下文）：调用方应直接 await _build_one
        return False
    _INFLIGHT[key] = task
    task.add_done_callback(lambda _t, k=key: _INFLIGHT.pop(k, None))
    return True


# ---------------------------------------------------------------------------
# 三、分阶段构建（后台）
# ---------------------------------------------------------------------------
async def _build_one(
    membership_type: int,
    membership_id: str,
    access_token: str,
    *,
    stages: tuple[str, ...] = FULL_STAGES,
) -> dict[str, Any]:
    """跑一轮构建。每步独立保存、独立重试；整体异常也有 finally 兜底。"""
    key = _inflight_key(membership_type, membership_id)
    started = time.perf_counter()
    done: list[str] = []
    failed: list[str] = []
    async with _semaphore():
        async with get_session() as session:
            row = await get_profile(session, membership_type, membership_id)
            profile_id = row.id if row is not None else None
        try:
            ctx: dict[str, Any] = {}
            for stage in stages:
                ok = await _run_stage(
                    stage, membership_type, membership_id, access_token, ctx, profile_id
                )
                (done if ok else failed).append(stage)
        except Exception as exc:  # noqa: BLE001 - 兜底：构建器自身炸了也不能留下 BUILDING
            _log("error", f"构建器异常 | {key} | {type(exc).__name__}: {exc}")
            if profile_id is not None:
                try:
                    async with get_session() as session:
                        await update_profile_status(
                            session,
                            profile_id,
                            status=STATUS_EXPIRED,
                            append_error=f"build aborted: {type(exc).__name__}",
                        )
                except Exception:  # noqa: BLE001
                    pass
        finally:
            elapsed_ms = (time.perf_counter() - started) * 1000
            if profile_id is not None:
                try:
                    async with get_session() as session:
                        await update_profile_status(
                            session,
                            profile_id,
                            last_build_at=utcnow(),
                            # 有失败也置 ACTIVE：身份与 24h 刷新时钟必须有效，
                            # 失败的步骤下次刷新/重建还会再试；不把用户卡在 BUILDING。
                            status=STATUS_ACTIVE,
                        )
                except Exception:  # noqa: BLE001
                    pass
                if stages == FULL_STAGES:
                    # ⚠️ 第十一次修订（2026-10-14）：「就绪通知」记录已删除 ——
                    # 用户规格「只需要一次，就是在数据出来后回复，然后这个回复
                    # 就是@发指令的这个人」⇒ 一次建档查询只发**一条**消息
                    # （带 @ 的数据图），不再有「重发指令才触发的文字通知」。
                    # （`notify_key` / `take_ready_notice` / `clear_ready_notice`
                    # 一并删除。）
                    # 建档完成 ⇒ **把等这张图的人要的数据补推出去**（2026-10-14 第四次修订）。
                    # 首查时 `resolve_card_target` 已经把「谁查的 / 查的谁 / 什么指令」
                    # 记进了 core/pending_push 的队列（只有注册过 builder 的 kind 才入队），
                    # 这里构建一完成就派发 —— 非阻塞（每条丢后台任务），不拖住构建信号量。
                    # 惰性 import：pending_push 反向依赖本模块（记日志）。
                    try:
                        from core import pending_push

                        await pending_push.flush(membership_type, membership_id)
                    except Exception:  # noqa: BLE001 - 补推失败绝不影响构建结果
                        _log("warning", f"待推送派发失败（忽略）| {key}")
            # 构建结束（成功或失败都算）⇒ 放开「本轮已发过建档卡片」标记：
            # 该档案下次进入 COLD/EXPIRED 重建时，还能再收到一张建档卡片。
            try:
                async with get_session() as session:
                    await clear_building_card(session, membership_type, membership_id)
                    # 绑定提示与卡片标记同生命周期：构建一结束就作废（下次重建重新判定）
                    await clear_bind_hint(session, membership_type, membership_id)
            except Exception:  # noqa: BLE001 - 清标记失败只靠 TTL 安全网兜底
                _log("warning", f"建档卡片标记清除跳过（忽略）| {key}")
            _log(
                "info",
                f"构建完成 | {key} | 成功={len(done)}/{len(stages)}"
                + (f" 失败={failed}" if failed else "")
                + f" | 耗时={elapsed_ms:.0f}ms",
            )
    return {"done": done, "failed": failed, "elapsed_ms": elapsed_ms}


async def _run_stage(
    stage: str,
    membership_type: int,
    membership_id: str,
    access_token: str,
    ctx: dict[str, Any],
    profile_id: int | None,
) -> bool:
    """单阶段：重试 + 退避（429 退更久）+ 超时 + 独立落库。成功返回 True。"""
    handler = _STAGES.get(stage)
    if handler is None:
        _log("warning", f"未知阶段 {stage!r}，跳过")
        return False

    attempts = _stage_attempts()
    timeout = _stage_timeout(stage)
    last_err = ""
    for attempt in range(1, attempts + 1):
        started = time.perf_counter()
        try:
            payload = await asyncio.wait_for(
                handler(membership_type, membership_id, access_token, ctx),
                timeout=timeout,
            )
            async with get_session() as session:
                await set_player_data(
                    session, membership_type, membership_id, stage, payload
                )
            _log(
                "info",
                f"步骤完成 | {membership_type}/{membership_id} | {stage} | "
                f"{(time.perf_counter() - started) * 1000:.0f}ms",
            )
            return True
        except Exception as exc:  # noqa: BLE001 - 任何失败只重试/记录，不冒泡
            last_err = f"{type(exc).__name__}: {exc}"
            throttled = _is_throttled(exc)
            if attempt < attempts:
                wait = _THROTTLE_BACKOFF if throttled else _STAGE_BACKOFF_BASE * attempt
                _log(
                    "warning",
                    f"步骤重试 | {membership_type}/{membership_id} | {stage} | "
                    f"attempt={attempt}/{attempts} | {last_err} | {wait:.0f}s 后重试",
                )
                await asyncio.sleep(wait)
    # 全部尝试失败：只追加错误，绝不影响其他阶段
    _log("error", f"步骤失败 | {membership_type}/{membership_id} | {stage} | {last_err}")
    if profile_id is not None:
        try:
            async with get_session() as session:
                await update_profile_status(
                    session, profile_id, append_error=f"{stage}: {last_err}"
                )
        except Exception:  # noqa: BLE001
            pass
    return False


# ---------------------------------------------------------------------------
# 三·补、档案就绪通知（**已删除**，2026-10-14 第十一次修订）+ 待补推数据图
# ---------------------------------------------------------------------------
# ⚠️ 第十一次修订（2026-10-14）：「就绪通知」机制已整体删除 —— 用户规格
# 「只需要一次，就是在数据出来后回复，然后这个回复就是@发指令的这个人」
# ⇒ 一次建档查询只发**一条**机器人消息（带 @ 的数据图）。原先的
# `notify_key` / `take_ready_notice` / `clear_ready_notice` 与 _build_one 里的
# 「就绪通知已记录」一并移除（见 plugins/guardian_notice.py 模块文档第 ③ 节）。

# ---------------------------------------------------------------------------
# 三·补一、待补推数据图（查询者侧，2026-10-14 第六次修订 → 第十一次修订改主动+@）
# ---------------------------------------------------------------------------
# 背景与演进（生产实测根因）
# -------------------------
# 「建档完成后把数据图发给查询者」最初的实现是：被动回复窗口内直接发；超窗落库待发。
# 2026-10-14 生产实锤过两条硬事实：
#   1. 2025-04-16 公告起腾讯一度取消主动消息推送，超窗发送报 `40034105 主动消息失败,
#      无权限` ⇒ 第九次修订（超窗引用回复）就是为此而生；
#   2. 重阶段超时把建档拖到 11 分钟（见 `_STAGE_TIMEOUT_OVERRIDE`），远超 5 分钟被动窗口。
#
# 2026-06-22 起官方**重新开放群场景主动推送**（群主在群设置里开启「机器人主动在群聊内
# 发言」后可用；实测：纯文本 / 富媒体主动发送均 200，连续 5 条未触发频控与月度额度）。
# ⇒ 第十次修订（2026-10-14）回到**主动消息**：建档完成直接主动发图到来源群，不再等
# 用户下次发言；主动发送失败（群未开启设置 / 用户关闭允许 / 超频）⇒ 回落**落库待发**：
# 把「该给谁发什么图」落到**查询者本人**的 KV 上，等查询者下次发言（打开一个新的
# 5 分钟被动窗口）时再补发。
#
# 为什么键在**查询者**而不是被查询目标
# ------------------------------------
# （历史教训）曾经的「就绪通知」（`guardian:notify:*`，第十一次修订已删除）键在
# **目标**上，语义是「你的档案建好了」；第三方查询时查询者永远收不到它 —— 这正是
# 「发了建档卡就没下文」的根因。待补推图必须键在**查询者**（`event.get_user_id()`）
# 上，谁查的、补给谁。
PENDING_IMG_TTL_SECONDS = 24 * 3600

#: 同一查询者最多挂几条待补推（防刷；超了丢最旧的）。
PENDING_IMG_MAX = 5


def pending_img_key(openid: str) -> str:
    """待补推数据图的 KV 键（查询者 openid）。"""
    return f"guardian:pendingimg:{str(openid)}"


async def add_pending_image(session: Any, openid: str, rec: dict[str, Any]) -> int:
    """给某查询者挂一条待补推记录。返回挂上之后的条数。

    `rec` 需含重建该图所需的全部信息：kind / membership_type / membership_id /
    display_name / access_token。这里**只存元信息、不存 PNG**（几百 KB 的二进制不适合
    塞 KV；补发时用同一套 builder 重建，实测约 3s，远小于被动窗口）。
    """
    openid = str(openid or "")
    if not openid:
        return 0
    key = pending_img_key(openid)
    try:
        current = await get_cache(session, key)
    except Exception:  # noqa: BLE001 - 读不到当空，宁可覆盖
        current = None
    items = current if isinstance(current, list) else []
    items = [x for x in items if isinstance(x, dict)]
    items.append(dict(rec))
    if len(items) > PENDING_IMG_MAX:
        items = items[-PENDING_IMG_MAX:]
    await set_cache(session, key, items, ttl_seconds=PENDING_IMG_TTL_SECONDS)
    return len(items)


async def take_pending_images(session: Any, openid: str) -> list[dict[str, Any]]:
    """取走某查询者的全部待补推记录（一次性，取走即删）。"""
    openid = str(openid or "")
    if not openid:
        return []
    value = await pop_cache(session, pending_img_key(openid))
    if not isinstance(value, list):
        return []
    return [x for x in value if isinstance(x, dict)]


# ---------------------------------------------------------------------------
# 三·补一·二、建档中重复查询 ⇒ 「正在建档，请稍等」（60 秒防刷屏）
#           （2026-10-14 第七/八次修订）
# ---------------------------------------------------------------------------
# 用户原话：「建档进行中（BUILDING）用户再次查询同一玩家时，用【引用回复】方式回复
#   『正在建档，请稍等』……防刷屏：同一玩家 BUILDING 期间对同一查询者 60 秒内
#   不重复回复该提示（KV 标记即可，简单实现）。」
#
# 为什么按 (查询者, 目标) 记：不同人查同一个正在建档的玩家，各自都该被提示一次；
# 同一个人连着刷屏查，60 秒内只回一次 —— 既不刷屏也不静默。
#: 同一查询者、同一目标、提示一次的冷却窗口（秒）。
PROGRESS_HINT_TTL_SECONDS = 60


def progress_hint_key(openid: str, membership_type: int, membership_id: str) -> str:
    """「刚给这个查询者提示过这个目标正在建档」的 KV 键。"""
    return (
        f"guardian:progresshint:{str(openid)}:"
        f"{int(membership_type)}:{membership_id}"
    )


async def take_progress_hint_slot(
    openid: str, membership_type: int, membership_id: str
) -> bool:
    """占位：60 秒内**没提示过**才返回 True（本次可以发提示）。

    读不到（KV 故障）一律当 True —— 宁可多回一句「正在建档」，也不能让用户
    以为指令没反应（静默是最差的体验）。
    """
    openid = str(openid or "")
    if not openid:
        return False
    key = progress_hint_key(openid, membership_type, membership_id)
    try:
        async with get_session() as session:
            if await get_cache(session, key) is not None:
                return False  # 60 秒内刚提示过 ⇒ 不刷屏
            await set_cache(
                session, key, 1, ttl_seconds=PROGRESS_HINT_TTL_SECONDS
            )
            return True
    except Exception:  # noqa: BLE001 - KV 故障当「可以提示」
        return True


# ---------------------------------------------------------------------------
# 三·补二、建档图片卡片的去重（2026-10-14）
# ---------------------------------------------------------------------------
#: 「本轮已发过建档卡片」标记的 TTL。正常路径由 _build_one 的 finally 在构建
#: 结束（成功或失败都算）时清除；这里的 TTL 只是**安全网**：万一进程在构建
#: 中途重启、标记没来得及清，6 小时后也能重新发卡，不会永久沉默。
CARD_SENT_TTL_SECONDS = 6 * 3600


def card_sent_key(membership_type: int, membership_id: str) -> str:
    """建档卡片「本轮已发过」的 KV 键。"""
    return f"guardian:card_sent:{int(membership_type)}:{membership_id}"


def building_card_needed(status: str | None) -> bool:
    """档案状态是否处于「正在 / 即将建档」⇒ 要不要发建档卡片。

      · None（本地还没有档案行）⇒ 要：ensure_profile 会立刻建档 + 拉起全量构建；
      · BUILDING ⇒ 要（可能刚被别人拉起构建；本轮是否已发过由 KV 去重兜底）；
      · COLD / EXPIRED ⇒ 要：下次查询会被拨回 BUILDING 并全量重建；
      · ACTIVE ⇒ 不要（数据新鲜，没有构建在进行）。
    """
    return status is None or status in (STATUS_BUILDING, STATUS_COLD, STATUS_EXPIRED)


async def take_building_card_slot(
    session: Any, membership_type: int, membership_id: str
) -> bool:
    """占坑：本轮构建周期内**还没发过**卡片则写入标记并返回 True，否则 False。

    语义是「先占后发」（发卡前占坑，防止并发的两条消息各发一张）。
    session 由调用方管理。DB 故障一律返回 False —— 宁可不发卡片，
    也不能把指令链路拖垮。
    """
    try:
        key = card_sent_key(membership_type, membership_id)
        if await get_cache(session, key) is not None:
            return False
        await set_cache(
            session,
            key,
            {"at": utcnow().isoformat()},
            ttl_seconds=CARD_SENT_TTL_SECONDS,
        )
        return True
    except Exception as exc:  # noqa: BLE001 - 发卡链路故障绝不影响指令
        _log("warning", f"建档卡片占坑失败（本次不发卡）| {membership_type}/{membership_id} | {exc}")
        return False


async def clear_building_card(session: Any, membership_type: int, membership_id: str) -> bool:
    """清除「本轮已发过卡片」标记 —— 构建结束/失败时调用，下次重建可再发一张。"""
    try:
        await pop_cache(session, card_sent_key(membership_type, membership_id))
        return True
    except Exception as exc:  # noqa: BLE001
        _log("warning", f"建档卡片标记清除失败（忽略）| {membership_type}/{membership_id} | {exc}")
        return False


# ---------------------------------------------------------------------------
# 三·补三、「档案数据还没就绪」的判定 + 绑定建档的场景提示（2026-10-14）
# ---------------------------------------------------------------------------
#: `ensure_profile` 的 action 里表示「档案还在建、数据没就绪」的那些。
PENDING_ACTIONS = ("created", "rebuilding", "building")


def is_data_pending(action: str | None) -> bool:
    """action 是否表示「档案还在建 ⇒ 数据没就绪」⇒ 卡片层**不要出数据图**。

    ⚠️ 为什么必须拦（2026-10-14 生产日志实测，用户报「第一次查询导师数据是 0」）
    --------------------------------------------------------------------------
    构建中的档案 `read_sherpa_credits` 认不了账（它要求 status == ACTIVE，而 ACTIVE
    只在**全部 7 步跑完**时写入）⇒ 卡片层回落 `sherpa.get_or_schedule`；可构建任务
    正占着 `sherpa._inflight` 里**同一把键**（阶段 3/4 的扫描），`scan()` 见键已在飞
    就**立刻返回空结果**（core/sherpa.py 的 `if key in _inflight: return result`）
    ⇒ `get_or_schedule` 毫秒级返回 `({}, "error")` ⇒ 导师列整列显示 0。
    生产日志原样：

        15:41:11.593 [sherpa] 无缓存 → 等一轮重算完成后出图 | kind=raid
        15:41:11.598 [sherpa] 重算已结束但仍无结果（按无数据出图）| kind=raid   ← 5ms 后
        15:41:11.604 导师重算未就绪（来源=error）⇒ 导师列按「无数据」出图（显示 0）

    ⇒ 口径：**数据没就绪就不给数据图**（先给建档卡片，等 ACTIVE 之后再查才是完整数据）。
      这不是「不显示 0」——「某行没有证据 ⇒ 显示 0」仍是 2026-10-14 定的显示层规格，
      两者靠「整列是否可用」区分：整列不可用 ⇒ 根本不出图。
    """
    return str(action or "") in PENDING_ACTIONS


#: 「本次构建由 /绑定 回调拉起」提示的 TTL（安全网：正常路径由 _build_one 的
#: finally 清除，与 card_sent 标记同步；万一进程中途重启，6 小时后自然失效）。
BIND_HINT_TTL_SECONDS = 6 * 3600


def bind_hint_key(membership_type: int, membership_id: str) -> str:
    """「本次构建由绑定拉起」的 KV 键 —— 决定建档卡片说查询话术还是绑定话术。"""
    return f"guardian:bind_hint:{int(membership_type)}:{membership_id}"


async def mark_bind_hint(membership_type: int, membership_id: str) -> bool:
    """记下「这次构建是 /绑定 拉起的」。

    为什么需要它：`ensure_profile` 的 action 里，"building" 既可能是「自己刚绑定」，
    也可能是「别人先查了这个目标、构建还在跑」—— 从 action 分不出来。而用户对这两种
    场景要的文案不同（绑定：「已绑定成功，正在真正建立档案」；查询：「第一次查询需要
    建档 X 分钟」），所以由**绑定回调**自己留一个记号。自管 session，永不抛异常。
    """
    try:
        async with get_session() as session:
            await set_cache(
                session,
                bind_hint_key(membership_type, membership_id),
                {"at": utcnow().isoformat()},
                ttl_seconds=BIND_HINT_TTL_SECONDS,
            )
        return True
    except Exception as exc:  # noqa: BLE001 - 记号写失败只影响文案，绝不能影响绑定
        _log("warning", f"绑定建档提示写入失败（忽略）| {membership_type}/{membership_id} | {exc}")
        return False


async def has_bind_hint(membership_type: int, membership_id: str) -> bool:
    """本次构建是否由绑定拉起。读不到（含任何异常）一律按 False ⇒ 退回查询话术。"""
    try:
        async with get_session() as session:
            return (
                await get_cache(session, bind_hint_key(membership_type, membership_id))
            ) is not None
    except Exception as exc:  # noqa: BLE001 - 读失败按查询话术，不编场景
        _log("warning", f"绑定建档提示读取失败（按查询话术）| {membership_type}/{membership_id} | {exc}")
        return False


async def clear_bind_hint(session: Any, membership_type: int, membership_id: str) -> bool:
    """构建结束时清掉绑定提示（与 card_sent 标记同步；下次重建重新判定）。"""
    try:
        await pop_cache(session, bind_hint_key(membership_type, membership_id))
        return True
    except Exception as exc:  # noqa: BLE001
        _log("warning", f"绑定建档提示清除失败（忽略）| {membership_type}/{membership_id} | {exc}")
        return False


async def read_profile_snapshot(
    membership_type: int, membership_id: str
) -> dict[str, Any] | None:
    """读档案里的 profile/metrics 摘要（卡片层试点直读，2026-10-14）。

    认账条件（全部满足才返回，否则 None ⇒ 调用方回落既有 KV 缓存链）：
      · 档案存在且 **ACTIVE**（BUILDING/COLD/EXPIRED 都不认）；
      · player_data["profile"] 在 PROFILE_TTL_HOURS（24h）内更新；
      · profile 载荷形状自检通过（summary 是 dict、characters 是**新版全量字段**
        —— 老档案存的是简版角色字段，形状不符按 miss 处理，绝不猜）。

    返回 {"summary": {...}, "characters": [...], "metrics": {...}}，
    其中 summary / characters 与 bungie_api 的返回值**同构**，可直接替代。
    **只读，永不抛异常**（卡片层查询不能被档案读取拖垮）。
    """
    try:
        membership_type = int(membership_type)
        membership_id = str(membership_id)
        if not membership_type or not membership_id:
            return None
        cutoff = utcnow() - timedelta(hours=PROFILE_TTL_HOURS)
        async with get_session() as session:
            row = await get_profile(session, membership_type, membership_id)
            if row is None or row.status != STATUS_ACTIVE:
                return None
            profile_data, updated_at = await get_player_data_row(
                session, membership_type, membership_id, DATA_PROFILE
            )
            if not isinstance(profile_data, dict):
                return None
            if updated_at is None or updated_at < cutoff:
                return None
            # player_data["profile"] 是**扁平**载荷（见 _stage_profile）：
            # 顶层就是 get_profile_summary 的字段，"characters" 内嵌角色列表。
            characters = profile_data.get("characters")
            if not isinstance(characters, list):
                return None
            summary = {k: v for k, v in profile_data.items() if k != "characters"}
            # 形状自检：新版角色条目必须带全量字段（老档案简版 ⇒ miss，回落 API）
            for char in characters:
                if not isinstance(char, dict) or "minutes_played_total" not in char:
                    return None
            metrics_data, metrics_at = await get_player_data_row(
                session, membership_type, membership_id, DATA_METRICS
            )
            metrics = (
                metrics_data
                if isinstance(metrics_data, dict) and metrics_at is not None
                and metrics_at >= cutoff
                else {}
            )
        return {"summary": summary, "characters": characters, "metrics": metrics}
    except Exception as exc:  # noqa: BLE001 - 档案直读失败只能回落，不能炸查询
        _log("warning", f"档案直读失败（回落既有链路）| {membership_type}/{membership_id} | {exc}")
        return None


async def read_sherpa_credits(
    membership_type: int, membership_id: str, kind: str
) -> dict[str, Any] | None:
    """读档案里的导师重算结果（任务 3，2026-10-14：查询路径优先读档案）。

    认账条件（全部满足才返回，否则 None ⇒ 调用方回落
    `sherpa.get_or_schedule` 的就地重算路径）：
      · 档案存在且 **ACTIVE**；
      · `sherpa_credits:<kind>` 行在 PROFILE_TTL_HOURS（24h）内更新；
      · 载荷形状自检通过（credits 是 dict）；
      · **版本戳 `v == sherpa._RESULT_VERSION`**（§10.1 版本契约：判定口径
        一变旧结果作废，绝不误读）。

    返回的 payload 与 `sherpa.get_credits` 的缓存载荷同构，调用方用
    `sherpa.credits_to_row_map(payload)` 转成 {(base, canon): n}。
    **只读，永不抛异常**。
    """
    try:
        membership_type = int(membership_type)
        membership_id = str(membership_id)
        if not membership_type or not membership_id:
            return None
        from core import sherpa as sherpa_mod

        want_v = getattr(sherpa_mod, "_RESULT_VERSION", None)
        cutoff = utcnow() - timedelta(hours=PROFILE_TTL_HOURS)
        async with get_session() as session:
            row = await get_profile(session, membership_type, membership_id)
            if row is None or row.status != STATUS_ACTIVE:
                return None
            payload, updated_at = await get_player_data_row(
                session, membership_type, membership_id, sherpa_credits_data_type(kind)
            )
        if not isinstance(payload, dict) or not isinstance(payload.get("credits"), dict):
            return None
        if updated_at is None or updated_at < cutoff:
            return None
        if want_v is not None and payload.get("v") != want_v:
            # 版本不符 ⇒ 当未命中（触发重算），与 KV 缓存契约同一理由
            _log(
                "info",
                f"credit 档案版本不符（回落重算）| {membership_type}/{membership_id} | "
                f"kind={kind} | v={payload.get('v')} != {want_v}",
            )
            return None
        return payload
    except Exception as exc:  # noqa: BLE001 - 档案直读失败只能回落，不能炸查询
        _log("warning", f"credit 档案直读失败（回落既有链路）| {membership_type}/{membership_id} | {exc}")
        return None


# ---------------------------------------------------------------------------
# 四、七个阶段的具体实现
# ---------------------------------------------------------------------------
# 签名统一为 async def(mt, mid, access_token, ctx) -> dict（可 JSON 序列化）
async def _stage_profile(
    mt: int, mid: str, token: str, ctx: dict[str, Any]
) -> dict[str, Any]:
    """阶段 1（立即，≤10s）：身份 + 角色列表（组件 100/200）。"""
    from core import bungie_api

    summary = await bungie_api.get_profile_summary(mt, mid, token)
    if not summary:
        raise RuntimeError("档案组件 100 拉取失败（隐私或平台不符）")
    characters = await bungie_api.get_character_details(mt, mid, token)
    ctx["display_name"] = summary.get("display_name") or ""
    return {
        "display_name": summary.get("display_name") or "",
        "in_game_name": summary.get("in_game_name") or "",
        "is_public": bool(summary.get("is_public", True)),
        "guardian_rank": summary.get("guardian_rank") or 0,
        "lifetime_rank": summary.get("lifetime_rank") or 0,
        "date_last_played": summary.get("date_last_played") or "",
        "characters": [
            {
                # 与 bungie_api.get_character_details **同构**（字段名一致），
                # 这样卡片层直读档案时可以无缝替代 API 返回值（2026-10-14 试点）。
                "character_id": c.get("character_id") or "",
                "class_type": c.get("class_type"),
                "light": c.get("light") or 0,
                "level": c.get("level") or 0,
                "minutes_played_total": c.get("minutes_played_total") or 0,
                "date_last_played": c.get("date_last_played") or "",
                "emblem_hash": c.get("emblem_hash") or 0,
                "title_record_hash": c.get("title_record_hash") or 0,
            }
            for c in (characters or [])
        ],
    }


async def _stage_metrics(
    mt: int, mid: str, token: str, ctx: dict[str, Any]
) -> dict[str, Any]:
    """阶段 2：Metrics（组件 1100）摘要。原始响应由 bungie_api 的 KV 缓存
    承载（24h TTL，查询直接命中），这里只存索引级摘要，不复制大 JSON。"""
    from core import bungie_api

    metrics = await bungie_api.get_metrics(mt, mid, access_token=token or None)
    return {"metric_count": len(metrics or {}), "ok": bool(metrics)}


def _scan_stage(kind: str):
    """阶段 3/4 工厂：返回对应 kind 的扫描 handler（同步工厂，别加 async）。"""
    async def _run(mt: int, mid: str, token: str, ctx: dict[str, Any]) -> dict[str, Any]:
        """阶段 3/4：raid / dungeon 事件扫描（sherpa.scan 一轮吃全部派生缓存）。"""
        from core import sherpa

        result = await sherpa.scan(mt, mid, kind, token)
        scans = ctx.setdefault("scans", {})
        scans[kind] = result
        verify = result.get("verify") or {}
        scanned = int(result.get("scanned") or 0)
        return {
            "ok": scanned > 0,
            "window_start": result.get("window_start") or "",
            "scanned": scanned,
            "fetched": int(result.get("fetched") or 0),
            "truncated": bool(result.get("truncated")),
            "first_verified": verify.get("first_verified"),
            "cleared_before": verify.get("cleared_before"),
            "unverifiable": int(result.get("unverifiable") or 0),
            "elapsed_ms": verify.get("elapsed_ms"),
        }

    return _run


async def _stage_sherpa(
    mt: int, mid: str, token: str, ctx: dict[str, Any]
) -> dict[str, Any]:
    """阶段 5：导师贡献。直接复用阶段 3/4 的扫描结果（ctx），不重扫。

    同时把 **完整 credit 结果**按 kind 各存一份 `sherpa_credits:<kind>`
    （任务 3：查询路径优先读档案，跳过 get_or_schedule 的就地重算）。
    载荷与 core.sherpa 的 KV credit 缓存同构，并打 `_RESULT_VERSION` 版本戳。
    """
    from core import sherpa as sherpa_mod

    scans = ctx.get("scans") or {}
    out: dict[str, Any] = {}
    for kind in ("raid", "dungeon"):
        scan = scans.get(kind)
        if not scan:
            out[kind] = {"ok": False, "reason": "scan_missing"}
            continue
        out[kind] = {
            "ok": True,
            "credits": scan.get("credits") or {},
            "official": scan.get("official") or {},
            "verified_instances": int(scan.get("verified_instances") or 0),
            "unverifiable": int(scan.get("unverifiable") or 0),
        }
        # 完整 credit 结果入档（每 kind 独立一行、独立保存）
        try:
            async with get_session() as session:
                await set_player_data(
                    session,
                    mt,
                    mid,
                    sherpa_credits_data_type(kind),
                    {
                        "v": getattr(sherpa_mod, "_RESULT_VERSION", 0),
                        "kind": kind,
                        "credits": scan.get("credits") or {},
                        "official": scan.get("official") or {},
                        "verified_instances": int(scan.get("verified_instances") or 0),
                        "unverifiable": int(scan.get("unverifiable") or 0),
                        "ts": utcnow().isoformat(),
                    },
                )
        except Exception as exc:  # noqa: BLE001 - 入档失败不影响本阶段与其他步骤
            _log("warning", f"credit 入档失败（忽略）| {mt}/{mid} | {kind} | {exc}")
    if not any(v.get("ok") for v in out.values()):
        raise RuntimeError("没有任何可用的扫描结果（3/4 步均失败）")
    return out


async def _stage_dayone(
    mt: int, mid: str, token: str, ctx: dict[str, Any]
) -> dict[str, Any]:
    """阶段 6：DayOne 数据源 = 成就状态（组件 900）。原始数据进 bungie_api
    既有 KV 缓存（records: TTL 1h），这里存摘要 + 供卡片层核对。"""
    from core import bungie_api

    states = await bungie_api.get_profile_records(mt, mid, access_token=token)
    if not states:
        raise RuntimeError("成就组件 900 拉取失败（隐私或平台不符）")
    redeemed = sum(1 for s in states.values() if isinstance(s, int) and s & 1)
    return {"record_count": len(states), "redeemed_count": redeemed}


async def _stage_titles(
    mt: int, mid: str, token: str, ctx: dict[str, Any]
) -> dict[str, Any]:
    """阶段 7：称号（封印）进度数据源 = 组件 900 明细；与阶段 6 共用同一份缓存，
    不会多发一次请求。"""
    from core import bungie_api

    detail = await bungie_api.get_records_detail(mt, mid, access_token=token)
    if not detail:
        raise RuntimeError("成就明细拉取失败（隐私或平台不符）")
    with_progress = sum(
        1 for e in detail.values() if isinstance(e, dict) and e.get("objectives")
    )
    return {"record_count": len(detail), "with_objectives": with_progress}


_STAGES = {
    DATA_PROFILE: _stage_profile,
    DATA_METRICS: _stage_metrics,
    DATA_RAID_HISTORY: _scan_stage("raid"),
    DATA_DUNGEON_HISTORY: _scan_stage("dungeon"),
    DATA_SHERPA: _stage_sherpa,
    DATA_DAYONE: _stage_dayone,
    DATA_TITLES: _stage_titles,
}


# ---------------------------------------------------------------------------
# 五、自动清理（bot.py 每日定时 / CLI 手动）
# ---------------------------------------------------------------------------
async def cold_sweep(*, coold_days: int | None = None) -> dict[str, Any]:
    """90 天无查询 → COLD：清派生 JSON + PGCR/导师 KV 缓存，保留身份。"""
    days = coold_days if coold_days is not None else COLD_DAYS
    cutoff = utcnow() - timedelta(days=days)
    swept: list[str] = []
    async with get_session() as session:
        rows = await list_profiles(
            session, statuses=[STATUS_ACTIVE], no_query_before=cutoff, limit=1000
        )
        for row in rows:
            await update_profile_status(session, row.id, status=STATUS_COLD)
            await delete_player_data(
                session, row.membership_type, row.membership_id, list(_COLD_DATA_TYPES)
            )
            await delete_member_cache_rows(
                session,
                ["pgcr:", "sherpa:"],
                row.membership_type,
                row.membership_id,
            )
            swept.append(f"{row.membership_type}/{row.membership_id}")
    if swept:
        _log("info", f"COLD 清理 {len(swept)} 个档案（>{days} 天无查询）| {swept[:5]}...")
    return {"cold": swept}


async def archive_sweep(*, archive_days: int | None = None) -> dict[str, Any]:
    """180 天无查询 → EXPIRED：删全部 player_data + 全部 KV 缓存，只留身份行。"""
    days = archive_days if archive_days is not None else ARCHIVE_DAYS
    cutoff = utcnow() - timedelta(days=days)
    swept: list[str] = []
    async with get_session() as session:
        rows = await list_profiles(session, no_query_before=cutoff, limit=1000)
        for row in rows:
            await update_profile_status(session, row.id, status=STATUS_EXPIRED)
            await delete_player_data(session, row.membership_type, row.membership_id)
            await delete_member_cache_rows(
                session,
                ["pgcr:", "sherpa:", "profile", "records"],
                row.membership_type,
                row.membership_id,
                exact_keys=[f"{row.membership_type}:{row.membership_id}"],
            )
            swept.append(f"{row.membership_type}/{row.membership_id}")
    if swept:
        _log("info", f"EXPIRED 清理 {len(swept)} 个档案（>{days} 天无查询）| {swept[:5]}...")
    return {"expired": swept}


async def recover_stuck(*, stuck_minutes: int | None = None) -> dict[str, Any]:
    """BUILDING 卡死恢复（容器重启 / 任务被杀会留下永久的 BUILDING）。"""
    minutes = stuck_minutes if stuck_minutes is not None else STUCK_BUILDING_MINUTES
    cutoff = utcnow() - timedelta(minutes=minutes)
    swept: list[str] = []
    async with get_session() as session:
        rows = await list_profiles(session, statuses=[STATUS_BUILDING], limit=1000)
        for row in rows:
            if row.created_at and row.created_at > cutoff:
                continue  # 刚建的，可能正在跑
            await update_profile_status(
                session, row.id, status=STATUS_EXPIRED, append_error="stuck building"
            )
            swept.append(f"{row.membership_type}/{row.membership_id}")
    if swept:
        _log("info", f"卡死恢复 {len(swept)} 个档案（BUILDING 超过 {minutes} 分钟）")
    return {"recovered": swept}


async def run_cleanup() -> dict[str, Any]:
    """清理总入口（每日定时任务 / CLI 共用）。失败不抛，返回计数。"""
    out: dict[str, Any] = {}
    try:
        out.update(await recover_stuck())
        out.update(await cold_sweep())
        out.update(await archive_sweep())
        async with get_session() as session:
            out["purged_cache"] = await purge_expired_cache(session)
    except Exception as exc:  # noqa: BLE001 - 清理失败绝不影响主流程
        logger.warning(f"{TAG} 清理任务异常（已忽略）| {type(exc).__name__}: {exc}")
    _log("info", f"清理任务结束 | {out}")
    return out


async def status_snapshot() -> dict[str, Any]:
    """档案总览（CLI --status / 运维自查用）。"""
    out: dict[str, Any] = {"total": 0, "by_status": {}, "inflight": sorted(_INFLIGHT)}
    async with get_session() as session:
        rows = await list_profiles(session, limit=100000)
    out["total"] = len(rows)
    for row in rows:
        out["by_status"][row.status] = out["by_status"].get(row.status, 0) + 1
    return out


# ---------------------------------------------------------------------------
# 六、CLI（手动建档 / 清理 / 状态）：python -m core.guardian ...
# ---------------------------------------------------------------------------
async def _amain(argv: list[str]) -> int:
    from core.database import init_db

    parser = argparse.ArgumentParser(description="机灵大哥 · GuardianProfile 玩家档案")
    parser.add_argument("--build", nargs=2, metavar=("MT", "MID"), help="立即构建一个档案")
    parser.add_argument("--token", default="", help="--build 用的 access_token（可选）")
    parser.add_argument("--cleanup", action="store_true", help="执行清理（卡死/COLD/EXPIRED）")
    parser.add_argument("--status", action="store_true", help="打印档案总览")
    args = parser.parse_args(argv)

    await init_db()
    if args.build:
        mt, mid = int(args.build[0]), str(args.build[1])
        print(f"构建 {mt}/{mid} ...")
        result = await _build_one(mt, mid, args.token, stages=FULL_STAGES)
        print(f"完成 | 成功={result['done']} | 失败={result['failed']}")
        return 0 if not result["failed"] else 1
    if args.cleanup:
        print(await run_cleanup())
        return 0
    if args.status:
        import json

        print(json.dumps(await status_snapshot(), ensure_ascii=False, indent=2))
        return 0
    parser.print_help()
    return 0


def _main(argv: list[str] | None = None) -> int:
    return asyncio.run(_amain(list(argv or [])))


if __name__ == "__main__":
    raise SystemExit(_main())


