# -*- coding: utf-8 -*-
"""机灵大哥 · 导师（Sherpa）统计 —— 基于 PGCR 重算，按「副本 + 难度」分别计数。

为什么要重算
------------
Bungie 官方导师指标（profile 组件 1100）是**副本族级**的：一个副本只有一条
career 指标，指标名不带难度 ⇒ 同副本的「标准」「大师」必然拿到同一个数。
穷尽核查（Manifest 全部 DestinyMetricDefinition、组件 100~1300、7906 条 Record、
官方 Swagger）确认 Bungie 侧**不存在分难度的导师数据**，所以只能自己算。

口径（与规划书一致，两处按实测修正）
------------------------------------
1. 一场**完整通关**中，首次完成该（副本 + 难度）的玩家人数 = 本场导师贡献数量；
2. 该数量**全额加给本场所有非首次完成的玩家**（不是每人 +1）；
3. 统计的是「带过多少个新人」，不是「参与过多少次带人局」；
4. 难度隔离：主键含难度，普通完成 50 次不影响大师的首次判定。

⚠️ 两处按 2026-10-13 真实 PGCR 实测修正了规划书的字段理解
--------------------------------------------------------
· ``values.startSeconds`` 不是「在场秒数」，而是**进入活动的时刻偏移**
  （从头在场 0~5 秒；中途加入实测 1023 / 6183 / 22218）。
  ⇒ 判「中途加入」用它，判「待够久」用 ``values.timePlayedSeconds``。
  规划书把 startSeconds 当秒数并拿它 ×0.6 比基准是**错的**，这里已改正。
· 同一玩家在一场里可能有**多条 entry**（掉线重连，实测同局出现 2 条），
  必须按 membershipId 合并：completed 取或、start 取最小、played 取最大。

★ 第二阶段（2026-10-13）：首次判定改为查队友自己的历史，三态化
------------------------------------------------------------------
旧版用两个**代理信号**推断「这个队友是不是第一次通关」：
    · 「他在我们的数据集里第一次出现」
    · ``SHERPA_MIN_OBSERVATIONS`` 出场次数门槛
两者都不是证据。真实账号实测：判为首次的人次里 **79.5% 在本地只出现过 1 次**
（人家早就通关过，只是第一次跟我们打）⇒ 系统性高估。现已**全部删除**，
改为 :mod:`core.sherpa_verify` 的三态判定：

    ``CLEARED_BEFORE``        查到他在此之前通关过 ⇒ 不是新人
    ``FIRST_CLEAR_VERIFIED``  生涯完成数闭合成立，证明他此前从未通关 ⇒ 是新人
    ``UNVERIFIABLE``          证据不足 ⇒ **不计入任何一方的贡献**（不当事后诸葛）

只有 ``FIRST_CLEAR_VERIFIED`` 会产生导师贡献，其余一律不产生。

⚠️ 尾王检查点（第二阶段抽样结论，2026-10-13）
--------------------------------------------
PGCR 的顶层字段实测只有 ``['activityDetails', 'activityDifficultyTier',
'activityWasStartedFromBeginning', 'entries', 'period', 'startingPhaseIndex', 'teams']``
（万神殿多一个 ``selectedSkullHashes``），**没有任何 encounter / boss 字段**；
``startingPhaseIndex`` 在检查点局同样返回 0，``activityWasStartedFromBeginning``
在 9790s 的长局也会返回 False —— 两个字段都**不能**用来区分「完整通关 / 尾王检查点」。
entry 层也没有 boss 相关字段。
⇒ 本模块**不做**「这一局是不是尾王击杀」的推断（那只能是猜）。可用的完成证据
只有 PGCR 的 ``completed == 1``，而按口径「尾王检查点击杀也算通关」，两者一致。

下界声明
--------
Bungie 活动历史每角色最多 250 条（本项目翻 8 页 = 2000 条/角色，但服务端对
单模式的窗口仍可能截断）。窗口外的历史看不到 ⇒ 三态判定会把这类情形显式地标成
``UNVERIFIABLE``（而不是偷偷当新人）。所以自算产出的是**有据可查的下界**，
不是精确值。

⚠️ 官方指标怎么用（2026-10-13 三次修订 · 用户定稿）
---------------------------------------------------
官方「担任导师」指标（组件 1100）的 Manifest 原文是「带领完成首次『X』的守护者
**总人数**」——**副本族级**、每副本一条、指标名不带难度，实测 Bungie 侧不存在
分难度的导师数据。用户定稿：**这个族级总数就是该副本两个难度之和**，
要求「以官方值为总量/上限，两个难度自己算」。
⇒ 卡片「担任导师」列 = **官方族级总数按自算下界比例拆到两难度**（和 == 官方值），
见 `build_display_counts`。自算值本身**仍然是下界**，不会被当成精确值；
两行之和是**官方值**，不是「官方值 + 自算值」。

调度
----
全量一次要抓 800+ 场 PGCR（实测突袭 533 + 地牢 325，单场 ~2.2s，12 并发 ≈ 3 分钟），
QQ 查询等不起 ⇒ 走「后台增量 + 永久缓存」：
    · 每场 PGCR 名单落库**永不过期**（PGCR 不可变），第二次扫描只抓新增场次；
    · 首次查询触发后台扫描，卡片先沿用官方指标值，扫完下次查询即切换为重算值；
    · 每晚 03:00 的 core.prefetch 会顺带跑一遍增量。
"""

from __future__ import annotations

import asyncio
import statistics
import time
from datetime import datetime, timezone
from typing import Any

from nonebot.log import logger

from core import bungie_api, config
from core.cache_versions import EV_VERSION, RESULT_VERSION
from core.database import get_cache, get_session, set_cache

# ---------------------------------------------------------------------------
# 常量
# ---------------------------------------------------------------------------
# 候选时长区间。⚠️ 这只是**控请求量**的启发式，不是正确性判据：
# 第二阶段抽样确认 PGCR 里**没有**任何 encounter / boss / checkpoint 字段，
# 检查点局与主体局共用同一个 directorActivityHash，startingPhaseIndex 恒为 0
# （12 个副本全部实测），activityWasStartedFromBeginning 与时长无相关性
# ⇒ 「这一局是不是尾王击杀」在数据里**不可判定**，不能靠时长去猜。
# 被这条过滤砍掉的场次只会让结果**偏小**（保守方向），绝不会造出偏大的假数。
_MIN_DURATION: dict[str, float] = {"raid": 300.0, "dungeon": 120.0}
_MAX_DURATION: dict[str, float] = {"raid": 6 * 3600.0, "dungeon": 3 * 3600.0}
_MODE_OF_KIND: dict[str, int] = {"raid": 4, "dungeon": 82}

# 中途加入判定：进入时刻偏移超过该秒数即视为「不是从头打的」
# （实测从头在场 0~5 秒，中途加入 1023 / 3669 / 6183 / 22218）
_LATE_JOIN_SECONDS = 120.0
# 在场时长达标比例：低于该 (副本,难度) 基准时长的比例 → 不计入（挂机/掉线）
_PLAYED_RATIO = 0.6
# 基准时长的最小样本量：不足则不校验在场时长（规划书 §4）
_MIN_BASELINE_SAMPLES = 5

# ⚠️ 2026-10-13 三次修订：``SHERPA_RAID_DISPLAY`` 开关**已作废**。
#    旧 ``official_split`` 口径（官方族级值 × 重算比例拆到各行）被 §二 明令禁止
#    （官方值与自算值永不相加、永不按比例拆分），旧 ``recalc`` 口径里
#    「重算无数据 → 官方值整额挂标准行」也被证明会让同族两行显示同一个数
#    （线上事故：突袭「导师列没有难度区分」、地牢「不显示导师」）。
#    现在只有一种口径：**按难度的重算下界**，见 `build_display_counts`。
_SCAN_CONCURRENCY = 12
# 事件结构版本：v2 在 players 行里加了 membershipType（v1 缺它 ⇒ 跨平台队友查不到
# 历史 ⇒ 全员 UNVERIFIABLE）。键里带版本号，v1 缓存**永远读不到**，只会被自然重抓。
#
# ⚠️ 2026-10-13 第三阶段 P4：**2 → 3**。P4 把难度规范名从
#    标准/传说/大师/巅峰 收敛为 标准/大师（巅峰 → 大师、传说 → 标准）。
#    **事件里带 difficulty（= 当时的规范难度名）**，而槽位是拿事件的 difficulty 建的
#    ⇒ 旧 ev 缓存会造出「巅峰」槽位，而目录里已经没有这个 canon ⇒
#    `activity_evidence.classify_slot` 判成 `variant_uncertain` ⇒ 那些槽位
#    **白丢**（实测目标账号突袭侧 27 个槽位如此）。
#    升版本 ⇒ 旧 ev 缓存按未命中处理、按新口径重建，**不会被误读**。
#    ⚠️ credit 缓存与本版本**同源同命**（同一次 scan 写出、键里都存 canon），
#    所以 `get_credits()` 也必须校验同一个版本号 —— 见该函数。
#    ⚠️ credit 缓存与 ev 缓存**不再同版本**（2026-10-13 三次修订起）：
#    见下方 `_RESULT_VERSION`。
# （版本含义与「何时升」见 core/cache_versions.py —— 集中管理，避免四处漂移）
_EV_VERSION = EV_VERSION

# ---------------------------------------------------------------------------
# 结果（credit）缓存版本
# ---------------------------------------------------------------------------
# ⚠️ 为什么与 `_EV_VERSION` **分开**
# -------------------------------
# `_EV_VERSION` 管的是「事件（PGCR 名单）」结构 —— 结构没变就不该作废，
# 作废一次要重抓 800+ 场 PGCR（~3 分钟 + 大量配额）。
# `_RESULT_VERSION` 管的是「判定结果 / 卡片取值」口径 —— 判定标准一变（例如
# 2026-10-13 三次修订把闭合判定从「整族封禁」改为「逐槽位」，以及导师列改为
# 「官方族级总数按自算比例拆到两难度」），旧结果就必须作废，否则卡片会继续
# 显示旧口径的数字。**事件没变，所以只作废结果，不重抓 PGCR。**
#
#   v3（隐式，与 _EV_VERSION 同值）→ v4：
#     · 闭合判定改为逐槽位（族级只封禁 无指标/单遭遇/注册表缺失）；
#     · 导师列 = 官方族级总数按自算下界比例拆分（和 == 官方值）。
#   v4 → v5（2026-10-13 六次修订，用户报的导师数错误）：
#     · **难度槽位判定口径**：大师/标准槽位不再用「整族的 W」去比「族级 C」——
#       族级 W 把两个难度混在一起，会把「标准通关在窗口外」误判成「大师也无法
#       判定」（反之亦然）。族级闭合只在 SUPPORTED 族上成立；其余族降级到
#       「槽位历史负面证据」（翻到副本发布日之前 + 没有更早的同难度通关）。
#     · prior 扫描对**大师**槽位额外带上「更高难度同义变体」（竞赛/挑战/专家）。
# （同上：口径说明见 core/cache_versions.py）
_RESULT_VERSION = RESULT_VERSION

# 扫描去重（两层，互不干扰）：
#   _inflight      —— scan() 执行期间占位，防止同一目标被并发扫描两次
#   _inflight_task —— 同目标的扫描任务句柄：卡片层**等它跑完**再出图
#                    （2026-10-13 五次修订，用户要求「每次查询输出的图片都必须是
#                     完整数据的图片」⇒ 不再「后台起一轮 + 本次出『重算中』占位图」，
#                     改为**就地等这一轮跑完**。并发查询共享同一个任务，不重复扫。）
_inflight: set[str] = set()
_inflight_task: dict[str, "asyncio.Task[Any]"] = {}


# ---------------------------------------------------------------------------
# 缓存键
# ---------------------------------------------------------------------------
def _ev_key(membership_type: int, membership_id: str, kind: str) -> str:
    return f"sherpa:ev:{membership_type}:{membership_id}:{kind}"


def _credit_key(membership_type: int, membership_id: str, kind: str) -> str:
    # ⚠️ 键里**不带版本号**（历史原因），版本契约靠 payload 里的 "v" 字段 + 读取时校验，
    #    见 `get_credits()`。`credits` 的键是 "<副本>|<规范难度>"，难度口径一变就作废。
    return f"sherpa:credit:{membership_type}:{membership_id}:{kind}"


def _inflight_key(membership_type: int, membership_id: str, kind: str) -> str:
    return f"{membership_type}:{membership_id}:{kind}"


# ---------------------------------------------------------------------------
# 配置
# ---------------------------------------------------------------------------
def _enabled() -> bool:
    return config.setting_bool("SHERPA_ENABLED", True)


def _concurrency() -> int:
    return max(1, config.setting_int("SHERPA_CONCURRENCY", _SCAN_CONCURRENCY))


def _audit_enabled() -> bool:
    """逐槽位对账（JSONL）开关。

    默认 **关**：正常出卡路径不需要它，开着会多占内存、也会把队友 membershipId
    落到磁盘（虽然是调试产物，但没必要常开）。审计时用环境变量打开：

        SHERPA_AUDIT=1
        SHERPA_AUDIT_PATH=E:\\...\\_sherpa_audit      # 目录，缺省 QQBOT_DATA_DIR/audit
    """
    return config.setting_bool("SHERPA_AUDIT", False)


def _write_audit_jsonl(
    membership_type: int, membership_id: str, kind: str, audit: list[dict[str, Any]]
) -> None:
    """把逐槽位对账记录写成 JSONL（一行一条，便于 jq / pandas 分析）。

    ⚠️ 仅调试用：文件落在 data 目录下，**不进卡片、不进日志正文**。
    """
    try:
        import json
        from pathlib import Path

        base = config.setting("SHERPA_AUDIT_PATH", "") or str(
            config.DATA_DIR / "audit"
        )
        target = Path(base)
        target.mkdir(parents=True, exist_ok=True)
        path = target / f"sherpa_slots_{membership_type}_{membership_id}_{kind}.jsonl"
        with path.open("w", encoding="utf-8") as fh:
            for rec in audit:
                fh.write(json.dumps(rec, ensure_ascii=False) + "\n")
        logger.info(f"[sherpa] 逐槽位对账已写出 | 条数={len(audit)} | {path}")
    except Exception as exc:  # noqa: BLE001
        logger.warning(f"[sherpa] 逐槽位对账写出失败（忽略）| {exc}")


# ---------------------------------------------------------------------------
# 事件编解码（紧凑格式，落库体积小）
# ---------------------------------------------------------------------------
def _encode_event(
    instance_id: str, base_name: str, canon: str, period: str,
    spi: int | None, dur: float, players: dict[str, dict[str, Any]],
) -> dict[str, Any]:
    """一场 → 紧凑记录。

    players 压成 ``[mid, mt, completed, start(整), played(整)]``。
    ⚠️ ``mt``（membershipType）是 v2 才有的：跨平台队友（PSN=2 / Epic=6）拿不到
    membershipType 就查不到他自己的历史，三态核验会全落到 UNVERIFIABLE。
    """
    return {
        "i": instance_id,
        "b": base_name,
        "c": canon,
        "p": period,
        "s": spi if spi is not None else -1,
        "d": round(dur, 1),
        "n": [
            [mid, int(p.get("mt") or 0), int(p["completed"]),
             int(p["start"]), int(p["played"])]
            for mid, p in players.items()
        ],
    }


# ---------------------------------------------------------------------------
# 抓取
# ---------------------------------------------------------------------------
async def _fetch_history(membership_type: int, membership_id: str, kind: str,
                         access_token: str) -> tuple[list[dict[str, Any]], bool]:
    """拉该模式的通关候选，返回 (候选条目, 是否可能截断)。"""
    char_ids = await bungie_api.get_character_ids(
        membership_type, membership_id, access_token
    )
    raw = await bungie_api.get_activity_history(
        membership_type, membership_id, char_ids, access_token,
        _MODE_OF_KIND[kind],
    )
    # 截断推定：条目数 ≥ 250 × 角色数 ⇒ 至少有一个角色打满单页，历史很可能被截
    truncated = len(raw) >= 250 * max(len(char_ids), 1)

    def _val(entry: dict[str, Any], name: str) -> float:
        got = ((entry.get("values") or {}).get(name) or {}).get("basic", {}).get("value")
        return float(got) if isinstance(got, (int, float)) else 0.0

    seen: set[str] = set()
    cands: list[dict[str, Any]] = []
    for entry in raw:
        vals = entry.get("values") or {}
        completed = ((vals.get("completed") or {}).get("basic") or {}).get("value")
        reason = ((vals.get("completionReason") or {}).get("basic") or {}).get("value")
        if completed != 1 or reason != 0:
            continue  # 未完成 / 失败离场
        iid = str((entry.get("activityDetails") or {}).get("instanceId") or "")
        if not iid or iid in seen:
            continue
        seen.add(iid)
        dur = _val(entry, "activityDurationSeconds")
        if not _MIN_DURATION[kind] <= dur <= _MAX_DURATION[kind]:
            continue  # checkpoint 速通 / 挂机极长记录
        ref = (entry.get("activityDetails") or {}).get("directorActivityHash")
        cands.append({
            "iid": iid,
            "ref": int(ref) & 0xFFFFFFFF if isinstance(ref, (int, float)) else None,
            "period": str(entry.get("period") or ""),
            "dur": dur,
        })
    return cands, truncated


async def _scan_events(
    membership_type: int, membership_id: str, kind: str, access_token: str,
    hash_index: dict[int, tuple[str, str]],
) -> tuple[list[dict[str, Any]], int, bool, str]:
    """抓（增量）全部候选场次的名单，返回 (events, 本次实抓数, truncated, window_start)。"""
    cands, truncated = await _fetch_history(
        membership_type, membership_id, kind, access_token
    )
    window_start = min((c["period"] for c in cands if c["period"]), default="")

    known: dict[str, dict[str, Any]] = {}
    try:
        async with get_session() as session:
            cached = await get_cache(session, _ev_key(membership_type, membership_id, kind))
        if isinstance(cached, dict) and cached.get("v") == _EV_VERSION:
            for ev in cached.get("events") or []:
                known[str(ev.get("i"))] = ev
    except Exception as exc:  # noqa: BLE001
        logger.warning(f"[sherpa] 事件缓存读取失败（按全量处理）| {exc}")

    # 只保留仍在当前候选里、且能定位到行的事件（副本下架 / 目录调整会自动淘汰）
    events: dict[str, dict[str, Any]] = {}
    alive = {c["iid"] for c in cands}
    for iid, ev in known.items():
        if iid in alive and (ev.get("b"), ev.get("c")):
            events[iid] = ev

    todo = [c for c in cands if c["iid"] not in events]
    fetched = 0
    unlocated = 0
    if todo:
        sem = asyncio.Semaphore(_concurrency())
        started = time.perf_counter()

        async def _one(cand: dict[str, Any]) -> tuple[dict[str, Any], dict[str, Any]] | None:
            async with sem:
                try:
                    roster = await bungie_api.get_pgcr_roster(cand["iid"])
                except Exception as exc:  # noqa: BLE001
                    logger.warning(
                        f"[sherpa] 名单拉取失败 | instanceId={cand['iid']} | {exc}"
                    )
                    return None
            return cand, roster

        results = await asyncio.gather(
            *(_one(c) for c in todo), return_exceptions=True
        )
        for item in results:
            if not isinstance(item, tuple):
                continue
            cand, roster = item
            if not roster or not roster.get("players"):
                continue
            ref = roster.get("ref")
            if ref is None:
                ref = cand["ref"]
            slot = hash_index.get(int(ref) & 0xFFFFFFFF) if ref is not None else None
            if slot is None:
                unlocated += 1
                continue
            base_name, canon = slot
            events[cand["iid"]] = _encode_event(
                cand["iid"], base_name, canon,
                roster.get("period") or cand["period"],
                roster.get("spi"),
                roster.get("dur") or cand["dur"],
                roster["players"],
            )
            fetched += 1
        logger.info(
            f"[sherpa] 名单抓取 | {kind} | 候选={len(todo)} | 实抓={fetched} | "
            f"难度未定位={unlocated} | 耗时={(time.perf_counter() - started) * 1000:.0f}ms | "
            f"并发={_concurrency()}"
        )
    return list(events.values()), fetched, truncated, window_start


# ---------------------------------------------------------------------------
# 统计（纯函数，可单测）
# ---------------------------------------------------------------------------
def participation_index(
    events: list[dict[str, Any]],
) -> tuple[list[dict[str, Any]], dict[str, list[str]], dict[str, dict[str, Any]]]:
    """算每场的「完整参与」名单（纯函数，可单测）。

    Returns:
        (ordered, counted_by_iid, meta)
        · ordered         —— 按 period 升序的事件列表
        · counted_by_iid  —— instanceId → 通过参与校验的 mid 列表
        · meta            —— {"baseline": {(base, canon): 中位时长}, ...}
    """
    ordered = sorted(events, key=lambda e: str(e.get("p") or ""))
    durations: dict[tuple[str, str], list[float]] = {}
    for e in ordered:
        durations.setdefault((str(e["b"]), str(e["c"])), []).append(float(e.get("d") or 0))
    # 基准时长：(副本, 难度) 的场次墙钟时长中位数（样本不足则不校验在场时长）
    baseline = {
        key: statistics.median(vals)
        for key, vals in durations.items()
        if len(vals) >= _MIN_BASELINE_SAMPLES
    }
    counted_by_iid: dict[str, list[str]] = {}
    for e in ordered:
        floor = baseline.get((str(e["b"]), str(e["c"])))
        out: list[str] = []
        for row in e.get("n") or []:
            if len(row) < 5:
                continue
            mid, _mt, completed, start, played = row[0], row[1], row[2], row[3], row[4]
            if completed != 1:
                continue
            if start > _LATE_JOIN_SECONDS:
                continue  # 中途加入，不算完整参与
            if floor is not None and played < floor * _PLAYED_RATIO:
                continue  # 在场时长明显不足（挂机 / 掉线）
            out.append(str(mid))
        counted_by_iid[str(e["i"])] = out
    return ordered, counted_by_iid, {"baseline": {f"{b}|{c}": v for (b, c), v in baseline.items()}}


def collect_slots(
    ordered: list[dict[str, Any]], counted_by_iid: dict[str, list[str]]
) -> tuple[dict[tuple[str, str, str], list[str]], dict[str, int], dict[tuple[str, str, str], str]]:
    """把「谁在什么时候打过什么」摊成待核验槽位（纯函数，可单测）。

    Returns:
        (slots, mt_by_mid, first_iid)
        · slots      —— (mid, base, canon) → **升序**的时刻列表；
                        首项就是要判「是不是他首次」的那一场。
        · mt_by_mid  —— mid → membershipType（roster v2 才有）
        · first_iid  —— (mid, base, canon) → 最早那一场的 instanceId
    """
    mt_by_mid: dict[str, int] = {}
    pairs: dict[tuple[str, str, str], list[tuple[str, str]]] = {}
    for e in ordered:
        base, canon = str(e["b"]), str(e["c"])
        period = str(e.get("p") or "")
        iid = str(e.get("i") or "")
        for row in e.get("n") or []:
            if len(row) < 5:
                continue
            mt = int(row[1] or 0)
            if mt:
                mt_by_mid.setdefault(str(row[0]), mt)
        for mid in counted_by_iid.get(iid, ()):
            pairs.setdefault((mid, base, canon), []).append((period, iid))
    slots: dict[tuple[str, str, str], list[str]] = {}
    first_iid: dict[tuple[str, str, str], str] = {}
    for key, items in pairs.items():
        items.sort()  # 升序 ⇒ 首项就是「最早一场」，即要判定的那一场
        slots[key] = [p for p, _ in items]
        first_iid[key] = items[0][1]
    return slots, mt_by_mid, first_iid


def apply_verdicts(
    ordered: list[dict[str, Any]],
    counted_by_iid: dict[str, list[str]],
    slots: dict[tuple[str, str, str], list[str]],
    first_iid: dict[tuple[str, str, str], str],
    verdicts: dict[tuple[str, str, str], tuple[str, str]],
    target_membership_id: str,
    audit: list[dict[str, Any]] | None = None,
) -> tuple[dict[tuple[str, str], int], dict[str, Any]]:
    """把三态判定结果落成导师贡献（纯函数，可单测）。

    规则（与规划书一致）：
      · 只有 ``FIRST_CLEAR_VERIFIED`` 的玩家算新人；
      · 新人记在他**最早那一场**（判定成立的那一场），不是每一场都记；
      · 本场新人数量**全额**加给本场所有非首次完成的玩家（不是每人 +1）；
      · 目标玩家自己若是新人，本场不产生他的贡献。

    Args:
        audit: 可选的逐槽位对账记录（由 ``sherpa_verify.verify_slots`` 产出）。
               传入时会把「是否形成贡献 / 未形成贡献的原因」回填进去，
               用来解释「已验证槽位数 ≠ 最终贡献数」的差额（第三阶段 P1-A）。
    """
    from core import sherpa_verify

    stats: dict[str, Any] = {
        "instances": len(ordered),
        "slots": len(slots),
        "cleared_before": 0,
        "first_verified": 0,
        "unverifiable": 0,
        "newbie_instances": 0,
        "credit_total": 0,
        "reason_hist": {},
        "not_credited_hist": {},
    }
    newbies_by_iid: dict[str, list[str]] = {}
    newbie_keys: dict[tuple[str, str, str], str] = {}  # key → first_iid
    for key, (state, reason) in verdicts.items():
        if state == sherpa_verify.FIRST_CLEAR_VERIFIED:
            stats["first_verified"] += 1
            iid = first_iid.get(key)
            if iid:
                newbies_by_iid.setdefault(iid, []).append(key[0])
                newbie_keys[key] = iid
            else:
                newbie_keys[key] = ""
        elif state == sherpa_verify.CLEARED_BEFORE:
            stats["cleared_before"] += 1
        else:
            stats["unverifiable"] += 1
            stats["reason_hist"][reason or "unknown"] = (
                stats["reason_hist"].get(reason or "unknown", 0) + 1
            )

    # 已验证槽位 → 是否真的变成贡献（第三阶段对账核心）
    credited: dict[tuple[str, str, str], str] = {}
    credits: dict[tuple[str, str], int] = {}
    for e in ordered:
        iid = str(e.get("i") or "")
        counted = counted_by_iid.get(iid) or []
        if not counted:
            continue
        newbies = newbies_by_iid.get(iid) or []
        if not newbies:
            continue
        if target_membership_id in newbies:
            for mid in newbies:
                credited[(mid, str(e["b"]), str(e["c"]))] = "target_was_newbie"
            continue  # 目标玩家自己就是新人 ⇒ 本场不算他的导师贡献
        if target_membership_id not in counted:
            for mid in newbies:
                credited[(mid, str(e["b"]), str(e["c"]))] = "target_not_in_instance"
            continue  # 目标玩家本场未通过完整参与校验
        key = (str(e["b"]), str(e["c"]))
        add = len(newbies)
        credits[key] = credits.get(key, 0) + add
        stats["credit_total"] += add
        stats["newbie_instances"] += 1
        for mid in newbies:
            credited[(mid, str(e["b"]), str(e["c"]))] = ""
        logger.info(
            f"[SHERPA] Instance:{iid} Activity:{key[0]} Difficulty:{key[1]} "
            f"FirstClears:{add} Newbies:{add}/{len(counted)} "
            f"Sherpa:{target_membership_id} Add:+{add} Counted:{len(counted)} "
            f"Mode:verified3state"
        )

    if audit is not None:
        _enrich_audit(audit, first_iid, newbie_keys, credited, stats)
    return credits, stats


def _enrich_audit(
    audit: list[dict[str, Any]],
    first_iid: dict[tuple[str, str, str], str],
    newbie_keys: dict[tuple[str, str, str], str],
    credited: dict[tuple[str, str, str], str],
    stats: dict[str, Any],
) -> None:
    """把「是否形成贡献」回填进逐槽位对账记录（原地修改）。"""
    from core import sherpa_verify

    hist: dict[str, int] = stats.setdefault("not_credited_hist", {})
    for rec in audit:
        key = (rec["mid"], rec["family"], rec["difficulty"])
        rec["first_instance"] = first_iid.get(key, "")
        if rec["verdict"] != sherpa_verify.FIRST_CLEAR_VERIFIED:
            rec["contributed"] = False
            rec["not_contributed_reason"] = rec["verdict"]
            continue
        if key not in newbie_keys:
            rec["contributed"] = False
            rec["not_contributed_reason"] = "no_first_instance"
            hist["no_first_instance"] = hist.get("no_first_instance", 0) + 1
            continue
        why = credited.get(key)
        if why is None:
            why = "instance_not_credited"
        rec["contributed"] = why == ""
        rec["not_contributed_reason"] = why
        if why:
            hist[why] = hist.get(why, 0) + 1
        else:
            hist["contributed"] = hist.get("contributed", 0) + 1


async def _official_sherpa(
    membership_type: int, membership_id: str, kind: str,
    catalog: list[dict[str, Any]],
) -> dict[str, int]:
    """官方「担任导师」指标（组件 1100，副本族级）——**卡片拆分的族级总量**。

    官方 Manifest 原文：「带领完成首次『X』的守护者总人数」（自某赛季起算），
    **副本族级**、每副本一条、不带难度。用户定稿：它就是该副本两个难度之和，
    卡片以它为总量、按自算下界比例拆到两难度（见 `build_display_counts`）。

    ⚠️ 仍然**不把官方值与自算值相加**：两行之和恒等于官方值。
    ⚠️ 本函数只做**提取**；拆分在 `build_display_counts`，标签呈现由卡片层决定。
    失败返回 {}（不影响主流程）。
    """
    try:
        from core import activity_catalog, manifest_db
    except Exception as exc:  # noqa: BLE001
        logger.warning(f"[sherpa] 官方指标依赖导入失败 | {exc}")
        return {}
    try:
        metrics = await bungie_api.get_metrics(membership_type, membership_id)
        defs = await manifest_db.list_metric_definitions()
        bases = {row["base_name"] for row in catalog}
        return activity_catalog.extract_sherpa_by_raid(metrics, defs, bases)
    except Exception as exc:  # noqa: BLE001
        logger.warning(f"[sherpa] 官方导师指标读取失败（按无处理）| {type(exc).__name__}: {exc}")
        return {}


# ---------------------------------------------------------------------------
# 扫描与缓存
# ---------------------------------------------------------------------------
async def scan(
    membership_type: int,
    membership_id: str,
    kind: str,
    access_token: str = "",
    rows: list[dict[str, Any]] | None = None,
) -> dict[str, Any]:
    """跑一轮（增量）扫描并写缓存，返回 credit 结果字典。

    任何失败都记日志并返回空结果，绝不冒泡到调用方。
    """
    # {official, recomputed, verified_instances, unverifiable, reason_hist} —— 官方值与
    # 自算值**分开放**，永不相加：两个口径完全不同（官方是副本族级总数、自算是按难度
    # 的有据可查下界）。卡片层用**自算比例**去拆**官方总量**（见 build_display_counts），
    # 那是「按比例分配官方值」，不是「官方值 + 自算值」，别混。
    result: dict[str, Any] = {
        "official": {}, "recomputed": {}, "verified_instances": 0,
        "unverifiable": 0, "reason_hist": {},
        "credits": {}, "window_start": "", "truncated": False,
        "scanned": 0, "fetched": 0, "ts": datetime.now(timezone.utc).isoformat(),
    }
    key = _inflight_key(membership_type, membership_id, kind)
    if key in _inflight:
        return result
    _inflight.add(key)
    started = time.perf_counter()
    try:
        from core import activity_catalog, sherpa_verify  # 延迟导入：activity_catalog 会反向 import 本模块

        catalog = rows if rows is not None else await activity_catalog.build_catalog(kind)
        hash_index: dict[int, tuple[str, str]] = {}
        # 六次修订：**更高难度同义变体**（竞赛 / 挑战 / 专家）hash → 副本名。
        # 只交给 sherpa_verify 做大师槽位的 prior 扫描（找更早的同难度通关），
        # 不进 hash_index ⇒ 不占行、不进任何 W 统计。
        variant_index: dict[int, str] = {}
        for row in catalog:
            for h in row.get("hashes") or ():
                hash_index[int(h) & 0xFFFFFFFF] = (row["base_name"], row["canon"])
            for h in row.get("master_variant_hashes") or ():
                variant_index[int(h) & 0xFFFFFFFF] = row["base_name"]

        events, fetched, truncated, window_start = await _scan_events(
            membership_type, membership_id, kind, access_token, hash_index
        )
        ordered, counted_by_iid, meta = participation_index(events)
        slots, mt_by_mid, first_iid = collect_slots(ordered, counted_by_iid)
        # 逐槽位对账记录：只在审计开关打开时收集（默认关，避免无谓内存与隐私面）
        audit: list[dict[str, Any]] | None = [] if _audit_enabled() else None
        verdicts, vstats = await sherpa_verify.verify_slots(
            slots, mt_by_mid, kind, hash_index,
            access_token=access_token, window_start=window_start, audit=audit,
            variant_index=variant_index,
        )
        credits, stats = apply_verdicts(
            ordered, counted_by_iid, slots, first_iid, verdicts, str(membership_id),
            audit=audit,
        )
        if audit is not None:
            _write_audit_jsonl(membership_type, membership_id, kind, audit)
        official = await _official_sherpa(membership_type, membership_id, kind, catalog)
        result.update({
            "official": official,
            "recomputed": {f"{b}|{c}": n for (b, c), n in credits.items()},
            "verified_instances": int(stats.get("newbie_instances") or 0),
            "unverifiable": int(stats.get("unverifiable") or 0),
            "reason_hist": stats.get("reason_hist") or {},
            "not_credited_hist": stats.get("not_credited_hist") or {},
            # 兼容旧调用方：卡片层仍按 credits 取数
            "credits": {f"{b}|{c}": n for (b, c), n in credits.items()},
            "window_start": window_start,
            "truncated": truncated,
            "scanned": len(events),
            "fetched": fetched,
            "verify": {
                "players": vstats.get("players"), "cached": vstats.get("cached"),
                "fetched": vstats.get("fetched"), "failed": vstats.get("failed"),
                "no_platform": vstats.get("no_platform"),
                "requests": vstats.get("requests"),
                "elapsed_ms": vstats.get("elapsed_ms"),
                "first_verified": stats.get("first_verified"),
                "cleared_before": stats.get("cleared_before"),
                "closure_blocked": vstats.get("closure_blocked"),
                "activity_blocked": vstats.get("activity_blocked"),
            },
        })
        payload_ev = {
            "v": _EV_VERSION, "events": events,
            "window_start": window_start, "truncated": truncated,
            "ts": result["ts"],
        }
        try:
            async with get_session() as session:
                await set_cache(
                    session, _ev_key(membership_type, membership_id, kind),
                    payload_ev, ttl_seconds=None,
                )
                # ⚠️ 写进缓存的副本必须带版本号：credit 的键是 "<副本>|<规范难度>"，
                #    难度口径 / 判定标准变更后旧结果作废，靠版本号让旧 payload 读不进来。
                #    ⚠️ 这里用 `_RESULT_VERSION`（**不是** `_EV_VERSION`）：事件没变，
                #    不该连带把 PGCR 名单缓存也作废掉。
                credit_payload = dict(result)
                credit_payload["v"] = _RESULT_VERSION
                await set_cache(
                    session, _credit_key(membership_type, membership_id, kind),
                    credit_payload, ttl_seconds=None,
                )
        except Exception as exc:  # noqa: BLE001
            logger.warning(f"[sherpa] 结果写入缓存失败 | {exc}")

        logger.info(
            f"[SHERPA-SUMMARY] kind={kind} | 场次={stats['instances']} "
            f"槽位={stats['slots']} 已通关过={stats['cleared_before']} "
            f"首次已证实={stats['first_verified']} 无法判定={stats['unverifiable']} "
            f"有新人场次={stats['newbie_instances']} "
            f"贡献总计={stats['credit_total']} 本次实抓={fetched} "
            f"官方族级合计={sum(official.values())} "
            f"闭合规则拦下={vstats.get('closure_blocked')} "
            f"活动类别拦下={vstats.get('activity_blocked')} "
            f"未成贡献分布={stats.get('not_credited_hist')} "
            f"核验请求={vstats.get('requests')} 耗时={vstats.get('elapsed_ms')}ms "
            f"窗口起点={window_start[:10] or '—'} 截断={truncated} "
            f"耗时={(time.perf_counter() - started) * 1000:.0f}ms"
        )
    except Exception as exc:  # noqa: BLE001
        logger.warning(f"[sherpa] 扫描失败（不影响出卡）| kind={kind} | {type(exc).__name__}: {exc}")
    finally:
        _inflight.discard(key)
    return result


def allocate_by_ratio(total: int, weights: dict[str, int]) -> dict[str, int]:
    """把 ``total`` 按 ``weights`` 的比例整分到各行（最大余数法，和恒等于 total）。

    ⚠️ **已回到卡片显示路径**（2026-10-13 三次修订 · 用户定稿）：
    导师列的取值现在是「**官方族级总数**按**自算下界**的比例拆到两个难度」
    （见 `build_display_counts`），本函数就是那个拆分器。

    历史：它一度因为 ``SHERPA_RAID_DISPLAY=official_split`` 被误用而退出过显示路径
    （那次是「拿官方值当总量、却**没有**自算比例，退化成一整额挂在标准行」，
    导致同族两行显示同一个数）。现在的调用点保证 ``sum(weights) > 0``，
    且**只拆官方总数、不把自算值当分子**，与那次事故不是一回事。

    卡片上「一行几个人」必须是整数，直接四舍五入会出现「各行相加 ≠ 官方值」
    这种一眼假的数据，所以这里用最大余数法补齐差额。
    """
    sum_w = sum(weights.values())
    if sum_w <= 0:
        return {}
    raw = {k: total * w / sum_w for k, w in weights.items()}
    floors = {k: int(v) for k, v in raw.items()}
    rest = total - sum(floors.values())
    order = sorted(raw, key=lambda k: raw[k] - floors[k], reverse=True)
    for i in range(max(rest, 0)):
        floors[order[i % len(order)]] += 1
    return floors


def build_display_counts(
    rows: list[dict[str, Any]],
    credits: dict[tuple[str, str], int],
    official: dict[str, int] | None = None,
) -> dict[tuple[str, str], int]:
    """卡片「担任导师」列取值（口径 2026-10-13 三次修订 · 用户定稿）。

    口径（一句话）：**官方族级总数是「两个难度的合计」，按自算下界把它拆到两行。**
    -----------------------------------------------------------------------------
    官方「担任导师」指标（组件 1100）的 Manifest 原文是
    「带领完成首次『X』的守护者总人数」——它是**副本族级**的（每副本一条、
    指标名不带难度），实测 Bungie 侧**不存在**分难度的导师数据。
    用户定稿：这个族级总数**就是**该副本两个难度之和（如救赎的边缘 = 18
    ⇒ 标准 + 大师 = 18），要求「把它设为上限/总数，两个难度自己算」。

    规则：
      1. 该族有官方值 ``O`` 且**自算下界之和 ≤ O** ⇒ **两行之和恒等于 O**；
         两行比例来自**自算下界** ``credits``（最大余数法，整数、和守恒）；
      2. 比例不可用时全额记在**基准难度**（目录里该族的第一个 canon，通常是「标准」）
         ——因为首次通关绝大多数发生在基准难度，且这样至少不会把数字凭空抹成 0。
         两种触发：自算对该族**完全没有数据**（权重全 0）；或自算下界之和
         **超过**官方总量（``total_w > O`` ⇒ 两套口径不一致，比例没有参考价值）。
      3. 该族**没有官方值**（地牢多数族）⇒ 退回纯自算下界：只有 > 0 的难度出行，
         没有证据就是「—」（§十：绝不把「无数据」显示成「已验证的 0」）。

    与 §二 的关系（**这是用户明确授权的一次例外，勿再自行改回**）
    ------------------------------------------------------------
    §二 原文禁止「官方值与自算值相加 / 按比例拆分 / 回填」。用户 2026-10-13
    看过线上数据后明确指示：突袭侧官方值可以拿来做参考，且它就是两个难度的合计
    ⇒ 允许**以官方值为族级总量、按自算下界比例拆到两难度**。
    注意这条例外**只放宽了「拆分」**，其余仍然成立：
      · 不把官方值与自算值**相加**（两行之和 = 官方值，不是官方值 + 自算值）；
      · 自算值本身**照旧是下界**，不因拆分而被当成精确值；
      · 官方值仍然**只作族级总量**，不会单独再挂一遍（旧「官方族级 N」标签已删）。

    Args:
        rows: 目录行（含 ``base_name`` / ``canon``）—— 用来**过滤**掉不在卡片上的键，
            同时顺手挡掉口径变更后残留的旧 canon（例如 P4 之前的「巅峰」）。
        credits: ``{(base_name, canon): 人数}``，来自 `credits_to_row_map`。
        official: ``{base_name: 官方族级总数}``，来自
            ``activity_catalog.extract_sherpa_by_raid``。缺省 ``None`` = 没有官方
            数据 ⇒ 全部按规则 3（纯自算下界）处理。
    """
    valid: dict[str, list[str]] = {}
    for r in rows:
        canons = valid.setdefault(r["base_name"], [])
        if r["canon"] not in canons:
            canons.append(r["canon"])
    if not valid:
        return {}

    off_map = official or {}
    out: dict[tuple[str, str], int] = {}
    stale: list[str] = []
    for key in credits:
        if key[0] not in valid:
            stale.append(f"{key[0]}|{key[1]}={credits[key]}")
    for base, canons in valid.items():
        weights: dict[str, int] = {}
        for c in canons:
            try:
                weights[c] = max(0, int(credits.get((base, c)) or 0))
            except (TypeError, ValueError):
                weights[c] = 0
        total_w = sum(weights.values())
        raw_official = off_map.get(base)
        if raw_official is None:
            # 规则 3：没有官方锚点 ⇒ 只给有证据的难度（可验证下界）。
            for c, v in weights.items():
                if v > 0:
                    out[(base, c)] = v
            continue
        try:
            official_total = max(0, int(raw_official))
        except (TypeError, ValueError):
            official_total = 0
        if total_w > 0 and total_w <= official_total:
            # 规则 1：按自算下界的比例把官方族级总数拆到各难度（和恒等于官方值）。
            # 前提：**自算下界之和不超过官方总量**。下界是「有据可查的最少次数」，
            # 超过官方值 ⇒ 两套「完成」定义已经对不上（官方指标覆盖范围比我们窄），
            # 此时那个比例**没有参考价值**，退回规则 2 的保守落点。
            alloc = allocate_by_ratio(official_total, weights)
        else:
            # 规则 1b / 2：比例不可用 ⇒ 全额记在**基准难度**（目录里第一个 canon）。
            # 触发条件：
            #   · 自算对该族完全没有数据（total_w == 0）；或
            #   · 自算下界之和 **超过**官方总量（total_w > official_total）
            #     ⇒ 口径不一致，比例不可信。
            # 实例（2026-10-13 五次修订 · 用户报障）：国王的陨落 官方=1，
            #   自算 标准1 / 大师3 ⇒ 按 1:3 拆会把仅有的 1 落到「大师」，
            #   而用户明确这 1 次是**普通**通关 ⇒ 改判后 标准=1 / 大师=0。
            # ⚠️ 其余难度**显式补 0**（而不是留空显示「—」）：官方值既然是
            #    「两个难度之和」，列里就得看得见这个和；留空会让 1/— 这种形态
            #    看起来像「少了一行」。
            alloc = {c: 0 for c in canons}
            alloc[canons[0]] = official_total
            if total_w > official_total:
                logger.warning(
                    f"[sherpa] {base} 自算下界之和 {total_w} > 官方总量 {official_total}"
                    f"（口径不一致，比例不可信）⇒ 全额记在基准难度 {canons[0]}"
                )
        for c, v in alloc.items():
            out[(base, c)] = v
    if stale:
        # 只可能是「难度口径变更后残留的旧键」或「目录里已经没有的族」——
        # 都是不该出现的，留一行日志便于定位（值本身已被丢弃）。
        logger.warning(
            "[sherpa] 重算结果里有 %d 个键不在当前目录口径内（已丢弃）| %s",
            len(stale), " / ".join(stale[:8]),
        )
    return out


async def get_credits(
    membership_type: int, membership_id: str, kind: str
) -> dict[str, Any] | None:
    """读已算好的导师结果；没有 / 版本不符返回 None。

    ⚠️ 必须校验 `_RESULT_VERSION`（**不是** `_EV_VERSION`）：`credits` 的键是
    `"<副本>|<规范难度>"`，判定标准或难度口径一变旧结果就作废。版本不符
    ⇒ 当未命中（触发一次后台重扫），**绝不误读**。
    ⚠️ 重扫**不会**重抓 PGCR —— 事件缓存走 `_EV_VERSION`，与这里互不影响。
    """
    try:
        async with get_session() as session:
            row = await get_cache(
                session, _credit_key(membership_type, membership_id, kind)
            )
    except Exception as exc:  # noqa: BLE001
        logger.warning(f"[sherpa] 结果缓存读取失败 | {exc}")
        return None
    if (
        isinstance(row, dict)
        and isinstance(row.get("credits"), dict)
        and row.get("v") == _RESULT_VERSION
    ):
        return row
    return None


def credits_to_row_map(payload: dict[str, Any] | None) -> dict[tuple[str, str], int]:
    """缓存里的 ``"base|canon"`` 字符串键 → 元组键（供卡片层查行）。"""
    if not payload:
        return {}
    raw = payload.get("credits") or {}
    out: dict[tuple[str, str], int] = {}
    for k, v in raw.items():
        base, _, canon = str(k).partition("|")
        if isinstance(v, int):
            out[(base, canon)] = v
    return out


async def get_or_schedule(
    membership_type: int,
    membership_id: str,
    kind: str,
    access_token: str = "",
) -> tuple[dict[tuple[str, str], int], str]:
    """卡片层入口：**等重算跑完**再返回结果（不再返回「重算中」占位）。

    ⚠️ 2026-10-13 五次修订（用户要求，勿改回）：
        用户原话「不要显示重算中……每次查询输出的图片都应该完整数据的图片」。
        旧行为是「没缓存 → 后台起一轮 + 本次返回空表 → 卡片显示『重算中』」，
        用户必须**再发一次**才看得到数字。现在改为**就地等这一轮跑完**再出图：
        第一次查询慢一点（重算耗时），之后命中缓存秒回。
        同一目标并发查询共享同一个任务（`_inflight_task`），不会重复扫。

    Returns:
        ({(base_name, canon): 人数}, 来源标记)：
        ``cache`` 结果就绪（**唯一正常路径**）/ ``off`` 功能被关闭 /
        ``error`` 重算失败或等待超时（此时列显示「—」，**绝不会**显示「重算中」）。
    """
    if not _enabled():
        return {}, "off"
    cached = await get_credits(membership_type, membership_id, kind)
    if cached is not None:
        return credits_to_row_map(cached), "cache"

    key = _inflight_key(membership_type, membership_id, kind)
    task = _inflight_task.get(key)
    if task is None or task.done():
        try:
            loop = asyncio.get_running_loop()
        except RuntimeError:
            # 离线脚本 / 无事件循环：起不了任务，直接同步算完（同样不返回占位）
            logger.info(f"[sherpa] 无运行中的事件循环，改为同步重算 | kind={kind}")
            await scan(membership_type, membership_id, kind, access_token)
            cached = await get_credits(membership_type, membership_id, kind)
            if cached is None:
                return {}, "error"
            return credits_to_row_map(cached), "cache"
        task = loop.create_task(
            _scan_task(key, membership_type, membership_id, kind, access_token)
        )
        _inflight_task[key] = task
        logger.info(
            f"[sherpa] 无缓存 → 等一轮重算完成后出图 | kind={kind} | mid={membership_id}"
        )

    # ⚠️ 2026-10-13 六次修订：280 → 600。
    #    实测（本地复现，浅 prior 全命中、深 prior 全冷）raid 全量重算 323.8s，
    #    旧默认 280s 会让**每次上线后第一次查询**都撞上超时 ⇒ 用户看到
    #    「导师列暂不可用（重算失败）」，与「每次查询都出完整数据的图片」直接冲突。
    #    深 prior 缓存键（`:deep:<floor>`）是六次修订新增的，上线首轮必然全冷，
    #    所以首轮就要按「冷缓存」的量级留时间；之后命中缓存是秒级。
    #    仍保留超时下限：API key 失效等硬故障不该让用户干等 10 分钟以上。
    wait = float(config.setting_int("SHERPA_WAIT_TIMEOUT", 600))
    try:
        # shield：等待方被取消（客户端断开）时**不**连带取消扫描 —— 它跑完仍会写缓存
        if wait > 0:
            await asyncio.wait_for(asyncio.shield(task), timeout=wait)
        else:
            await asyncio.shield(task)
    except asyncio.TimeoutError:
        logger.warning(
            f"[sherpa] 重算等待超时（{wait:.0f}s），本轮按「无数据」出图 | kind={kind} "
            f"| mid={membership_id}（后台继续算，下次查询即命中）"
        )
        return {}, "error"
    except Exception as exc:  # noqa: BLE001
        logger.warning(f"[sherpa] 重算失败 | {type(exc).__name__}: {exc}")
        return {}, "error"

    cached = await get_credits(membership_type, membership_id, kind)
    if cached is None:
        logger.warning(
            f"[sherpa] 重算已结束但仍无结果（按无数据出图）| kind={kind} | mid={membership_id}"
        )
        return {}, "error"
    return credits_to_row_map(cached), "cache"


async def _scan_task(
    key: str,
    membership_type: int,
    membership_id: str,
    kind: str,
    access_token: str,
) -> None:
    """`get_or_schedule` 用的扫描任务壳：异常只记日志，结束时摘掉句柄。"""
    try:
        await scan(membership_type, membership_id, kind, access_token)
    except Exception as exc:  # noqa: BLE001
        logger.warning(f"[sherpa] 重算异常 | {type(exc).__name__}: {exc}")
    finally:
        _inflight_task.pop(key, None)
