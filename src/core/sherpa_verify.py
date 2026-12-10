# -*- coding: utf-8 -*-
"""机灵大哥 · 队友「首次通关」三态核验（第二阶段核心）。

背景（为什么必须有这个模块）
----------------------------
旧实现用两个**代理信号**推断「这个队友是不是第一次通关」：
    1. 「他在我们的数据集里第一次出现」；
    2. ``SHERPA_MIN_OBSERVATIONS`` 出场次数门槛。
这两个都不是证据 —— 真实账号实测：判定为首次的人次里 **79.5% 在本地数据集里
总共只出现过 1 次**（人家早就通关过，只是第一次跟我们打），照旧逻辑算会系统性
高估 3~10 倍。第二阶段把它们**全部删除**，改成查队友自己的历史。

三态（不是二态）
----------------
``CLEARED_BEFORE``        有据可查：他在本场**之前**已经通关过这一（副本 + 难度）。
                          ⇒ 他不是新人，本场不产生导师贡献。
``FIRST_CLEAR_VERIFIED``  有据可查：他在此之前**从未**通关过这一（副本 + 难度）。
                          ⇒ 他是新人。只有在「生涯完成数闭合」成立时才能下这个结论。
``UNVERIFIABLE``          证据不足，**不是**「当作新人」，也不当作「不是新人」：
                          不计入任何一方的贡献，只记进 ``unverifiable`` 计数。

「生涯完成数闭合」到底是什么
----------------------------
活动历史只能翻到有限深度（窗口外的老记录看不到），所以「窗口里没看到他通关过」
**不等于**「他没通关过」。要把它变成可证明的结论，必须能证明
    **他这辈子的全部通关都在我们的窗口里**。
组件 1100 的「XX完成数」career 指标正好给了这个锚点：

    W = 窗口内该副本族（全难度）完成数
    C = 组件 1100 的生涯完成数
    W == C  ⇒  所有通关都被我们看到  ⇒  窗口内没看到 = 真的没有  ⇒  FIRST_CLEAR_VERIFIED
    W <  C  ⇒  窗口外还有通关（翻页不够深 / 页面上限）  ⇒  UNVERIFIABLE
    W >  C  ⇒  两套「完成」定义不一致（我们按 completed==1 计数，把尾王检查点局
                也算进去了，官方指标大概率只算完整通关）  ⇒  UNVERIFIABLE

⚠️ **已知的、不可消除的局限**（写在这里是为了防止后人误用）
------------------------------------------------------------
· career 指标是**副本族级**的（同一副本只有一条、不带难度），所以闭合只能在
  **族级**证明，不能在「标准 / 大师」这一级单独证明。本模块的闭合是
  「族级闭合 + 窗口内按难度分开查」——族闭合保证了「没有漏看」，
  按难度查保证了「漏看的那些也不属于这个难度」。这两步合起来才是有效证明。
· 「完成」的定义无法证明一致：我们数的是 PGCR 的 ``completed == 1``，
  官方指标的定义 Bungie 没公布。一旦两边对不上（W > C），本模块**拒绝闭合**，
  直接回 ``UNVERIFIABLE``。宁可少算，不造假数。
· 组件 1100 里**没有**「XX完成数」指标的副本，无法闭合 ⇒ 该副本恒为
  ``UNVERIFIABLE``。这是保守设计，不是 bug。

为什么要缓存「每个 ref 的最早时间 + 次数」而不是全量条目
--------------------------------------------------------
判定只需要两件事：① 该（副本+难度）的最早通关时刻是否早于本场；② 窗口内的通关
次数（用于闭合）。两者都能压成 ``{ref: [次数, 最早时刻]}``，一个玩家 ~30 个 ref，
几百字节；存全量条目是几千行 × 几十 KB，400 个队友就是几十 MB，没必要。

失败语义
--------
任何拉取失败都记日志并返回 ``ok=False`` ⇒ 该玩家所有判定落 ``UNVERIFIABLE``。
**绝不**把「拉不到历史」当成「没有历史」（那正是旧逻辑造假的入口）。
"""

from __future__ import annotations

import asyncio
import time
from datetime import datetime, timedelta, timezone
from typing import Any

from nonebot.log import logger

from core import activity_evidence, bungie_api, config, sherpa_closure
from core.cache_versions import METRICS_VERSION, PRIOR_VERSION
from core.database import get_cache, get_session, set_cache

# ---------------------------------------------------------------------------
# 三态常量（对外契约，改名前先想清楚下游）
# ---------------------------------------------------------------------------
CLEARED_BEFORE = "CLEARED_BEFORE"
FIRST_CLEAR_VERIFIED = "FIRST_CLEAR_VERIFIED"
UNVERIFIABLE = "UNVERIFIABLE"

# ---------------------------------------------------------------------------
# 常量
# ---------------------------------------------------------------------------
# 缓存结构版本：结构一变就 +1，键里带版本号，旧结构**永远读不到**（只会自然重抓）。
#   v1 → v2（2026-10-13 第三阶段）：
#     · 历史条目**按 instanceId 去重**后再计数（实测同一局会被记在多个角色名下，
#       3000 条里有 35 条重复 ⇒ 旧 W 系统性偏高约 1.2%，足以把 W==C 顶成 W>C）；
#     · ``clears`` 改用修好后的后缀口径（完成数 / 完成次数 / 完成，见 activity_catalog），
#       旧缓存里玻璃拱顶 / 门徒誓约 / 深渊机灵 / 平衡 的生涯完成数一直是**缺的**。
_PRIOR_VERSION = PRIOR_VERSION  # 说明见 core/cache_versions.py

# 队友历史要查哪些模式。
# ⚠️ 突袭必须连 82（地牢码）一起查：Manifest 里「克洛塔的末日: 普通/传说」的
#    directActivityModeType 就是 82（Bungie 数据怪癖，见 activity_catalog.build_catalog）。
#    只查 4 会漏掉它，导致「窗口内没看到」→ 误判首次。
_MODES_OF_KIND: dict[str, tuple[int, ...]] = {"raid": (4, 82), "dungeon": (82,)}

# 单角色翻页上限（0 = 用 bungie_api 默认）。设上限是为了控请求量：
# 翻不满 ⇒ covered=False ⇒ 无法闭合 ⇒ UNVERIFIABLE（安全方向）。
_PRIOR_MAX_PAGES_DEFAULT = 4

_DEFAULT_TTL_DAYS = 7
_DEFAULT_CONCURRENCY = 4

# 失败缓存的短 TTL（第三阶段 §七）。
#   「失败也落缓存」本身是对的：隐私 403 / 404 不会自愈，不缓存就会被每一轮扫描
#   反复打，白吃配额。但**瞬时失败**（429 限流 / 超时 / 5xx / 网络抖动）会自愈，
#   用完整 TTL（默认 7 天）缓存它 = 一次限流把该玩家钉死成 UNVERIFIABLE 一整周。
#   这就是「失败缓存掩蔽」。所以：永久失败用完整 TTL，瞬时失败用短 TTL（默认 10 分钟）。
_DEFAULT_FAIL_TTL_MIN = 10
# 判定为「瞬时」的 HTTP 状态码（其余 4xx 视为永久）
_TRANSIENT_STATUS = frozenset({408, 425, 429})

# ⚠️ 有些**永久**失败会伪装成 5xx / 4xx，必须按 error_code 单独识别（均为实测验到的）：
#   217 UserCannotResolveCentralAccount —— 账号不存在 / 已注销（实测 HTTP 500！）
#    18 InvalidParameters               —— membershipType 与 membershipId 不匹配（HTTP 400）
# 这些不会自愈，必须用完整 TTL 缓存，否则每轮扫描都白打一遍。
_PERMANENT_ERROR_CODES = frozenset({18, 217})

# 理由码（进日志与 reason_hist，便于定位为什么是 UNVERIFIABLE）
_R_NO_PLATFORM = "no_platform"           # roster v2 之前抓的名单没有 membershipType
_R_HISTORY_FAIL = "history_unavailable"  # 角色列表 / 活动历史拉取失败
_R_NO_METRIC = "no_career_metric"        # 该副本族没有「XX完成数」career 指标
_R_NOT_COVERED = "window_not_covered"    # 历史没翻到需要的深度（页面上限 / 截断）
_R_DEFS_MISMATCH = "defs_mismatch"       # W > C：两套「完成」定义对不上
_R_OUTSIDE = "clears_outside_window"     # W < C：窗口外还有通关
# 第三阶段新增：闭合规则未验证 / 活动类别不允许
_R_CLOSURE_UNVALIDATED = sherpa_closure.R_INSUFFICIENT     # 规则未验证 ⇒ 不可闭合
_R_SINGLE_ENCOUNTER = activity_evidence.R_SINGLE_ENCOUNTER
_R_ACTIVITY_UNCERTAIN = activity_evidence.R_VARIANT_UNCERTAIN
_R_NEEDS_EXTRA = activity_evidence.R_NEEDS_EXTRA
# 第六次修订（2026-10-13）：槽位级「历史负面证据」专用
_R_HISTORY_UNTRUSTED = "history_untrusted"        # 历史没翻到该副本发布日 ⇒ 不能证明「之前没有」
_R_SLOT_CLEAR_UNSEEN = "slot_clear_not_in_history"  # 这一场没出现在他自己的历史里

# ---------------------------------------------------------------------------
# 槽位口径标签（进 metric_scope / 审计）
# ---------------------------------------------------------------------------
SCOPE_DIFFICULTY = "difficulty"      # 有难度专项指标：W(该难度) vs C(专项)
SCOPE_STANDARD_ONLY = "standard_only"  # 族指标只覆盖标准 & 本槽位是标准
SCOPE_FAMILY = "family"              # 族级闭合（仅 SUPPORTED 族可用）
SCOPE_SLOT_HISTORY = "slot_history"  # 族锚点不可信 ⇒ 只认槽位历史负面证据


# ---------------------------------------------------------------------------
# 副本「发布日底线」（第六次修订）
# ---------------------------------------------------------------------------
# 为什么需要它
# ------------
# 槽位级负面证据的结论是「他在这一场之前从未通关过这一（副本+难度）」。
# 这个结论**只在下面成立时**才成立：
#     历史翻到了「该副本还不存在的那一天」⇒ 他不可能有更早的这一副本通关。
# 引入它，是因为「翻到我们最早遇��他的那一天」**不够**：
# 玩家在 2026 年第一次跟我们打，我们的历史只翻到 2026 —— 他 2022 年的大师通关
# 全在未观测的空洞里，会被误判成「首次」。
#
# ⚠️ 取值必须是 **≤ 真实发布日**（宁早勿晚）：登记得比真实发布日**晚** ⇒
#    空洞里可能藏着真实通关 ⇒ 证据失效（把老手判成新人）。
# ⚠️ 没登记（或将来新增）的副本一律用 ``_DEFAULT_RELEASE_FLOOR = "2020-01-01"``：
#    目录里除本表登记的遗产副本外，全部是 2020 年之后的活动 ⇒ 这个默认值安全
#    （更严格，只是更难满足）。
_FAMILY_RELEASE_FLOOR: dict[str, str] = {
    # ---- 突袭 ----
    "永恒沙漠（史诗）": "2025-07-01",
    "永恒沙漠": "2025-07-01",
    "救赎的边缘": "2024-06-01",
    "克洛塔的末日": "2022-05-01",     # Crota's End 回归 D2：2022-05-24
    "梦魇根源": "2023-03-01",
    "国王的陨落": "2022-08-01",       # King's Fall 回归 D2：2022-08-26
    "门徒誓约": "2022-03-05",
    "玻璃拱顶": "2021-05-23",
    "深岩墓室": "2020-11-21",
    "救赎花园": "2019-10-01",
    "忧愁王冠": "2019-06-01",
    "往日之苦": "2018-12-01",         # Scourge of the Past 2019-01（保守取 2018-12）
    "最后一愿": "2018-09-01",
    "利维坦，星之塔": "2017-12-01",
    "世界吞噬者，利维坦": "2017-10-01",
    "利维坦": "2017-09-01",
    "众神殿": "2024-01-01",           # 单遭遇族，本来就不会走到这里
    # ---- 地牢 ----
    "平衡": "2025-12-01",
    "分离教义": "2025-02-01",
    "晚星之主": "2024-07-01",
    "战争领主的废墟": "2023-12-01",
    "深渊机灵": "2023-08-01",
    "守望者尖塔": "2022-12-01",
    "贪婪之握": "2021-06-01",         # 保守（真实 2021-08）
    "二象性": "2020-12-01",
    "预言": "2020-06-01",
    "异端深渊": "2019-12-10",
    "破碎王座": "2018-09-01",
}
_DEFAULT_RELEASE_FLOOR = "2020-01-01"

# Bungie 历史留存的**安全线**（实测）：老账号的历史普遍只到 2019-10 前后
# （跨存档迁移期），更早的条目 Bungie 自己也拿不出来。
# ⇒ 只有当「翻到底」的那一天**晚于**这条线时，才能确定不是留存截断导致的
#   「看起来到底了」。早于这条线的一律按「不知道后面有没有」处理（安全方向）。
_RETENTION_SAFE_DATE = "2020-01-01"


def release_floor(base_name: str) -> str:
    """该副本族的「发布日底线」：历史翻到这一天之前 ⇒ 该副本不可能有更早通关。"""
    return _FAMILY_RELEASE_FLOOR.get(base_name) or _DEFAULT_RELEASE_FLOOR


def history_trusted(oldest: str, reached_end: bool, base_name: str) -> bool:
    """这份历史能不能证明「他在 observed 之前没有更早的这一副本通关」。

    两条路，任一成立即可（且都是**保守**的）：
      · **翻到发布日之前**（``oldest <= 发布日底线``）⇒ 该副本当时还不存在，
        空洞里不可能有它的通关；
      · **翻到历史真正的底**（``reached_end``）且这个底晚于 Bungie 留存安全线
        ⇒ 这份历史就是他的全部，压根不存在空洞。
        （早于安全线的不算：那种「到底」很可能是 Bungie 的留存截断，不是真的底。）
    """
    day = (oldest or "")[:10]
    if not day:
        return False
    if day <= release_floor(base_name):
        return True
    return bool(reached_end) and day > _RETENTION_SAFE_DATE


# ---------------------------------------------------------------------------
# 配置
# ---------------------------------------------------------------------------
def _enabled() -> bool:
    """总开关；关掉后所有判定退化为 UNVERIFIABLE（等于旧逻辑不生效，但也不造假）。"""
    return config.setting_bool("SHERPA_VERIFY_ENABLED", True)


def _ttl_seconds() -> int:
    return max(1, config.setting_int("SHERPA_PRIOR_TTL_DAYS", _DEFAULT_TTL_DAYS)) * 86400


def _fail_ttl_seconds() -> int:
    """瞬时失败用的短 TTL（秒）。"""
    return max(1, config.setting_int("SHERPA_PRIOR_FAIL_TTL_MIN", _DEFAULT_FAIL_TTL_MIN)) * 60


def _is_transient_failure(exc: BaseException) -> bool:
    """这次失败是「瞬时」（值得很快重试）还是「永久」（不会自愈）。

    只用**实测存在**的字段判断，不猜：
      · BungieError.error_code ∈ {18, 217} ⇒ 永久（会伪装成 400/500，必须按码识别）；
      · BungieError.error_code == 限流码 ⇒ 瞬时；
      · BungieError.status ∈ {408,425,429} 或 ≥ 500 ⇒ 瞬时；
      · BungieError.status 为其它 4xx（401/403/404…）⇒ 永久（隐私受限 / 档案不存在）；
      · 其它异常（超时 / 连接错误等）⇒ 瞬时。
    未知一律按**瞬时**处理：宁可很快重试，也不要把玩家钉死成长期 UNVERIFIABLE。
    """
    status = getattr(exc, "status", None)
    code = getattr(exc, "error_code", None)
    if code is not None and code in _PERMANENT_ERROR_CODES:
        return False
    if code is not None and code == getattr(bungie_api, "_EC_THROTTLE", 36):
        return True
    if isinstance(status, int):
        if status in _TRANSIENT_STATUS or status >= 500:
            return True
        if 400 <= status < 500:
            return False
    return True


def _max_pages() -> int:
    return max(1, config.setting_int("SHERPA_PRIOR_MAX_PAGES", _PRIOR_MAX_PAGES_DEFAULT))


def _concurrency() -> int:
    return max(1, config.setting_int("SHERPA_PRIOR_CONCURRENCY", _DEFAULT_CONCURRENCY))


def _prior_key(membership_type: int, membership_id: str, kind: str) -> str:
    return f"sherpa:prior:v{_PRIOR_VERSION}:{membership_type}:{membership_id}:{kind}"


# ---------------------------------------------------------------------------
# 缓存读写
# ---------------------------------------------------------------------------
def _is_fresh(ts: str, now: datetime) -> bool:
    try:
        stamp = datetime.fromisoformat(str(ts))
    except (TypeError, ValueError):
        return False
    if stamp.tzinfo is None:
        stamp = stamp.replace(tzinfo=timezone.utc)
    return now - stamp < timedelta(seconds=_ttl_seconds())


async def _read_prior(membership_type: int, membership_id: str, kind: str) -> dict[str, Any] | None:
    try:
        async with get_session() as session:
            row = await get_cache(session, _prior_key(membership_type, membership_id, kind))
    except Exception as exc:  # noqa: BLE001
        logger.warning(f"[sherpa_verify] 历史缓存读取失败 | mid={membership_id} | {exc}")
        return None
    if isinstance(row, dict) and row.get("v") == _PRIOR_VERSION:
        return row
    return None


async def _write_prior(
    membership_type: int, membership_id: str, kind: str, payload: dict[str, Any],
    ttl_seconds: int | None = None,
) -> None:
    try:
        async with get_session() as session:
            await set_cache(
                session, _prior_key(membership_type, membership_id, kind),
                payload, ttl_seconds=_ttl_seconds() if ttl_seconds is None else ttl_seconds,
            )
    except Exception as exc:  # noqa: BLE001
        logger.warning(f"[sherpa_verify] 历史缓存写入失败 | mid={membership_id} | {exc}")


# ---------------------------------------------------------------------------
# 生涯完成数（组件 1100「XX完成数」）
# ---------------------------------------------------------------------------
async def _career_clear_counts(membership_type: int, membership_id: str) -> dict[str, int] | None:
    """取该玩家 {副本 base_name: 生涯完成数}；取不到返回 None。

    复用 activity_catalog.extract_clear_counts 的清洗规则（排除无瑕/单人/指导/巅峰等
    变体、只认「XX完成数」后缀），保持与卡片上「完成数」列**同一口径**——
    两处口径不一致的话闭合就是在跟自己比，毫无意义。
    """
    data = await _career_metrics(membership_type, membership_id)
    return None if data is None else (data.get("family") or {})


# ---------------------------------------------------------------------------
# 生涯完成数（族级 + 按难度）——第三阶段 P2
# ---------------------------------------------------------------------------
# ⚠️ 刻意**不放进 prior payload**：一旦放进去就要升 _PRIOR_VERSION，
#    会让上千份已经抓好的队友历史缓存**全部失效、重打一遍 API**。
#    用独立缓存键，与 prior 版本互不影响。
#
# ⚠️ 2026-10-13 第三阶段 P4：**1 → 2**。P4 把难度规范名从
#    标准/传说/大师/巅峰 收敛为 标准/大师（巅峰 → 大师），本 payload 里的
#    ``difficulty`` 字典键是 ``"<族>|<规范难度>"`` —— 旧缓存里是 ``<族>|巅峰``，
#    新版代码查的是 ``<族>|大师``，**对不上会让难度闭合静默失效**（退回族级口径，
#    把 标准+大师 的 W 去比 只覆盖标准的 C ⇒ 凭空造出 W > C）。
#    升版本 ⇒ 旧缓存按「未命中」处理、重新拉一次，**不会被误读**。
#    （prior 缓存与本版本无关：refs 只存 hash→场次，不存规范难度。）
_METRICS_VERSION = METRICS_VERSION  # 说明见 core/cache_versions.py
_DEFAULT_METRICS_TTL_DAYS = 7


def _metrics_key(membership_type: int, membership_id: str) -> str:
    return f"sherpa:metrics:v{_METRICS_VERSION}:{membership_type}:{membership_id}"


async def _career_metrics(membership_type: int, membership_id: str) -> dict[str, Any] | None:
    """取该玩家的生涯完成数，**族级与按难度各一份**。

    Returns:
        {"family": {base: n}, "difficulty": {"base|canon": n}}；取不到返回 None。
    """
    try:
        async with get_session() as session:
            row = await get_cache(session, _metrics_key(membership_type, membership_id))
    except Exception as exc:  # noqa: BLE001
        logger.warning(f"[sherpa_verify] 完成数缓存读取失败 | mid={membership_id} | {exc}")
        row = None
    if isinstance(row, dict) and row.get("v") == _METRICS_VERSION:
        return row

    try:
        from core import activity_catalog, manifest_db
    except Exception as exc:  # noqa: BLE001
        logger.warning(f"[sherpa_verify] 依赖导入失败 | {exc}")
        return None
    try:
        metrics = await bungie_api.get_metrics(membership_type, membership_id)
        defs = await manifest_db.list_metric_definitions()
    except Exception as exc:  # noqa: BLE001
        logger.warning(
            f"[sherpa_verify] 生涯完成数拉取失败 | mid={membership_id} | "
            f"{type(exc).__name__}: {exc}"
        )
        return None
    if not metrics:
        return None
    try:
        base_names = await _all_base_names(activity_catalog)
        family = activity_catalog.extract_clear_counts(metrics, defs, base_names)
        diff = activity_catalog.extract_difficulty_clear_counts(metrics, defs, base_names)
    except Exception as exc:  # noqa: BLE001
        logger.warning(f"[sherpa_verify] 生涯完成数解析失败 | mid={membership_id} | {exc}")
        return None

    payload = {
        "v": _METRICS_VERSION,
        "ts": datetime.now(timezone.utc).isoformat(),
        "family": family,
        "difficulty": {f"{b}|{c}": n for (b, c), n in diff.items()},
    }
    try:
        async with get_session() as session:
            await set_cache(
                session, _metrics_key(membership_type, membership_id), payload,
                ttl_seconds=max(1, config.setting_int(
                    "SHERPA_METRICS_TTL_DAYS", _DEFAULT_METRICS_TTL_DAYS)) * 86400,
            )
    except Exception as exc:  # noqa: BLE001
        logger.warning(f"[sherpa_verify] 完成数缓存写入失败 | mid={membership_id} | {exc}")
    return payload


def closure_scope(
    base: str,
    canon: str,
    window_family_clears: int,
    window_slot_clears: int,
    family_clears: dict[str, int],
    difficulty_clears: dict[str, int],
    standard_only: bool,
    rule_status: str = "",
) -> tuple[int, int | None]:
    """返回用于闭合比较的 ``(W, C)``，**保证二者口径一致**（第三阶段 P2）。

    为什么需要它：闭合推理是「W 与 C 计的是同一批活动 ⇒ W==C ⇒ 通关全在窗口里」。
    如果 C 只覆盖标准难度、而 W 把标准+巅峰都加了，必然得出假的 ``W > C``。

    规则（逐条有实测依据，不猜）：
      · 该 (副本,难度) 有**难度专项指标** ⇒ 用 W(该难度) 对 C(专项)；
      · 该族族级指标被登记为**只覆盖标准**（由审计按真实数据判定）且本槽位是标准
        ⇒ 用 W(标准) 对 C(族级)；
      · 该族的族级闭合规则是 ``SUPPORTED`` ⇒ 用 W(全族) 对 C(族级)（族级闭合）；
      · 其余 ⇒ **族级指标不是本槽位的可信锚点**，返回 ``(W(该难度), None)``
        ⇒ 由 :func:`judge` 走「槽位历史负面证据」（见下方第六次修订的说明）。

    ⚠️ 2026-10-13 六次修订（用户报的 bug）：最后一支原先是「其余 ⇒ W(全族) 对
    C(族级)」，也就是**用整族（标准+大师）的 W 去判某一个难度**。实测后果：
      · 甲的 61 场「玻璃拱顶 标准」在窗口外 ⇒ W(族)=32 < C(族)=93 ⇒
        他的**大师**槽位被判 ``clears_outside_window`` ⇒ 不可判定；
        可他的大师通关**全在窗口内且没有更早的** —— 该给的导师贡献被吞掉了。
      · 对称地：大师通关在窗口外 ⇒ 把**标准**槽位一起拖成不可判定。
    这两支都是「看标准难度有没有通过」在决定大师难度的结论，与用户口径相反
    （大师导师 = 该玩家**第一次通过大师难度**）。族级闭合只在 ``SUPPORTED`` 族
    （审计证明两难度都计、且从未出现 W>C）上成立，其余族一律降级到槽位级证据。
    """
    hit = difficulty_clears.get(f"{base}|{canon}")
    if hit is not None:
        return window_slot_clears, hit
    if standard_only and canon == "标准":
        return window_slot_clears, family_clears.get(base)
    if rule_status == sherpa_closure.SUPPORTED and not standard_only:
        return window_family_clears, family_clears.get(base)
    # ⚠️ ``standard_only`` 族的**大师**槽位也不走族级闭合：该族指标只覆盖标准，
    #    拿它去比「标准+大师」的 W 必然 W > C ⇒ 只会白白触发 defs_mismatch。
    return window_slot_clears, None


async def _all_base_names(activity_catalog: Any) -> set[str]:
    """两个 kind 的全部 base_name（生涯指标不区分 kind，必须合并着匹配）。"""
    names: set[str] = set()
    for kind in ("raid", "dungeon"):
        try:
            for row in await activity_catalog.build_catalog(kind):
                names.add(row["base_name"])
        except Exception as exc:  # noqa: BLE001
            logger.warning(f"[sherpa_verify] 目录构建失败 | kind={kind} | {exc}")
    return names


# ---------------------------------------------------------------------------
# 队友历史抓取（带缓存 / 限速 / 失败降级）
# ---------------------------------------------------------------------------
def _empty_payload(reason: str) -> dict[str, Any]:
    return {
        "v": _PRIOR_VERSION, "ts": "", "refs": {}, "oldest": "",
        "covered": False, "ok": False, "clears": {}, "reason": reason,
    }


def accumulate_history(
    entries: Any,
    refs: dict[int, list[Any]],
    seen_iids: set[str],
) -> str:
    """把一批活动历史条目累加进 ``refs``，返回本批「最早日期」（YYYY-MM-DD）。

    纯函数（可单测）。规则：

    · 只认 ``completed == 1``（未完成 / 失败离场不算通关）；
    · ref 取 ``activityDetails.directorActivityHash``（实测与 ``referenceId`` 恒等，
      0/250 条不一致）；
    · **按 ``instanceId`` 去重**：同一局会被 Bungie 记在多个角色名下（实测 3000 条
      里 35 条重复），kind=raid 还要连查 mode=4 与 82 两遍 —— 不去重就把同一局数两次，
      W 会系统性偏高，足以把本该相等的 W == C 顶成 W > C；
    · 没有任何 instanceId 的条目照常计数（无法去重时宁可计数，也不丢数据）。
    """
    oldest = ""
    for entry in entries or ():
        vals = entry.get("values") or {}
        completed = ((vals.get("completed") or {}).get("basic") or {}).get("value")
        if completed != 1:
            continue  # 未完成 / 失败离场：不算通关
        details = entry.get("activityDetails") or {}
        ref = details.get("directorActivityHash")
        period = str(entry.get("period") or "")
        if ref is None or not period:
            continue
        iid = str(details.get("instanceId") or "")
        if iid:
            if iid in seen_iids:
                continue  # 同一局被记在多个角色名下 ⇒ 只数一次
            seen_iids.add(iid)
        u = int(ref) & 0xFFFFFFFF
        slot = refs.setdefault(u, [0, period])
        slot[0] += 1
        if period < slot[1]:
            slot[1] = period
        day = period[:10]
        if not oldest or day < oldest:
            oldest = day
    return oldest


async def _fetch_prior(
    membership_type: int,
    membership_id: str,
    kind: str,
    need_before: str,
    access_token: str = "",
    floor: str = "",
) -> dict[str, Any]:
    """抓（或命中缓存）该玩家的历史索引。

    Args:
        floor: 第六次修订新增的**深翻底线**（``YYYY-MM-DD``，通常是副本发布日）。
               给了就翻到 ``min(need_before, floor)``，并且**单独一个缓存键**
               （``...:<kind>:deep:<floor>``）。
               ⚠️ 为什么单独开键而不是把浅的那份翻深：浅的那份是按「我们最早遇到
               他的那一天」翻的，是**生涯指标闭合**那套判定的既有输入；把它翻深会
               让 W 变大，可能把原本 W == C 的玩家顶成 W > C（闭合被破坏）。
               槽位历史负面证据要的是「翻到副本发布日之前」，两者目的不同 ⇒ 分开存、
               分开用，旧口径一个字节都不动。

    Returns:
        {
          "v": 版本, "ts": ISO 时间,
          "refs":   {ref(int, 已转 str): [次数, 最早时刻 ISO]},
          "oldest": 覆盖到的最早日期 "YYYY-MM-DD",
          "covered": 是否翻到了 need_before 之前（不够深 ⇒ 无法闭合）,
          "ok":     抓取是否成功（False ⇒ 一律 UNVERIFIABLE）,
          "clears": {base_name: 生涯完成数},
          "reason": 失败理由码,
        }
    """
    now = datetime.now(timezone.utc)
    stop = min(need_before, floor) if floor else need_before
    cache_kind = f"{kind}:deep:{floor}" if floor else kind
    cached = await _read_prior(membership_type, membership_id, cache_kind)
    if cached is not None and _is_fresh(cached.get("ts") or "", now):
        # 「够深」判定 —— 这一趟到底看过多深，用**原始条目**的最早日期
        #    `walk_oldest`（不看 completed）：
        #     ① `oldest <= stop`（最早**已完成**通关已覆盖到需要的深度）；
        #     ② `walk_oldest <= stop`（这一页已经出现早于 stop 的条目 ⇒ stop 之前
        #         的全都看过了，未完成的条目不算通关，再深也不会改变结论）；
        #     ③ 历史**自然到底**（每个流都翻到短页）—— 他的历史就这么多。
        #    ⚠️ 只用 ① 的实测后果：最后一页常是整页未完成旧条目 ⇒ oldest 永远晚于
        #       stop ⇒ **每一轮全量扫描都把历史重拉一遍**（实测全缓存命中时仍在发
        #       1.1 万个分页请求，NAS 首查被拖到几分钟；用户 2026-10-13 报障）。
        #    ⚠️ 只决定「要不要重拉」；`covered` 仍按 ① 逐次重算，判定语义不变。
        oldest_c = (cached.get("oldest") or "9999")
        walk_c = (cached.get("walk_oldest") or "9999")
        deep_enough = oldest_c <= stop or walk_c <= stop or (
            bool(cached.get("ok")) and bool(cached.get("reached_end"))
        )
        if deep_enough:
            # ⚠️ covered 必须**按本次需要的深度重算**，不能信缓存里存的那个：
            # 翻页深度是按玩家定制的（见 verify_slots），同一个玩家在不同轮次里
            # 需要的深度可能不同，缓存里存的是上一轮深度下的结论。
            cached["covered"] = bool(cached.get("oldest")) and (
                cached["oldest"] <= stop
            )
            cached["_from_cache"] = True
            return cached
        # 深度不够：下面重抓（stop_before 用更深的 need_before）

    refs: dict[int, list[Any]] = {}
    oldest = ""
    walk_oldest = ""
    ok = True
    reason = ""
    transient = False  # 失败是否「瞬时」（决定失败缓存的 TTL）
    reqs = 1  # 角色列表（components=200）
    # 是否翻到了历史**真正的底**（每个角色×模式流的最后一页都是短页）。
    # 与「够深了」是两回事：到底 ⇒ 这份历史就是他的全部。
    reached_end = True
    # ★ 跨角色 / 跨模式去重用的实例集合（2026-10-13 实测发现）：
    #   同一局活动会被 Bungie 记在**多个角色**名下（实测 3000 条历史里 35 条重复），
    #   而 kind=raid 要连查 mode=4 与 82 两遍 ⇒ 不去重就会把同一局数两次，
    #   使 W 系统性偏高（实测约 1.2%），足以把本该相等的 W==C 顶成 W>C（拒绝闭合）。
    seen_iids: set[str] = set()
    try:
        char_ids = await bungie_api.get_character_ids(
            membership_type, membership_id, access_token
        )
    except Exception as exc:  # noqa: BLE001
        logger.warning(
            f"[sherpa_verify] 角色列表拉取失败 | mt={membership_type} mid={membership_id} | "
            f"{type(exc).__name__}: {exc}"
        )
        char_ids = []
        ok = False
        transient = _is_transient_failure(exc)
        reason = _R_HISTORY_FAIL
    if not char_ids and ok:
        ok = False
        reason = _R_HISTORY_FAIL

    if ok:
        for mode in _MODES_OF_KIND.get(kind, ()):
            end_flag: dict[str, Any] = {}
            try:
                raw = await bungie_api.get_activity_history(
                    membership_type, membership_id, char_ids, access_token,
                    mode=mode, max_pages=_max_pages(), stop_before=stop,
                    natural_end_out=end_flag,
                )
                reached_end = reached_end and bool(end_flag.get("reached_end"))
            except Exception as exc:  # noqa: BLE001
                logger.warning(
                    f"[sherpa_verify] 活动历史拉取失败 | mid={membership_id} mode={mode} | "
                    f"{type(exc).__name__}: {exc}"
                )
                ok = False
                transient = _is_transient_failure(exc)
                reason = _R_HISTORY_FAIL
                break
            # 请求量估算：每角色独立翻页，按 250 条/页折算（只用于日志与容量评估）
            per_char = max(1, len(raw) // 250 // max(len(char_ids), 1) + 1)
            reqs += per_char * max(len(char_ids), 1)
            batch_oldest = accumulate_history(raw or (), refs, seen_iids)
            if batch_oldest and (not oldest or batch_oldest < oldest):
                oldest = batch_oldest
            # ★ 原始条目的最早日期（**不要求 completed**）—— 「这一趟到底看过多深」
            #   必须用它做缓存命中判据，不能用 `oldest`（只数已完成）：
            #   最后一页常常是整页的未完成 / 失败旧条目 ⇒ `oldest` 永远晚于 stop_before
            #   ⇒ 缓存每轮都被判成「不够深」而**全量重拉**（2026-10-13 实测：全缓存
            #   命中时仍在发 1.1 万个分页请求，NAS 上就是这样把首查拖到几分钟的）。
            #   条目按新→旧返回，翻到某页出现早于 stop_before 的条目时就说明
            #   「stop_before 之前的都看过了」⇒ 再深也不会改变结论。
            for entry in raw or ():
                day = str((entry or {}).get("period") or "")[:10]
                if day and (not walk_oldest or day < walk_oldest):
                    walk_oldest = day

    clears = await _career_clear_counts(membership_type, membership_id) if ok else None
    payload: dict[str, Any] = {
        "v": _PRIOR_VERSION,
        "ts": now.isoformat(),
        "refs": {str(k): v for k, v in refs.items()},
        "oldest": oldest,
        # 「翻到了需要的深度」= 拿到的最早日期不晚于 stop（= need_before 或深翻底线）。
        # need_before 是我们最早一场候选的时间，比它更早的通关才算「之前」，
        # 所以覆盖到它就够了 —— 再深的历史对本判定毫无价值（还能省一大半请求）。
        "covered": bool(oldest) and oldest <= stop,
        # ★ 原始条目的最早日期（不看 completed）—— 仅供「缓存够不够深」判据用，
        #   **不参与任何判定**（判定一律用 oldest / covered，语义不变）。
        "walk_oldest": walk_oldest,
        "floor": floor,
        "reached_end": bool(reached_end) and bool(oldest),
        "ok": ok,
        "clears": clears or {},
        "reason": reason,
        "transient": transient,
        "reqs": reqs + (1 if ok else 0),  # +1 = 组件 1100
    }
    # 失败也落缓存：隐私受限 / 404 的档案不会自愈，不缓存就会被每一轮扫描反复打，
    # 白白吃掉 API 配额（失败 ⇒ UNVERIFIABLE，本来就是保守方向，缓存它没有风险）。
    # ⚠️ 但**瞬时失败**必须用短 TTL：否则一次 429 / 超时会被当成长期结论缓存住，
    #    该玩家在 TTL 内永远判不出结果（失败缓存掩蔽）。
    fail_ttl = _fail_ttl_seconds() if (not ok and transient) else None
    await _write_prior(
        membership_type, membership_id, cache_kind, payload, ttl_seconds=fail_ttl
    )
    return payload


# ---------------------------------------------------------------------------
# 判定（纯函数，可单测）
# ---------------------------------------------------------------------------
def judge(
    earliest_before: str,
    prior_period: str | None,
    window_family_clears: int,
    career_clears: int | None,
    covered: bool,
    ok: bool,
    closure_blocked: bool = False,
    closure_reason: str = "",
    activity_class: str = activity_evidence.FULL_CLEAR_CAPABLE,
    *,
    slot_scope: str = SCOPE_FAMILY,
    history_trusted: bool = True,
) -> tuple[str, str]:
    """单个（玩家, 副本, 难度）的判定。参数全部是「已经取好」的事实。

    Args:
        earliest_before:   我们观察到的、该玩家在这一（副本,难度）下的最早一场时刻
                           （要判断的就是「这场是不是他的首次」）。
        prior_period:      他在这之前是否通关过；有值则是那次通关的时刻。
        window_family_clears: 窗口内该副本族（全难度）的完成次数 W（口径已由
                           :func:`closure_scope` 选好，与 C 一致）。
        career_clears:     生涯完成数 C；None = 本槽位**没有可用锚点**。
        covered:           历史是否翻到了足够深度。
        ok:                历史是否抓取成功。
        closure_blocked:   **族级**是否禁止闭合（由
                           :func:`core.sherpa_closure.family_closure_block` 判定）。
                           只有「没有锚点 / 活动不是完整副本 / 注册表缺失」为 True；
                           ``defs_mismatch``、证据不足都是 False ⇒ 落到下面用
                           **该玩家自己的** W / C 逐槽位定夺。
                           默认 False 只服务于「直接调用 judge 的单测」。
        closure_reason:    族级封禁时的理由码。
        activity_class:    活动完成证据类别（见 :mod:`core.activity_evidence`）。
                           非 ``full_clear_capable`` ⇒ 一律 UNVERIFIABLE。
        slot_scope:        本槽位用的证据口径（见 :func:`closure_scope`）。
        history_trusted:   历史是否翻到了**该副本发布日之前**。False ⇒ 未观测的
                           空洞里可能藏着真实通关 ⇒ 槽位负面证据不可用。

    两条互相独立的「首次」证据
    --------------------------
    A. **生涯指标闭合**：W == C ⇒ 他的通关全在我们已见范围内 ⇒ 已见范围内这一
       难度没有更早的 ⇒ 这就是首次（需要 C 是可信锚点）。
    B. **槽位历史负面证据**（第六次修订）：
       ① 历史翻到了该副本发布日之前（``history_trusted``）⇒ 该副本不可能有
          更早的通关藏在空洞里；
       ② 他自己的历史里，这一（副本+难度）的最早一场**就是**我们观察到的这一场
          （``prior_period`` 不早于它，且这一场确实出现在他的历史里）；
       ⇒ 这就是他第一次通过这一（副本+难度）。**完全不依赖生涯指标**。
       这就是用户口径：大师导师 = 该玩家**第一次通过大师难度**；标准难度通没
       通过不参与判定（族级 W 把两个难度混在一起，正是旧版算错的根源）。

    ⚠️ 顺序即语义：先看「有没有数据」，再看「这个活动能不能被确认完成」，
       然后才是「更早通关」这条直接证据，最后才是依赖闭合的推断。
    """
    if not ok:
        return UNVERIFIABLE, _R_HISTORY_FAIL
    if activity_class != activity_evidence.FULL_CLEAR_CAPABLE:
        # 单遭遇 / 变体语义不确定 / 需额外数据源：completed==1 不能证明完整副本完成。
        return UNVERIFIABLE, activity_evidence.reason_of_class(activity_class)
    if prior_period and prior_period < earliest_before:
        # 直接证据：他在更早的时刻通关过同一（副本 + 难度）——不需要闭合也能定。
        return CLEARED_BEFORE, ""
    if closure_blocked:
        # ★ 族级封禁（只有无指标 / 单遭遇 / 注册表缺失三类会走到这里）。
        #   ⚠️ defs_mismatch / 证据不足**不再**在族级封禁 —— 它们降级到下面
        #   用该玩家自己的 W / C 逐槽位判定（2026-10-13 三次修订）。
        return UNVERIFIABLE, closure_reason or _R_CLOSURE_UNVALIDATED
    if not covered:
        return UNVERIFIABLE, _R_NOT_COVERED
    # ① 生涯指标闭合（有锚点才算；None = 本槽位没有可用锚点，见 SCOPE_SLOT_HISTORY）
    if career_clears is not None:
        if window_family_clears == career_clears:
            # W == C：他的全部通关都在已见范围里，而这一难度没有更早的 ⇒ 这就是首次。
            return FIRST_CLEAR_VERIFIED, ""
        mismatch = _R_DEFS_MISMATCH if window_family_clears > career_clears else _R_OUTSIDE
    else:
        mismatch = _R_NO_METRIC
    # ② 槽位历史负面证据（不依赖生涯指标，见 docstring 的「两条互相独立的首次证据」）
    #    这一场必须**确实出现在他自己的历史里**才算数：prior_period 为空 = 他的历史
    #    里压根没有这一（副本+难度）的通关记录 ⇒ 连「他真的通关了」都无从证明。
    proven = bool(prior_period) and prior_period <= earliest_before
    if slot_scope == SCOPE_SLOT_HISTORY:
        # 族级锚点不可信（defs_mismatch / 证据不足 / 无指标）⇒ 只认槽位证据。
        if not history_trusted:
            return UNVERIFIABLE, _R_HISTORY_UNTRUSTED
        if not proven:
            return UNVERIFIABLE, _R_SLOT_CLEAR_UNSEEN
        return FIRST_CLEAR_VERIFIED, ""
    # 其余口径：锚点在该玩家身上不成立（W ≠ C），但槽位证据若成立仍可闭合。
    if history_trusted and proven:
        return FIRST_CLEAR_VERIFIED, ""
    return UNVERIFIABLE, mismatch


# ---------------------------------------------------------------------------
# 批量核验入口
# ---------------------------------------------------------------------------
async def verify_slots(
    slots: dict[tuple[str, str, str], list[str]],
    mt_by_mid: dict[str, int],
    kind: str,
    hash_index: dict[int, tuple[str, str]],
    access_token: str = "",
    window_start: str = "",
    audit: list[dict[str, Any]] | None = None,
    variant_index: dict[int, str] | None = None,
) -> tuple[dict[tuple[str, str, str], tuple[str, str]], dict[str, Any]]:
    """对一批（玩家, 副本, 难度）做三态判定。

    ⚠️ 2026-10-13 性能修订（用户报障「导师拉取太慢，几分钟不给图」）：
       分成**两趟**，深翻历史按需拉取：
         第一趟  浅历史（stop=该玩家最早一场）+ 完成数 ⇒ 先判一遍；
         第二趟  只给「浅历史证明不了」的玩家翻到副本发布日之前 ⇒ 重判。
       跳过判据（见 `_judge_slot` 的 ⑥）**只保留可证明不改变结论的分支**：
       自然到底 / 非完整副本 / 拉取失败 / 浅证据已判 CLEARED_BEFORE。
       ⚠️ 2026-10-13 A/B 实证：不能拿「浅 oldest ≤ 发布日底线」当跳过理由 ——
       `oldest` 跨 mode 取最小，地牢流自然到底会掩盖突袭流的洞（详见 ⑥ 的注释），
       实测把一个老手误判成新人（raid 首通 147→148）。
       另：「全缓存命中仍在发 1.1 万个分页请求」的泄漏由 `walk_oldest` 判据堵掉
       （原始条目最早日期也纳入「够深」判定，verdict 零影响，已 A/B 逐位验证）。

    Args:
        slots: (mid, base, canon) -> 升序的时刻列表（该玩家在我们数据集里
               通过完整参与校验的那些场次；列表首项就是要判定的「最早一场」）。
        mt_by_mid: mid -> membershipType（roster v2 才有；缺失 ⇒ no_platform）。
        kind: "raid" / "dungeon"。
        hash_index: ref -> (base_name, canon)。
        window_start: 我们最早一场候选的日期 "YYYY-MM-DD"，用于限制翻页深度。
        audit: 可选的逐槽位对账收集器（**只在审计运行时传入**，生产卡片路径传 None）。
               传入后每个槽位会追加一条可审计记录（见 :func:`build_audit_record`）。
        variant_index: 第六次修订新增：``ref -> base_name``，内容是该副本**更高难度
               同义变体**（竞赛 / 挑战 / 专家）的 hash。只用于**大师槽位**的 prior
               扫描（找「更早的同难度通关」），不进任何 W 统计。

    Returns:
        ({(mid, base, canon): (状态, 理由码)}, 统计)
    """
    stats: dict[str, Any] = {
        "players": 0, "cached": 0, "fetched": 0, "failed": 0,
        "no_platform": 0, "requests": 0, "elapsed_ms": 0,
        "closure_blocked": 0, "activity_blocked": 0,
        "slot_evidence": 0, "slot_untrusted": 0, "deep_fetched": 0,
    }
    verdicts: dict[tuple[str, str, str], tuple[str, str]] = {}
    if not slots:
        return verdicts, stats

    if not _enabled():
        for key in slots:
            verdicts[key] = (UNVERIFIABLE, "verify_disabled")
        stats["no_platform"] = len(slots)
        return verdicts, stats

    # ref → (base, canon) / base → refs，用于把玩家的历史条目归到「副本 + 难度」
    # ★ 第三阶段 P3/P4：**族级 W 只统计「难度确定」的槽位**。
    #   P4 起 `activity_catalog.build_catalog` 已把非难度后缀（专家 / 探索者 /
    #   探索者（匹配）/ 永恒 / 最后通牒）整条排除，所以目录里本就不会有这些槽位；
    #   这里保留 `difficulty_certain` 过滤作为**第二道闸门**（任何绕过目录直接
    #   构造的槽位，canon 不在 标准/大师 里就不进族级 W）。
    #   理由（实测）：族级生涯完成数指标**不统计**这些非难度变体，把它们算进
    #   族级 W 会让该族的 W 恒大于 C ⇒ 闭合被误判成 defs_mismatch
    #   （深渊机灵 gt=37 / 守望者尖塔 gt=45 / 预言 gt=34）。
    refs_by_slot: dict[tuple[str, str], set[int]] = {}
    refs_by_base: dict[str, set[int]] = {}
    for ref, slot in hash_index.items():
        u = int(ref) & 0xFFFFFFFF
        refs_by_slot.setdefault(slot, set()).add(u)
        if activity_evidence.difficulty_certain(slot[1]):
            refs_by_base.setdefault(slot[0], set()).add(u)

    # 第六次修订：**大师槽位**的 prior 扫描要把「更高难度同义变体」一起看。
    # 理由（实测）：「玻璃拱顶：挑战模式」是 VoG 首发期**大师档**的活动名
    # （42 场全部集中在 2021-05-23、light=1300），而它在目录里不占行；
    # 「国王的陨落: 专家」是 DayOne contest（55 人、2022-08-27 单日）。
    # 只扫「大师」行的 hash 会漏掉这些真实的高难度通关 ⇒ 把老手判成新人。
    variant_refs_by_base: dict[str, set[int]] = {}
    for ref, base_name in (variant_index or {}).items():
        variant_refs_by_base.setdefault(str(base_name), set()).add(int(ref) & 0xFFFFFFFF)

    def _prior_refs(base: str, canon: str) -> set[int]:
        """该槽位 prior 扫描要看的 hash：大师档**额外**带上更高难度同义变体。"""
        out = set(refs_by_slot.get((base, canon)) or ())
        if canon == "大师":
            out |= variant_refs_by_base.get(base) or set()
        return out

    # 按玩家聚合：一个玩家只拉一次历史 / 一次 metrics
    by_mid: dict[str, list[tuple[str, str]]] = {}
    for mid, base, canon in slots:
        by_mid.setdefault(mid, []).append((base, canon))

    # ★ 翻页深度**按玩家定制**：判定「他在此前通关过吗」只需要回溯到
    #   「我们最早遇到他的那一天」，不需要回溯到全局窗口起点。
    #   用全局窗口（实测 2020-03-01）会给每个玩家都翻满页，实测 173 个不可判定里
    #   122 个（70%）是这么白白浪费掉的；改成按玩家后这部分基本都能覆盖。
    need_by_mid: dict[str, str] = {}
    for (mid, _base, _canon), periods in slots.items():
        if not periods:
            continue
        day = periods[0][:10]
        if not day:
            continue
        if mid not in need_by_mid or day < need_by_mid[mid]:
            need_by_mid[mid] = day

    # ★ 第六次修订：**深翻底线**（按玩家定制）。
    #   只有「族级锚点不可信」的族（defs_mismatch / 证据不足 / 无指标）才需要深翻 ——
    #   它们走槽位历史负面证据，必须把历史翻到**该副本发布日之前**才有说服力。
    #   取该玩家这些族里**最早**的发布日（一次深翻就够，结果是缓存复用的）。
    #   ⚠️ 这里不看「该玩家有没有难度专项指标」（那要等 metrics 拉回来才知道）：
    #   多翻一点没坏处，少翻一点会漏证据。
    floors_by_mid: dict[str, str] = {}
    for mid, pairs in by_mid.items():
        floor = ""
        for base, canon in pairs:
            rule = sherpa_closure.rule_for(base, kind)
            if str(rule.get("status") or "") == sherpa_closure.SUPPORTED:
                continue
            if bool(rule.get("standard_only")) and canon == "标准":
                continue
            f = release_floor(base)
            if not floor or f < floor:
                floor = f
        if floor:
            floors_by_mid[mid] = floor

    sem = asyncio.Semaphore(_concurrency())
    started = time.perf_counter()

    def _need_day(mid: str) -> str:
        return need_by_mid.get(mid) or window_start[:10] or "1970-01-01"

    async def _fetch_shallow(mid: str):
        """第一趟：浅历史（stop=该玩家最早一场）+ 完成数（族级 / 按难度）。"""
        mt = mt_by_mid.get(mid)
        if not mt:
            return mid, _empty_payload(_R_NO_PLATFORM), None
        async with sem:
            payload = await _fetch_prior(mt, mid, kind, _need_day(mid), access_token)
            # 完成数（族级 + 按难度）走独立缓存；_fetch_prior 刚写过，这里基本是命中
            metrics = await _career_metrics(mt, mid)
        return mid, payload, metrics

    async def _fetch_deep(mid: str):
        """第二趟：只给「浅历史证明不了」的玩家翻到副本发布日之前。"""
        mt = mt_by_mid.get(mid)
        if not mt:
            return mid, None
        async with sem:
            deep = await _fetch_prior(
                mt, mid, kind, _need_day(mid), access_token, floor=floors_by_mid[mid],
            )
        return mid, deep

    # ---- 逐槽位判定（`deep=None` 表示「没有深翻历史」） --------------------
    #    返回 (verdict, detail)；detail 里的 ``need_deep`` 表示这个槽位
    #    **必须**有深翻历史才能定论（判据见 ⑥，只含可证明稳定的分支）。
    def _judge_slot(
        mid: str, base: str, canon: str,
        payload: dict[str, Any], metrics: dict[str, Any] | None, deep: dict[str, Any] | None,
    ) -> tuple[tuple[str, str], dict[str, Any]]:
        slot = (base, canon)
        key = (mid, base, canon)
        periods = slots.get(key) or []
        earliest = periods[0] if periods else ""
        refs = {int(k): v for k, v in (payload.get("refs") or {}).items()}
        clears = payload.get("clears") or {}
        diff_clears = (metrics or {}).get("difficulty") or {}
        ok = bool(payload.get("ok"))
        covered = bool(payload.get("covered"))
        reason0 = str(payload.get("reason") or "")
        # 深翻那份（第二趟才可能有）
        deep_refs = {int(k): v for k, v in ((deep or {}).get("refs") or {}).items()}
        deep_oldest = str((deep or {}).get("oldest") or "")
        deep_end = bool((deep or {}).get("reached_end"))

        # ② 该副本族在窗口内的完成次数 W（仅难度确定的槽位，见上方 P3 注释）
        window_family = 0
        for ref in refs_by_base.get(base, ()):
            node = refs.get(ref)
            if node:
                window_family += int(node[0])
        # ②b 该（副本 + 难度）在窗口内的完成次数（P2：按难度闭合用）
        window_slot = 0
        for ref in refs_by_slot.get(slot, ()):
            node = refs.get(ref)
            if node:
                window_slot += int(node[0])
        # ③ 该副本族的闭合规则 + 活动完成证据类别（第三阶段）
        rule = sherpa_closure.rule_for(base, kind)
        rule_status = str(rule.get("status") or "")
        activity_class = activity_evidence.classify_slot(base, canon)
        standard_only = bool(rule.get("standard_only"))
        # ★ 族级封禁只保留三类：无指标 / 单遭遇 / 注册表缺失。
        #   defs_mismatch 与「证据不足」**降级为逐槽位判定**（2026-10-13 三次修订）——
        #   线上实测整族封禁把 19 个突袭族里的 14 个首通清零，而没被封的族与官方吻合。
        closure_blocked, closure_reason = sherpa_closure.family_closure_block(rule)
        w_used, c_used = closure_scope(
            base, canon, window_family, window_slot, clears, diff_clears,
            standard_only, rule_status=rule_status,
        )
        if diff_clears.get(f"{base}|{canon}") is not None:
            scope_name = SCOPE_DIFFICULTY
        elif standard_only and canon == "标准":
            scope_name = SCOPE_STANDARD_ONLY
        elif rule_status == sherpa_closure.SUPPORTED:
            scope_name = SCOPE_FAMILY
        else:
            scope_name = SCOPE_SLOT_HISTORY
        # ④ 本槽位用哪份历史做 prior 扫描（第六次修订）：
        #   槽位历史口径用**深翻**那份（翻到副本发布日之前），其余口径用浅的那份
        #   （与既有判定逐位一致，零回归）。
        use_deep = scope_name == SCOPE_SLOT_HISTORY and bool(deep_refs)
        src_refs = deep_refs if use_deep else refs
        if scope_name == SCOPE_SLOT_HISTORY and deep_oldest:
            oldest_used, end_used = deep_oldest, deep_end
        else:
            oldest_used = str(payload.get("oldest") or "")
            end_used = bool(payload.get("reached_end"))
        # ① 这一（副本 + 难度）在历史里的最早通关时刻
        #    ★ 大师档额外扫「更高难度同义变体」（竞赛 / 挑战 / 专家），见 _prior_refs
        prior: str | None = None
        for ref in _prior_refs(base, canon):
            node = src_refs.get(ref)
            if not node:
                continue
            when = str(node[1])
            if prior is None or when < prior:
                prior = when
        # ⑤ 历史留存是否可信：翻到**该副本发布日**之前，或翻到历史真正的底，
        #    否则「之前没有更早通关」证明不了（空洞里可能藏着真实通关）。
        floor = release_floor(base)
        trusted = history_trusted(oldest_used, end_used, base)
        if not ok:
            verdict = (UNVERIFIABLE, reason0 or _R_HISTORY_FAIL)
        elif reason0 == _R_NO_PLATFORM:
            verdict = (UNVERIFIABLE, _R_NO_PLATFORM)
        else:
            state, reason = judge(
                earliest, prior, w_used, c_used, covered, True,
                closure_blocked=closure_blocked,
                closure_reason=closure_reason,
                activity_class=activity_class,
                slot_scope=scope_name,
                history_trusted=trusted,
            )
            verdict = (state, reason)
            if state == FIRST_CLEAR_VERIFIED and scope_name == SCOPE_SLOT_HISTORY:
                stats["slot_evidence"] += 1
            elif state == UNVERIFIABLE:
                if reason == _R_HISTORY_UNTRUSTED:
                    stats["slot_untrusted"] += 1
                elif activity_class != activity_evidence.FULL_CLEAR_CAPABLE:
                    stats["activity_blocked"] += 1
                elif reason in (_R_CLOSURE_UNVALIDATED, _R_DEFS_MISMATCH, _R_NO_METRIC):
                    stats["closure_blocked"] += 1

        # ⑥「这个槽位必须深翻」判据（2026-10-13 性能修复；2026-10-13 按 A/B 实证
        #    收敛为**只保留可证明不改变结论的分支**）：
        #      · 浅历史已经**翻到自然底**（reached_end）⇒ 那就是他的全部历史，
        #        再翻一遍数据完全相同；
        #      · 活动不是完整副本（judge 在 prior 检查**之前**按活动类别短路）⇒ 稳定；
        #      · 浅历史拉取失败（judge 首行按 ok 短路）⇒ 稳定；
        #      · 浅证据已直接判成 CLEARED_BEFORE ⇒ 深翻只会佐证，不会翻案。
        #    ⚠️ 以下三个分支**不能**用来跳过深翻（已实证/可证明会改变结论）：
        #      · **floor_covered**（浅 oldest ≤ 已登记发布日底线）：`oldest` 是
        #        **跨 mode 取最小**（raid 要连查 mode 4 与 82，两个流各自翻停）——
        #        mode-82（地牢流）自然到底到 2019 年会把 oldest 压得很低，而
        #        mode-4（承载该突袭 hash 的流）可能只翻到 stop_before 为止，
        #        [发布日底线, stop_before] 之间的通关**全在洞里**。实测玩家
        #        4611686018484250398 玻璃拱顶|大师：浅 oldest=2019-11-15（来自
        #        mode-82 自然底）≤ 底线 2021-05-23 ⇒ 跳过深翻 ⇒ 漏掉 2021-07-17
        #        那次大师通关，把老手判成新人（部署版有深翻 ⇒ CLEARED_BEFORE）。
        #        A/B 复现：raid 首通 147 → 148、贡献 92 → 93。
        #      · **浅历史没覆盖到 need_before**（not covered）：judge 的 prior
        #        检查**排在 covered 之前**（见 judge 源码顺序），深翻翻出更早通关
        #        会直接判 CLEARED_BEFORE；跳过深翻只能得到 not_covered ⇒ 结论真的会变。
        #      · **族级封禁**（closure_blocked）：同理，judge 的 prior 检查也排在
        #        closure_blocked 之前 ⇒ 深翻可能把封禁槽位翻成 CLEARED_BEFORE。
        need_deep = (
            scope_name == SCOPE_SLOT_HISTORY
            and ok
            and not closure_blocked
            and activity_class == activity_evidence.FULL_CLEAR_CAPABLE
            and verdict[0] != CLEARED_BEFORE
            and not bool(payload.get("reached_end"))
        )
        detail = {
            "periods": periods, "rule": rule, "activity_class": activity_class,
            "window_family": window_family, "career": clears.get(base),
            "prior": prior, "covered": covered, "ok": ok, "reason0": reason0,
            "w": w_used, "c": c_used, "scope": scope_name,
            "closure_blocked": closure_blocked, "trusted": trusted, "floor": floor,
            "need_deep": need_deep,
        }
        return verdict, detail

    # ---- 第一趟：浅历史 + 完成数（缓存命中则零请求） ----------------------
    first = await asyncio.gather(
        *(_fetch_shallow(mid) for mid in by_mid), return_exceptions=True
    )
    data_by_mid: dict[str, tuple[dict[str, Any], dict[str, Any] | None]] = {}
    for item in first:
        if not isinstance(item, tuple) or len(item) != 3:
            continue
        mid, payload, metrics = item
        stats["players"] += 1
        if payload.get("_from_cache"):
            stats["cached"] += 1
        else:
            stats["fetched"] += 1
            stats["requests"] += int(payload.get("reqs") or 0)
        if payload.get("reason") == _R_NO_PLATFORM:
            stats["no_platform"] += 1
        elif not payload.get("ok"):
            stats["failed"] += 1
        data_by_mid[mid] = (payload, metrics)

    # ---- 第一遍判定（不带深翻）：定大多数结论，只挑出「必须深翻」的玩家 ----
    deep_mids: list[str] = []
    for mid in by_mid:
        payload, metrics = data_by_mid.get(mid, ({}, None))
        need = False
        for base, canon in by_mid[mid]:
            _verdict, detail = _judge_slot(mid, base, canon, payload, metrics, None)
            need = need or detail["need_deep"]
        if need:
            deep_mids.append(mid)

    # ---- 第二趟：只翻这些人的深历史 ---------------------------------------
    deep_by_mid: dict[str, dict[str, Any]] = {}
    if deep_mids:
        second = await asyncio.gather(
            *(_fetch_deep(mid) for mid in deep_mids), return_exceptions=True
        )
        for item in second:
            if not isinstance(item, tuple) or len(item) != 2:
                continue
            mid, deep = item
            if isinstance(deep, dict) and deep:
                deep_by_mid[mid] = deep
                stats["deep_fetched"] += 1
                if deep.get("_from_cache"):
                    stats["cached"] += 1
                else:
                    stats["fetched"] += 1
                    stats["requests"] += int(deep.get("reqs") or 0)

    # ---- 最终判定（有深翻的用深数据重判）+ 审计 ---------------------------
    for mid in by_mid:
        payload, metrics = data_by_mid.get(mid, ({}, None))
        deep = deep_by_mid.get(mid)
        for base, canon in by_mid[mid]:
            verdict, detail = _judge_slot(mid, base, canon, payload, metrics, deep)
            verdicts[(mid, base, canon)] = verdict
            if audit is not None:
                audit.append(build_audit_record(
                    kind=kind, mid=mid, base=base, canon=canon,
                    periods=detail["periods"],
                    verdict=verdict, rule=detail["rule"],
                    activity_class=detail["activity_class"],
                    window_family_clears=detail["window_family"],
                    career_clears=detail["career"],
                    prior_period=detail["prior"], covered=detail["covered"],
                    ok=detail["ok"], fetch_reason=detail["reason0"],
                    w_used=detail["w"], c_used=detail["c"],
                    metric_scope=detail["scope"],
                    closure_blocked=detail["closure_blocked"],
                    history_trusted=detail["trusted"],
                    release_floor=detail["floor"],
                ))

    stats["elapsed_ms"] = int((time.perf_counter() - started) * 1000)
    logger.info(
        f"[sherpa_verify] 三态核验 | kind={kind} | 玩家={stats['players']} "
        f"槽位={len(slots)} | 拉取失败={stats['failed']} | 无平台={stats['no_platform']} | "
        f"闭合规则拦下={stats['closure_blocked']} | 活动类别拦下={stats['activity_blocked']} | "
        f"槽位证据首通={stats['slot_evidence']} | 槽位证据不可信={stats['slot_untrusted']} | "
        f"深翻玩家={stats['deep_fetched']}/{len(by_mid)} | "
        f"耗时={stats['elapsed_ms']}ms | 并发={_concurrency()}"
    )
    return verdicts, stats


# ---------------------------------------------------------------------------
# 逐槽位对账记录（第三阶段 P1-A：解释「槽位数」与「贡献数」的差额）
# ---------------------------------------------------------------------------
def build_audit_record(
    *,
    kind: str,
    mid: str,
    base: str,
    canon: str,
    periods: list[str],
    verdict: tuple[str, str],
    rule: dict[str, Any],
    activity_class: str,
    window_family_clears: int,
    career_clears: int | None,
    prior_period: str | None,
    covered: bool,
    ok: bool,
    fetch_reason: str,
    w_used: int | None = None,
    c_used: int | None = None,
    metric_scope: str = "",
    closure_blocked: bool = False,
    history_trusted: bool = True,
    release_floor: str = "",
) -> dict[str, Any]:
    """一条槽位级对账记录。

    ⚠️ 这是**调试产物**（写 JSONL，不进卡片），所以保留 membershipId 以便回溯；
    日志与卡片侧一律不输出队友身份。
    """
    state, reason = verdict
    return {
        "kind": kind,
        "mid": mid,
        "family": base,
        "difficulty": canon,
        "first_instance": "",          # 由 apply_verdicts 回填
        "observed_instances": len(periods),
        "observed_first_period": periods[0] if periods else "",
        "verdict": state,
        "reason": reason,
        "rule_status": rule.get("status"),
        "rule_reason": rule.get("reason"),
        "closure_family_blocked": closure_blocked,
        "activity_class": activity_class,
        "metric_name": rule.get("metric_name"),
        "metric_hash": rule.get("metric_hash"),
        "W_window_family_clears": window_family_clears,
        "C_career_clears": career_clears,
        "W_used": w_used,
        "C_used": c_used,
        "metric_scope": metric_scope,
        "prior_clear_period": prior_period,
        "history_covered": covered,
        "history_ok": ok,
        "history_trusted": history_trusted,
        "release_floor": release_floor,
        "fetch_reason": fetch_reason,
        "contributed": False,
        "not_contributed_reason": "",
    }
