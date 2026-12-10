# -*- coding: utf-8 -*-
"""机灵大哥 · Bungie Destiny 2 API 访问层（在线数据）。

与 core/bungie_oauth.py 的分工
------------------------------
    bungie_oauth  —— OAuth 握手（授权链接 / 换 token / 刷新 / 拿 membership）；
    bungie_api    —— 用**已绑定的用户凭据**调 Destiny 2 游戏数据接口
                    （角色列表 / 活动历史），并负责 token 的自动续期与落库。

为什么要在这里做 token 续期：access_token 有效期只有 1 小时，而活动历史一查
就是好几个请求。把「过期就刷 + 刷完落库」收口在一个函数里，插件侧永远拿到
的都是在有效期内的 token，不必每个插件各自实现续期逻辑（实现两遍必然漂移）。

降级约定：所有接口失败都抛 BungieError（由插件层 catch 后给用户一句人话），
不静默返回空 —— 「查不到」和「接口炸了」对用户是两种不同的提示。
"""

from __future__ import annotations

import asyncio
import time
from typing import Any

import httpx
from nonebot.log import logger
from sqlalchemy.ext.asyncio import AsyncSession

from core import bungie_oauth, config
from core.bungie_oauth import BungieError, TokenBundle
from core.cache_versions import ROSTER_VERSION
from core.database import upsert_binding
from core.models import User

# 活动模式（DestinyActivityModeType，与 Manifest 的 activityModeTypes 同一枚举）
MODE_RAID = 4
MODE_DUNGEON = 82

# 每个角色最多拉几页活动历史。一页 250 条（Bungie 上限），4 页 = 1000 局/角色，
# 覆盖绝大多数玩家的该模式历史；再多查询时间就压不住 60s 渲染预算了。
MAX_HISTORY_PAGES = 8  # 250×8=2000/角色/模式，防重度玩家旧记录被页数截断
PAGE_SIZE = 250

# ★★ 2026-09-26 性能优化：活动历史**页间并发**的全局在飞请求上限。
#   演进路线：三层串行（角色×页×await）→ 09-25 角色间并发（1.40×）→ 现在页间也并发。
#   上限是**实测定下来的**（见 perf-concurrency-report.md）：
#     · 活动历史单请求基线 ~500ms；并发 1/2/4/6/8 档延迟不退化（421~554ms）
#     · 吞吐随并发线性增长，并发 8 = 12.9 req/s、并发 12 = 20.2 req/s
#     · **16 是明确拐点**：平均 927ms(1.58×)、P95 2150ms(2.5×)、吞吐腰斩回 9.0
#   ★ 2026-10-13 上调 8 → 12（用户实测导师首查「几分钟不出图」后定）：
#     深翻 prior 上线后首轮冷路径要翻两层（浅 + 按需深），页请求总量上万，
#     8 并发下压不住 60s 渲染预算。12 档实测无延迟退化、离 16 拐点仍有余量。
#     限流兜底还在：撞 429/ErrorCode=36 会当场砍半并 10 分钟不回升，见下方。
#   ⚠️ 这是**全局**上限（不是每角色一份），三个角色的页请求抢同一把锁。
_HISTORY_CONCURRENCY_INITIAL = 12
_HISTORY_CONCURRENCY = _HISTORY_CONCURRENCY_INITIAL
_HISTORY_SEMAPHORE = asyncio.Semaphore(_HISTORY_CONCURRENCY)

# 限流降级：撞到 429 或 ErrorCode=36 就把并发砍半，10 分钟内不再回升。
_HISTORY_DOWNGRADE_WINDOW = 600.0
_HISTORY_DOWNGRADED_AT = 0.0
_EC_THROTTLE = 36  # Bungie ErrorCode: ThrottleLimitExceeded / PerEndpointRequestThrottleExceeded

# 在飞峰值观测（只用于日志，不参与控制）
_HISTORY_INFLIGHT = 0
_HISTORY_PEAK = 0


def _history_note_inflight(delta: int) -> None:
    global _HISTORY_INFLIGHT, _HISTORY_PEAK
    _HISTORY_INFLIGHT += delta
    if _HISTORY_INFLIGHT > _HISTORY_PEAK:
        _HISTORY_PEAK = _HISTORY_INFLIGHT


def _history_reset_peak() -> None:
    global _HISTORY_PEAK
    _HISTORY_PEAK = 0


def _history_maybe_restore() -> None:
    """降级满 10 分钟后把并发恢复回初始值。"""
    global _HISTORY_SEMAPHORE, _HISTORY_CONCURRENCY, _HISTORY_DOWNGRADED_AT
    if not _HISTORY_DOWNGRADED_AT:
        return
    if time.time() - _HISTORY_DOWNGRADED_AT <= _HISTORY_DOWNGRADE_WINDOW:
        return
    if _HISTORY_CONCURRENCY < _HISTORY_CONCURRENCY_INITIAL:
        logger.info(
            f"[bungie_api] 活动历史限流窗口结束 → 并发 {_HISTORY_CONCURRENCY} "
            f"恢复为 {_HISTORY_CONCURRENCY_INITIAL}"
        )
        _HISTORY_CONCURRENCY = _HISTORY_CONCURRENCY_INITIAL
        _HISTORY_SEMAPHORE = asyncio.Semaphore(_HISTORY_CONCURRENCY)
    _HISTORY_DOWNGRADED_AT = 0.0


def _history_throttle_down(exc: BaseException) -> None:
    """撞限流 → 并发砍半（窗口内不重复降）。已拿到的页不受影响。"""
    global _HISTORY_SEMAPHORE, _HISTORY_CONCURRENCY, _HISTORY_DOWNGRADED_AT
    now = time.time()
    if _HISTORY_DOWNGRADED_AT and now - _HISTORY_DOWNGRADED_AT <= _HISTORY_DOWNGRADE_WINDOW:
        return
    new = max(1, _HISTORY_CONCURRENCY // 2)
    logger.warning(
        f"[bungie_api] ⚠️ 活动历史触发限流 → 并发 {_HISTORY_CONCURRENCY} 降为 {new}"
        f"（{_HISTORY_DOWNGRADE_WINDOW / 60:.0f} 分钟内不再提升）| {type(exc).__name__}: {exc}"
    )
    _HISTORY_CONCURRENCY = new
    _HISTORY_SEMAPHORE = asyncio.Semaphore(new)
    _HISTORY_DOWNGRADED_AT = now

# Metrics 组件（components=1100）的进程内缓存：数据小但每次 /raid 都要，
# 5 分钟 TTL 足以吸收群里的连发查询，又不会让「刚带完新人」的计数显得太陈旧。
METRICS_TTL_SECONDS = 300.0
_METRICS_MAX_ATTEMPTS = 4  # 组件 1100 偶发整块 metrics 缺失，最多重试 4 次
_metrics_cache: dict[str, tuple[dict[str, Any], float]] = {}

# Records（组件 900）：L1（内存）1 小时、L2（数据库）24 小时（原分别为 5 分钟 / 1 小时）。
# 缓存的是**合并后的原始 record 条目**（{hash: {state, objectives, ...}}）——
# get_profile_records（只要 state）与 get_records_detail（要 objectives 进度）
# 共用这一份，避免同一账号的 900 被拉两遍。
# ⚠️ 为什么从 5 分钟拉到 1 小时：Records 是「成就/奖章状态」，只在玩家完成新成就时变化，
#    但单次拉取是 1~2 MB / 冷路径实测 ~5s。5 分钟窗口只能吸收群里「连发」，对「隔十几分钟
#    再查同一人」就会重复打 Bungie；1 小时能把 /raid、/地牢、/称号 的重复拉取全部吸收，
#    而 1 小时的状态延迟对成就判定（flawless / dayone / contest 都是长期状态）完全无感。
RECORDS_TTL_SECONDS = 3600.0
# L2（数据库）存活时间：**24 小时，跨重启有效**。
# 为什么从 1 小时 → 24 小时（2026-09-27，配合 core/prefetch.py 的后台预取）：
#   · 预取每天 03:00 拉 records；1 小时 TTL 会让这份数据 4 点就失效，白天再查
#     /raid、/地牢、/称号 仍要现拉 ~2~5s —— 等于预取白做。24 小时让它**全天有效**。
#   · Records 变化很慢（只在完成新成就时变，一天内变化量通常 <1%），24 小时陈旧可接受；
#     且每晚 03:00 预取会整体刷新一次，实际数据窗口 ≤ 24h 且每天都会被清掉重填。
#   · 空间：每人约 185KB → 100 人 ≈ 18.5MB，可接受。
# ⚠️ 副作用：/称号 的「封印进度」也走这份缓存，理论上可能显示 ≤24h 前的进度。
#    若反馈称号进度不新鲜，可把 /称号 拆一份独立短 TTL 缓存，或把本值调短。
#    （L1 保持 1 小时即可：L1 过期只会回落到 L2，仍然不打网络。）
RECORDS_DB_TTL = 86400  # 24 小时
_records_cache: dict[str, tuple[dict[int, dict[str, Any]], float]] = {}

# 账号聚合统计（/Account/{mid}/Stats/）：公开端点、变化慢，TTL 给 10 分钟。
ACCOUNT_STATS_TTL_SECONDS = 600.0
_account_stats_cache: dict[str, tuple[dict[str, Any], float]] = {}

# PGCR（PostGameCarnageReport）：活动结束后不可变，TTL 给 1 小时只为省请求量。
PGCR_TTL_SECONDS = 3600.0
# 完整 PGCR 落数据库缓存的存活时间（用户规格：7 天过期）
PGCR_CACHE_TTL = 7 * 24 * 3600
# 值 = (startingPhaseIndex, activityWasStartedFromBeginning)；任一缺失为 None
_pgcr_cache: dict[str, tuple[tuple[int | None, bool | None], float]] = {}

# 导师统计用的「精简名单」（core/sherpa.py）：
#   PGCR 不可变 ⇒ 落库**永不过期**（ttl=None），只存算导师需要的字段，
#   一份约 300 字节 vs 完整 PGCR 几百 KB —— 800 场也不过 250KB。
# L1 内存同 1 小时（吸收同一次扫描内的重复引用）。
_roster_cache: dict[str, tuple[dict[str, Any], float]] = {}

# ★ 名单结构版本（2026-10-13）：v1 缺 membershipType / from_beginning / kills 等字段。
#   每次结构变更都要 +1，缓存键带版本号（`pgcr:roster:v{n}:<instanceId>`），
#   旧版本的缓存**永远读不到**，因此不可能被误当成新结构使用（只会自然重抓）。
_ROSTER_VERSION = ROSTER_VERSION  # 说明见 core/cache_versions.py

# Profile 组件缓存（200 = Characters / 100 = Profiles）——2026-09-26 新增。
# ★ 为什么值得单独做一层：get_character_ids、get_profile_card、get_character_details
#   **三个函数请求的是同一个 components=200 URL**，而一次 /raid 里
#   build_card_data_for_member（要 role id）+ build_player_banner（要徽章/光等）
#   会把其中两个都调一遍 ⇒ 同一份数据被请求 2~3 次（查别人时每次 ~0.5s）。
#   这里缓存**原始响应**，三者共用：一次请求够，第二次直接命中。
# L1 内存 5 分钟（吸收群里的连发）；L2 数据库 1 小时（容器重启后仍命中）。
PROFILE_CACHE_TTL_SECONDS = 300.0
PROFILE_CACHE_DB_TTL = 3600
_profile_200_cache: dict[str, tuple[dict[str, Any], float]] = {}
_profile_100_cache: dict[str, tuple[dict[str, Any], float]] = {}

_BASE = "https://www.bungie.net/Platform"


class ResourceNotFoundError(BungieError):
    """Bungie 返回 404：资源不存在（档案/角色/活动历史路径或参数错误）。"""
    pass


async def get_fresh_access_token(session: AsyncSession, user: User) -> str:
    """返回该用户当前可用的 access_token；过期则自动刷新并落库。

    刷新失败的两种情况都要明确报错：
        - 没有 refresh_token（理论上绑定流程保证有）→ 提示重新绑定；
        - refresh_token 也过期/被吊销 → 只能重新 /绑定。
    """
    if user.access_token and not user.is_token_expired():
        return user.access_token

    refresh_token = user.refresh_token
    if not refresh_token:
        raise BungieError("本地没有 refresh_token，需要重新绑定（/绑定）")

    logger.info(f"[bungie_api] access_token 已过期，自动刷新 | user={user.display_name}")
    try:
        bundle: TokenBundle = await bungie_oauth.refresh_access_token(refresh_token)
    except BungieError:
        raise
    except httpx.HTTPError as exc:
        raise BungieError(f"刷新访问令牌失败：{exc}") from exc

    # 落库。upsert_binding 的 refresh_token 参数允许为 None（保留旧值）——
    # Bungie 刷新时可能不返回新 refresh_token，覆盖成 None 会把还能用的凭据弄丢。
    await upsert_binding(
        session,
        qq_id=user.qq_id,
        membership_id=user.bungie_membership_id or "",
        membership_type=user.bungie_membership_type or 3,
        display_name=user.display_name,
        access_token=bundle.access_token,
        refresh_token=bundle.refresh_token,
        expires_in=bundle.expires_in,
    )
    return bundle.access_token


def _headers(access_token: str) -> dict[str, str]:
    headers = {"X-API-Key": config.bungie_api_key()}
    if access_token:
        headers["Authorization"] = f"Bearer {access_token}"
    return headers


async def _get_json(path: str, access_token: str) -> dict[str, Any]:
    """GET 一个 Destiny API 端点并拆信封；网络/信封错误统一抛 BungieError。"""
    try:
        client = bungie_oauth._get_client()
        response = await client.get(f"{_BASE}{path}", headers=_headers(access_token))
        response.raise_for_status()
        payload = response.json()
    except httpx.HTTPStatusError as exc:
        # 详细日志只打 URL 和响应体——密钥在请求头里，绝不入日志
        logger.error(
            f"[bungie_api] HTTP {exc.response.status_code} | method=GET | "
            f"url={exc.request.url} | response_body={exc.response.text[:500]}"
        )
        status = exc.response.status_code
        if status == 404:
            raise ResourceNotFoundError(f"资源不存在：{exc.request.url}") from exc
        tip = "，令牌可能已失效，请重新 /绑定" if status in (401, 403) else ""
        err_status = ""
        try:
            err_status = str(exc.response.json().get("ErrorStatus") or "")
        except (ValueError, httpx.HTTPError):
            pass
        # status 必须带上：活动历史要靠它识别 429 触发降级（见 _history_throttle_down）
        raise BungieError(
            f"Bungie 接口返回 HTTP {status}{tip}",
            status=status,
            error_status=err_status or None,
        ) from exc
    except httpx.HTTPError as exc:
        raise BungieError(f"Bungie 接口网络错误：{exc}") from exc
    return bungie_oauth._unwrap(payload, status=200)


async def _post_json(path: str, body: dict[str, Any], access_token: str) -> dict[str, Any]:
    """POST 一个 Destiny API 端点并拆信封；错误语义与 _get_json 一致。"""
    try:
        client = bungie_oauth._get_client()
        response = await client.post(
            f"{_BASE}{path}", headers=_headers(access_token), json=body
        )
        response.raise_for_status()
        payload = response.json()
    except httpx.HTTPStatusError as exc:
        logger.error(
            f"[bungie_api] HTTP {exc.response.status_code} | method=POST | "
            f"url={exc.request.url} | response_body={exc.response.text[:500]}"
        )
        status = exc.response.status_code
        if status == 404:
            raise ResourceNotFoundError(f"资源不存在：{exc.request.url}") from exc
        tip = "，令牌可能已失效，请重新 /绑定" if status in (401, 403) else ""
        raise BungieError(f"Bungie 接口返回 HTTP {status}{tip}") from exc
    except httpx.HTTPError as exc:
        raise BungieError(f"Bungie 接口网络错误：{exc}") from exc
    return bungie_oauth._unwrap(payload, status=200)


async def _search_api(method: str, path: str, body: dict[str, Any] | None) -> list[dict[str, Any]]:
    """搜索类端点专用：Response 是**数组**，_unwrap（只认 dict）用不了。

    错误语义与 _get_json 一致；返回空数组表示没搜到。
    """
    try:
        client = bungie_oauth._get_client()
        if method == "POST":
            response = await client.post(f"{_BASE}{path}", headers=_headers(""), json=body)
        else:
            response = await client.get(f"{_BASE}{path}", headers=_headers(""))
        response.raise_for_status()
        payload = response.json()
    except httpx.HTTPStatusError as exc:
        logger.error(
            f"[bungie_api] HTTP {exc.response.status_code} | method={method} | "
            f"url={exc.request.url} | response_body={exc.response.text[:500]}"
        )
        status = exc.response.status_code
        if status == 404:
            raise ResourceNotFoundError(f"资源不存在：{exc.request.url}") from exc
        raise BungieError(f"Bungie 接口返回 HTTP {status}") from exc
    except httpx.HTTPError as exc:
        raise BungieError(f"Bungie 接口网络错误：{exc}") from exc
    if payload.get("ErrorCode") not in (None, 1):
        raise BungieError(
            f"Bungie 接口返回错误：{payload.get('Message') or '未知错误'}"
            f"（ErrorCode={payload.get('ErrorCode')}）"
        )
    results = payload.get("Response")
    return [r for r in results if isinstance(r, dict)] if isinstance(results, list) else []


async def search_player(full_name: str) -> dict[str, Any]:
    """按「名字#数字」或纯名字搜玩家档案，公开接口（无需 token）。

    带数字后缀走 SearchDestinyPlayerByBungieName（POST，Bungie 官方推荐）；
    纯名字退回旧版 SearchDestinyPlayers（GET）。两者都跨全平台（membershipType=-1）。

    Returns:
        {membership_id, membership_type, display_name} —— 后续所有查询一律用
        这三个值，绝不能落回查询者自己的绑定信息。

    Raises:
        BungieError: 找不到玩家 / 网络错误。
    """
    full_name = (full_name or "").strip()
    if not full_name:
        raise BungieError("请带上玩家名，例如：/raid 名字#1234")
    if "#" in full_name:
        name, _, code_part = full_name.rpartition("#")
        name = name.strip()
        try:
            code = int(code_part.strip())
        except ValueError:
            raise BungieError(f"玩家名格式不对：{full_name}（应为 名字#数字）")
        if not name:
            raise BungieError(f"玩家名格式不对：{full_name}（应为 名字#数字）")
        results = await _search_api(
            "POST",
            "/Destiny2/SearchDestinyPlayerByBungieName/-1/",
            {"displayName": name, "displayNameCode": code},
        )
    else:
        results = await _search_api(
            "GET", f"/Destiny2/SearchDestinyPlayers/-1/{full_name}/", None
        )
    if not results:
        raise BungieError(f"Bungie 上找不到玩家：{full_name}")
    # 多平台命中时挑精确同名的一条（大小写不敏感），否则取第一条
    wanted = full_name.split("#")[0].strip().lower()
    candidates = [
        r for r in results
        if str(r.get("bungieGlobalDisplayName") or "").lower() == wanted
    ] or results
    # 开启跨存档的玩家每个平台各一条档案：只有 crossSaveOverride == membershipType
    # 的那条是跨存档生效的「真身」，其余平台档案通常没有游玩数据
    target = next(
        (
            r for r in candidates
            if r.get("crossSaveOverride") == r.get("membershipType")
        ),
        candidates[0],
    )
    # ⚠️ 键名是小写驼峰（bungieGlobalDisplayName），与大部分端点的 PascalCase 不同
    display = (
        f"{target.get('bungieGlobalDisplayName')}"
        f"#{target.get('bungieGlobalDisplayNameCode')}"
    )
    return {
        "membership_id": str(target.get("membershipId") or ""),
        "membership_type": int(target.get("membershipType") or 0),
        "display_name": display,
    }


async def get_metrics(
    membership_type: int, membership_id: str, *, access_token: str | None = None
) -> dict[str, Any]:
    """取玩家 Metrics 组件（components=1100），返回 hash(str) → 指标数据 字典。

    Metrics 是公开数据：无 access_token 也能查（只带 X-API-Key）。
    任何失败（403/网络/信封错误/字段缺失）都返回 {} 并记日志 —— 调用方
    （导师次数统计）把它当 0 处理，绝不让 /raid 因这个辅助指标挂掉。

    组件 1100 偶发返回「信封正常但整块 metrics 缺失」：最多重试 4 次、间隔 1 秒。
    ErrorCode != 1（如 36 = 隐私限制）不重试 —— 再试也不会变。

    命中缓存（5 分钟）直接返回，不重复请求 —— 这就是「日志里能看到缓存命中」的来源。
    """
    cache_key = f"{membership_type}:{membership_id}"
    now = time.monotonic()
    cached = _metrics_cache.get(cache_key)
    if cached is not None and now - cached[1] < METRICS_TTL_SECONDS:
        logger.info(f"[bungie_api] Metrics 缓存命中 | key={cache_key}")
        return cached[0]

    headers = {"X-API-Key": config.bungie_api_key()}
    if access_token:
        headers["Authorization"] = f"Bearer {access_token}"
    result: dict[str, Any] = {}
    try:
        client = bungie_oauth._get_client()
        path = f"/Destiny2/{membership_type}/Profile/{membership_id}/?components=1100"
        for attempt in range(1, _METRICS_MAX_ATTEMPTS + 1):
            try:
                response = await client.get(f"{_BASE}{path}", headers=headers)
                response.raise_for_status()
                payload = response.json()
            except httpx.HTTPStatusError as exc:
                logger.warning(
                    f"[bungie_api] Metrics HTTP {exc.response.status_code} | key={cache_key}"
                )
                break  # HTTP 层错误重试意义不大（403/404 不会自愈）
            except (httpx.HTTPError, ValueError) as exc:
                logger.warning(
                    f"[bungie_api] Metrics 网络错误 {type(exc).__name__} | key={cache_key}"
                )
                result = {}
            else:
                # 信封校验：ErrorCode != 1 视为被拒（公开查询常见 36 = PrivacyRestricted）
                if payload.get("ErrorCode") not in (None, 1):
                    logger.warning(
                        f"[bungie_api] Metrics 查询被拒 | key={cache_key} "
                        f"ErrorCode={payload.get('ErrorCode')} {payload.get('Message', '')[:60]}"
                    )
                    break  # 被拒不是偶发，重试无意义
                metrics_data = ((payload.get("Response") or {}).get("metrics") or {}).get("data") or {}
                result = metrics_data.get("metrics") or {}
                if result:
                    logger.info(
                        f"[bungie_api] Metrics 拉取完成 | key={cache_key} "
                        f"指标数={len(result)} attempt={attempt}"
                    )
                    break
                # 信封正常但整块 metrics 缺失 —— Bungie 偶发 bug，等 1 秒重试
                logger.warning(
                    f"[bungie_api] Metrics 响应正常但整块缺失 | key={cache_key} "
                    f"attempt={attempt}/{_METRICS_MAX_ATTEMPTS}"
                )
            if attempt < _METRICS_MAX_ATTEMPTS:
                await asyncio.sleep(1.0)
    finally:
        # 空结果也进缓存：防止 PrivacyRestricted 的档案被群友连发打爆 API
        _metrics_cache[cache_key] = (result, time.monotonic())
    return result


async def _fetch_profile_components(
    membership_type: int,
    membership_id: str,
    components: int,
    access_token: str = "",
) -> dict[str, Any]:
    """取 Profile 的**原始响应**，带两层缓存（内存 5 分钟 → 数据库 1 小时 → Bungie）。

    ⚠️ 网络失败**原样抛 BungieError**（含 ResourceNotFoundError 子类）——各调用方
    的降级语义必须保持不变（角色列表要抛、名片要吞、/生涯 要抛），所以这里不吞异常；
    只有「缓存层自己坏了」才降级（读不到当未命中、写不进就算了）。空响应返回 {}。
    """
    cache_key = f"profile{components}:{membership_type}:{membership_id}"
    mem = _profile_200_cache if components == 200 else _profile_100_cache
    now = time.monotonic()
    hit = mem.get(cache_key)
    if hit is not None and now - hit[1] < PROFILE_CACHE_TTL_SECONDS:
        logger.info(
            f"[bungie_api] Profile 缓存命中 | 层=L1 | components={components} | key={cache_key}"
        )
        return hit[0]

    # L2：数据库（容器重启后仍命中）
    try:
        from core.database import get_cache, get_session

        async with get_session() as session:
            raw = await get_cache(session, cache_key)
        if isinstance(raw, dict) and raw:
            mem[cache_key] = (raw, time.monotonic())
            logger.info(
                f"[bungie_api] Profile 缓存命中 | 层=L2 | components={components} | key={cache_key}"
            )
            return raw
    except Exception as exc:  # noqa: BLE001 - 缓存层坏了不能拖垮业务
        logger.warning(f"[bungie_api] Profile 缓存读取失败（忽略）| key={cache_key} | {exc}")

    response = await _get_json(
        f"/Destiny2/{membership_type}/Profile/{membership_id}/?components={components}",
        access_token,
    )
    if not isinstance(response, dict) or not response:
        return {}

    mem[cache_key] = (response, time.monotonic())
    try:
        from core.database import get_session, set_cache

        async with get_session() as session:
            await set_cache(session, cache_key, response, ttl_seconds=PROFILE_CACHE_DB_TTL)
    except Exception as exc:  # noqa: BLE001
        logger.warning(f"[bungie_api] Profile 缓存写入失败（忽略）| key={cache_key} | {exc}")
    logger.info(f"[bungie_api] Profile 拉取完成 | components={components} | key={cache_key}")
    return response


async def get_character_ids(
    membership_type: int, membership_id: str, access_token: str
) -> list[str]:
    """取玩家全部角色 id（components=200 = Characters）。

    与 get_profile_card / get_character_details **共用同一份组件 200 响应缓存**
    （见 _fetch_profile_components）——一次 /raid 只会真正请求一次。

    注意：已删除角色的活动历史拿不到（Bungie 不提供），聚合统计以现存角色为准。
    """
    response = await _fetch_profile_components(membership_type, membership_id, 200, access_token)
    characters = (response.get("characters") or {}).get("data") or {}
    ids = [str(cid) for cid in characters.keys()]
    if not ids:
        raise BungieError("该档案没有任何游戏角色，无法查询活动历史")
    return ids


# 赛季等级（季票进度）走的是**每段季票各自的** rewardProgressionHash（见
# manifest_db._scan_seasons_sync 的链路注释）。这里不再硬编码任何 hash，
# 调用方从 manifest 拿 `season["pass_progressions"]` 传进来。


async def get_progression_levels(
    membership_type: int,
    membership_id: str,
    hashes: set[int] | list[int],
    access_token: str = "",
) -> dict[int, int]:
    """取指定 progressionHash 的等级（组件 202 CharacterProgressions）。

    返回 ``{hash: 角色间最大 level}``；任何失败返回 ``{}``（调用方按「无等级」处理，
    不能让一个装饰性数字拖垮 /生涯 卡片）。
    """
    wanted = {int(h) & 0xFFFFFFFF for h in hashes if h}
    if not wanted:
        return {}
    try:
        response = await _get_json(
            f"/Destiny2/{membership_type}/Profile/{membership_id}/?components=202",
            access_token,
        )
    except BungieError as exc:
        logger.warning(f"[bungie_api] 赛季等级（组件 202）查询失败：{exc}")
        return {}
    data = (response.get("characterProgressions") or {}).get("data") or {}
    out: dict[int, int] = {}
    for _char_id, blob in data.items():
        for hash_key, entry in (blob.get("progressions") or {}).items():
            try:
                hash_int = int(hash_key) & 0xFFFFFFFF
            except (TypeError, ValueError):
                continue
            if hash_int not in wanted or not isinstance(entry, dict):
                continue
            level = int(entry.get("level") or 0)
            if level > out.get(hash_int, 0):
                out[hash_int] = level
    return out


async def get_profile_card(
    membership_type: int, membership_id: str, access_token: str = ""
) -> dict[str, Any]:
    """取「名片」信息（components=200 Characters）：最近游玩角色 + 徽章 + 上次在线。

    卡片顶部 banner 用。公开组件，无 token 也能查。失败返回 {}，
    调用方（banner 组装）降级走渐变兜底，绝不让 /raid 因这个装饰性数据挂掉。

    返回字段：
        emblem_hash: 徽章定义 hash（回 Manifest 查 secondaryIcon 当 banner 背景）
        light:       该角色光等
        level:       该角色等级
        last_played: 上次在线 ISO 时间字符串（原样，格式化交给调用方）
    """
    try:
        response = await _fetch_profile_components(
            membership_type, membership_id, 200, access_token
        )
    except BungieError as exc:
        logger.warning(f"[bungie_api] 名片组件查询失败：{exc}")
        return {}
    characters = (response.get("characters") or {}).get("data") or {}
    if not characters:
        return {}
    # 取最近在线的角色 —— 玩家当前主力，徽章/光等最有代表性
    latest_id, latest = max(
        characters.items(), key=lambda kv: str(kv[1].get("dateLastPlayed") or "")
    )
    try:
        emblem_hash = int(latest.get("emblemHash") or 0)
    except (TypeError, ValueError):
        emblem_hash = 0
    return {
        "emblem_hash": emblem_hash or None,
        "light": latest.get("light") or 0,
        "level": latest.get("level") or 0,
        "last_played": str(latest.get("dateLastPlayed") or ""),
    }


async def _fetch_records_raw(
    membership_type: int, membership_id: str, *, access_token: str = ""
) -> dict[int, dict[str, Any]]:
    """拉一次 Records 组件（900）并合并账号级 + 角色级，返回 {hash: 原始条目}。

    ⚠️ 数据分布（2026-09-22 实测定论）：账号级在
    Response.profileRecords.data.records，角色级在
    Response.characterRecords.data[<charId>].records —— 老突袭的无暇成就
    （克洛塔「完美真相」、深岩墓室「适者生存」等）全是**角色级**，两边必须合并
    （账号级优先，角色级补缺）。

    条目结构：``{"state": int, "objectives": [{objectiveHash, progress,
    completionValue, complete}], "intervalsRedeemedCount": int}``
    —— **没有 objectiveProgress 字段**，进度要从 objectives[0] 取（2026-09-22 实测）。
    state 位 1 = RecordState.Redeemed（已领取）。

    单条 900 响应约 1~2 MB，两个消费方（state 表 / 进度明细）共用这份缓存。
    Records 是公开组件，无 token 也能查；任何失败返回 {}（调用方按「无 Record」处理）。
    """
    cache_key = f"records:{membership_type}:{membership_id}"
    now = time.monotonic()
    cached = _records_cache.get(cache_key)
    if cached is not None and now - cached[1] < RECORDS_TTL_SECONDS:
        logger.info(f"[bungie_api] Records 缓存命中 | 层=L1 | key={cache_key}")
        return cached[0]

    # L2：数据库（1 小时，跨重启有效）——查别人时省掉整份 ~1~2MB / ~5s 的拉取。
    # ⚠️ 存储层把 dict 的 int key 变成了 str（JSON 规范要求 key 为字符串），
    #    读回后必须转回 int，否则 get_profile_records 按 int 查会全部 miss。
    try:
        from core.database import get_cache, get_session

        async with get_session() as session:
            raw = await get_cache(session, cache_key)
        if isinstance(raw, dict) and raw:
            restored: dict[int, dict[str, Any]] = {}
            for k, v in raw.items():
                try:
                    restored[int(k)] = v
                except (TypeError, ValueError):
                    continue
            if restored:
                _records_cache[cache_key] = (restored, time.monotonic())
                logger.info(
                    f"[bungie_api] Records 缓存命中 | 层=L2 | key={cache_key} | 条数={len(restored)}"
                )
                return restored
    except Exception as exc:  # noqa: BLE001 - 缓存层坏了不能拖垮业务
        logger.warning(f"[bungie_api] Records L2 缓存读取失败（忽略）| key={cache_key} | {exc}")

    result: dict[int, dict[str, Any]] = {}
    try:
        response = await _get_json(
            f"/Destiny2/{membership_type}/Profile/{membership_id}/?components=900",
            access_token,
        )
    except BungieError as exc:
        logger.warning(f"[bungie_api] Records 拉取失败降级为空表 | key={cache_key} | {exc}")
        response = {}

    def _absorb(block: dict[str, Any]) -> None:
        for key, entry in block.items():
            try:
                hash_value = int(key) & 0xFFFFFFFF
            except (TypeError, ValueError):
                continue
            if isinstance(entry, dict):
                result.setdefault(hash_value, entry)

    _absorb(((response.get("profileRecords") or {}).get("data") or {}).get("records") or {})
    for block in ((response.get("characterRecords") or {}).get("data") or {}).values():
        _absorb((block or {}).get("records") or {})

    _records_cache[cache_key] = (result, time.monotonic())
    # 只在**拿到真实数据**时落盘：拉取失败/空表不写，免得把一次网络抖动固化 1 小时
    if result:
        try:
            from core.database import get_session, set_cache

            async with get_session() as session:
                await set_cache(session, cache_key, result, ttl_seconds=RECORDS_DB_TTL)
        except Exception as exc:  # noqa: BLE001
            logger.warning(f"[bungie_api] Records L2 缓存写入失败（忽略）| key={cache_key} | {exc}")
    logger.info(
        f"[bungie_api] Records 拉取完成 | key={cache_key} | 条数={len(result)} | attempt=1"
    )
    return result


async def get_profile_records(
    membership_type: int, membership_id: str, *, access_token: str = ""
) -> dict[int, int]:
    """取 recordHash(u32) → state 位掩码（/raid、/地牢 的成就判定用）。

    只要 state 的调用方走这里；要进度的（/称号）走 get_records_detail。
    两者共用同一份 900 缓存，不会多请求一次。
    """
    raw = await _fetch_records_raw(membership_type, membership_id, access_token=access_token)
    return {
        hash_value: entry["state"]
        for hash_value, entry in raw.items()
        if isinstance(entry.get("state"), int)
    }


async def get_records_detail(
    membership_type: int, membership_id: str, *, access_token: str = ""
) -> dict[int, dict[str, Any]]:
    """取 recordHash(u32) → 原始 record 条目（含 objectives 进度）。

    与 get_profile_records 同一份数据、同一份缓存 —— 区别只是这里保留 objectives，
    供 /称号（封印进度）读取 progress/completionValue。
    """
    return await _fetch_records_raw(membership_type, membership_id, access_token=access_token)


async def get_profile_summary(
    membership_type: int, membership_id: str, access_token: str = ""
) -> dict[str, Any]:
    """取「守护者档案」（components=100 Profiles）：名字、守护者等级、上次在线。

    为什么要单独一个组件：*守护者等级*（Guardian Rank）只在这里（profile.data.
    currentGuardianRank），组件 200 的 guardianRank 字段实测为 null（2026-09-22）。
    名字取 bungieGlobalDisplayName（"<示例玩家>"）+ code（8436），
    与用户平时输入的「名字#数字」一致；displayName 是游戏内改名后的角色名，作为补充。

    公开组件，无 token 也能查；失败返回 {}（调用方降级，不让装饰性数据打死指令）。
    """
    try:
        response = await _fetch_profile_components(
            membership_type, membership_id, 100, access_token
        )
    except BungieError as exc:
        logger.warning(f"[bungie_api] 守护者档案（100）查询失败：{exc}")
        return {}
    profile = (response.get("profile") or {}).get("data") or {}
    user_info = profile.get("userInfo") or {}
    global_name = str(user_info.get("bungieGlobalDisplayName") or "").strip()
    code = user_info.get("bungieGlobalDisplayNameCode") or 0
    display_name = global_name or str(user_info.get("displayName") or "").strip()
    if global_name and code:
        display_name = f"{global_name}#{code}"
    return {
        "display_name": display_name,
        "in_game_name": str(user_info.get("displayName") or "").strip(),
        "is_public": bool(user_info.get("isPublic", True)),
        "guardian_rank": int(profile.get("currentGuardianRank") or 0),
        "lifetime_rank": int(profile.get("lifetimeHighestGuardianRank") or 0),
        "date_last_played": str(profile.get("dateLastPlayed") or ""),
        "character_ids": [str(c) for c in (profile.get("characterIds") or [])],
    }


async def get_character_details(
    membership_type: int, membership_id: str, access_token: str = ""
) -> list[dict[str, Any]]:
    """取全部角色明细（components=200 Characters）：职业 / 光等 / 等级 / 时长。

    字段实测（2026-09-22）：classType 0=泰坦 1=猎人 2=术士；light 是当前光等；
    等级在 levelProgression.level；游戏时长 minutesPlayedTotal（分钟）；
    当前佩戴的称号在 titleRecordHash（0 = 未佩戴）。

    Returns: 按「光等降序 → 游戏时长降序」排好的列表；任何失败抛 BungieError
    （调用方 /生涯 需要明确知道拿不到数据，而不是显示一张空卡）。
    """
    # 与 get_character_ids / get_profile_card 共用组件 200 响应缓存（一次请求够）
    response = await _fetch_profile_components(membership_type, membership_id, 200, access_token)
    characters = (response.get("characters") or {}).get("data") or {}
    out: list[dict[str, Any]] = []
    for character_id, char in characters.items():
        try:
            emblem_hash = int(char.get("emblemHash") or 0)
        except (TypeError, ValueError):
            emblem_hash = 0
        out.append(
            {
                "character_id": str(character_id),
                "class_type": char.get("classType"),
                "light": int(char.get("light") or 0),
                "level": int(
                    (char.get("levelProgression") or {}).get("level")
                    or char.get("baseCharacterLevel")
                    or 0
                ),
                "minutes_played_total": int(char.get("minutesPlayedTotal") or 0),
                "date_last_played": str(char.get("dateLastPlayed") or ""),
                "emblem_hash": emblem_hash,
                "title_record_hash": int(char.get("titleRecordHash") or 0) & 0xFFFFFFFF,
            }
        )
    out.sort(key=lambda c: (c["light"], c["minutes_played_total"]), reverse=True)
    return out


async def get_character_equipment(
    membership_type: int, membership_id: str, access_token: str = ""
) -> dict[str, list[dict[str, Any]]]:
    """取每个角色**当前身上装备**（components=205 CharacterEquipment）。

    返回 ``{character_id: [{"item_hash": int, "bucket_hash": int}, ...]}``。

    ★ 为什么用 205 而不是 300：205 是 CharacterEquipment（角色当前穿戴的装备列表），
      300 是 ItemInstances（物品实例数据：等级 / 是否上锁），**不带 bucketHash**，
      光凭 300 无法把一件装备归到「动能 / 头盔」这种槽位。用户需求里的「组件 300」
      在实际接口里对应的就是 205（试过 300，items 里没有 bucketHash）。

    ``item_hash`` 归一化成 uint32；bucketHash 也归一化（Manifest 里是 int32 写法）。
    任何失败抛 BungieError，由调用方决定降级（/生涯 缺装备只是少一行图标）。
    """
    response = await _get_json(
        f"/Destiny2/{membership_type}/Profile/{membership_id}/?components=205",
        access_token,
    )
    data = (response.get("characterEquipment") or {}).get("data") or {}
    out: dict[str, list[dict[str, Any]]] = {}
    for character_id, block in data.items():
        items: list[dict[str, Any]] = []
        for item in (block.get("items") or []):
            if not isinstance(item, dict):
                continue
            items.append(
                {
                    "item_hash": int(item.get("itemHash") or 0) & 0xFFFFFFFF,
                    "bucket_hash": int(item.get("bucketHash") or 0) & 0xFFFFFFFF,
                }
            )
        out[str(character_id)] = items
    logger.info(
        f"[bungie_api] 角色装备就绪 | mt={membership_type} | 角色={len(out)} "
        f"| 件数={sum(len(v) for v in out.values())}"
    )
    return out


async def get_account_stats(membership_type: int, membership_id: str) -> dict[str, Any]:
    """取账号聚合统计（/Destiny2/{mt}/Account/{mid}/Stats/，公开端点）。

    这里唯一的「全账号累计击杀 / 死亡 / KD」来源 —— 组件 900/1100 都没有总量字段
    （1100 的「击杀数」是按分支职业拆的成就目标，实测 completionValue 恒为 75000，
    不是真实总量）。取 ``mergedAllCharacters.results[组].allTime`` 的
    ``basic.value``，组装成扁平字典。

    Returns:
        {"pve": {"kills": float|None, "deaths": ..., "kd": ..., "kda": ...,
                 "seconds_played": ..., "activities": ...,
                 "highest_light": ...}, "pvp": {...}}
        —— 拿不到（隐私 / 网络）时返回 {"pve": {}, "pvp": {}}，调用方显示「—」。
    """
    empty: dict[str, Any] = {"pve": {}, "pvp": {}}
    cache_key = f"{membership_type}:{membership_id}"
    now = time.monotonic()
    cached = _account_stats_cache.get(cache_key)
    if cached is not None and now - cached[1] < ACCOUNT_STATS_TTL_SECONDS:
        logger.info(f"[bungie_api] 账号统计缓存命中 | key={cache_key}")
        return cached[0]

    result = empty
    try:
        response = await _get_json(
            f"/Destiny2/{membership_type}/Account/{membership_id}/Stats/", ""
        )
        results = ((response.get("mergedAllCharacters") or {}).get("results")) or {}

        def _pick(group: str) -> dict[str, Any]:
            all_time = ((results.get(group) or {}).get("allTime")) or {}

            def val(name: str) -> float | None:
                entry = all_time.get(name) or {}
                basic = entry.get("basic") or {}
                raw = basic.get("value")
                return float(raw) if isinstance(raw, (int, float)) else None

            return {
                "kills": val("kills"),
                "deaths": val("deaths"),
                "assists": val("assists"),
                "kd": val("killsDeathsRatio"),
                "kda": val("killsDeathsAssists"),
                "activities": val("activitiesEntered"),
                "wins": val("activitiesWon"),
                "seconds_played": val("secondsPlayed"),
                "highest_light": val("highestLightLevel"),
                "precision_kills": val("precisionKills"),
            }

        result = {"pve": _pick("allPvE"), "pvp": _pick("allPvP")}
    except BungieError as exc:
        logger.warning(f"[bungie_api] 账号统计拉取失败 | key={cache_key} | {exc}")
    finally:
        # 空结果也进缓存：隐私档案被连发时不该反复打 API
        _account_stats_cache[cache_key] = (result, time.monotonic())
    return result


async def get_pgcr_starting_phase(instance_id: str | int) -> tuple[int | None, bool | None]:
    """取一局活动的 PGCR 阶段证据，返回 (startingPhaseIndex, activityWasStartedFromBeginning)。

    活动历史 values 里**没有**阶段字段（2026-09-22 实测全表缺失）——「是否从第一阶段
    开始」的唯一数据结构证据在 PGCR 顶层：startingPhaseIndex==0 即全程从第一阶段开始
    （checkpoint 加入必然 >0）；activityWasStartedFromBeginning 为辅助佐证。

    ⚠️ 2026-09-26 补上**数据库缓存（7 天）**：/raid 的 [fullrun] 段落要打 300+ 次
    PGCR，而这里原来只有 1 小时**内存**缓存 ⇒ 容器一重启就全部重打，实测 45s。
    PGCR 不可变，落库 7 天完全安全。缓存层次：内存(1h) → 数据库(7d) → 网络。
    只存这两个字段（不存整份 PGCR），避免把几百份完整战报塞进库里。

    任何失败返回 (None, None) —— 调用方视为「无法证明全程」，绝不拖垮整张卡。
    """
    key = str(instance_id)
    now = time.monotonic()
    cached = _pgcr_cache.get(key)
    if cached is not None and now - cached[1] < PGCR_TTL_SECONDS:
        return cached[0]

    # ---- 第二层：数据库（7 天）----
    cache_key = f"pgcr:phase:{key}"
    try:
        from core.database import get_cache, get_session, set_cache

        async with get_session() as session:
            row = await get_cache(session, cache_key)
        if isinstance(row, dict) and {"spi", "started"} <= set(row):
            result = (
                int(row["spi"]) if isinstance(row["spi"], (int, float)) else None,
                bool(row["started"]) if row["started"] is not None else None,
            )
            _pgcr_cache[key] = (result, time.monotonic())  # 顺手回填 L1
            return result
    except Exception as exc:  # noqa: BLE001 - 缓存层坏了不能拖垮业务
        logger.warning(f"[bungie_api] PGCR 阶段缓存读取失败 | instanceId={key} | {exc}")

    try:
        response = await _get_json(
            f"/Destiny2/Stats/PostGameCarnageReport/{key}/", ""
        )
    except BungieError as exc:
        logger.warning(f"[bungie_api] PGCR 拉取失败 | instanceId={key} | {exc}")
        return (None, None)
    spi = response.get("startingPhaseIndex")
    started = response.get("activityWasStartedFromBeginning")
    result = (
        int(spi) if isinstance(spi, (int, float)) else None,
        bool(started) if started is not None else None,
    )
    _pgcr_cache[key] = (result, time.monotonic())
    try:
        from core.database import get_session, set_cache

        async with get_session() as session:
            await set_cache(
                session,
                cache_key,
                {"spi": result[0], "started": result[1]},
                ttl_seconds=PGCR_CACHE_TTL,
            )
    except Exception as exc:  # noqa: BLE001
        logger.warning(f"[bungie_api] PGCR 阶段缓存写入失败 | instanceId={key} | {exc}")
    return result


async def get_pgcr(instance_id: str | int) -> dict[str, Any]:
    """取一局活动的完整 PGCR（PostGameCarnageReport）。

    PGCR 一旦生成就**永不变化**，所以走数据库缓存（7 天，见 ``PGCR_CACHE_TTL``）
    而不用内存缓存 —— 容器重启后仍然命中，避免 /周常 /PVP 每查一次就打几十次 API。

    返回原始 JSON（顶层含 ``startingPhaseIndex``，``entries`` 为每名玩家一条）。
    失败返回 ``{}``（调用方按「无证据」处理，绝不让整张卡挂掉）。
    """
    key = str(instance_id)
    cache_key = f"pgcr:{key}"
    try:
        from core.database import get_cache, get_session, set_cache

        async with get_session() as session:
            cached = await get_cache(session, cache_key)
            if isinstance(cached, dict) and cached:
                return cached
    except Exception as exc:  # noqa: BLE001 - 缓存层坏了不能拖垮业务
        logger.warning(f"[bungie_api] PGCR 缓存读取失败 | instanceId={key} | {exc}")

    try:
        response = await _get_json(f"/Destiny2/Stats/PostGameCarnageReport/{key}/", "")
    except BungieError as exc:
        logger.warning(f"[bungie_api] PGCR 拉取失败 | instanceId={key} | {exc}")
        return {}

    if not isinstance(response, dict) or not response:
        return {}

    try:
        from core.database import get_session, set_cache

        async with get_session() as session:
            await set_cache(session, cache_key, response, ttl_seconds=PGCR_CACHE_TTL)
    except Exception as exc:  # noqa: BLE001
        logger.warning(f"[bungie_api] PGCR 缓存写入失败 | instanceId={key} | {exc}")
    return response


async def get_pgcr_roster(instance_id: str | int) -> dict[str, Any]:
    """取一局活动的**精简名单** —— 导师统计（core/sherpa.py）专用。

    与 ``get_pgcr`` 的区别：只留算导师要用的字段，且**永不过期**。

        {
          "v":      2,            # ★ 结构版本：v1 缺 membershipType / from_beginning
          "ref":    int | None,   # 变体 activityHash（无符号），用于定位「副本 + 难度」
          "spi":    int | None,   # startingPhaseIndex（**不可靠**，见下）
          "from_beginning": bool | None,  # activityWasStartedFromBeginning，判「从头」用它
          "period": str,          # 场次结束时间 ISO8601
          "dur":    float,        # 整场墙钟秒数（entries 里 activityDurationSeconds 的最大值）
          "players": {            # 已按 membershipId 合并（同一人掉线重连会有多条 entry）
              "<mid>": {"mt": int | None,       # ★ 平台，查他自己的历史必须用它
                        "completed": 0|1, "start": float, "played": float,
                        "kills": float, "deaths": float, "score": float},
          },
        }

    ⚠️ v1→v2 的变更原因（2026-10-13 实测，勿回退）：
        · v1 **丢弃了 membershipType** ⇒ 拿 PSN/Epic 的 membershipId 按 Steam 查历史
          必然得到 0 条，会被误读成「没有历史」（真实样本：一局 44 人里
          Steam 53 / PSN 1 / Epic 2）。v2 必须带 mt，且缓存键升 v2 强制重抓。
        · v1 **丢弃了 activityWasStartedFromBeginning** ⇒ 只能用不可靠的 spi 判「从头」
          （实测 checkpoint 短局 spi=0 但 from_beginning=False）。
        · v1 没有 kills/deaths/score ⇒ 无法区分真实参与与挂机。

    三个字段的真实语义（2026-10-13 实测，勿按字面猜）：
        · ``values.startSeconds``  = 该玩家**进入活动的时刻偏移**（从头在场 ≈ 0~5，
          中途加入 6183/22218）。它是**时刻**不是时长，判「中途加入」看它是否偏大。
        · ``values.timePlayedSeconds`` = 该玩家**实际在场秒数**（判「待够久」用它）。
        · ``values.completed`` = 1 只说明该成员**留到了本局结束**（长局里
          start=1h43m 中途加入的人也是 1）⇒ 不能单独证明尾王击杀。
    同一玩家多条 entry（掉线重连）合并规则：completed 取或、start 取最小、
    played / kills / deaths / score 取最大，mt 取第一条非空的。

    失败返回 ``{}``（调用方按「无证据」处理）。
    """
    key = str(instance_id)
    now = time.monotonic()
    cached = _roster_cache.get(key)
    if cached is not None and now - cached[1] < PGCR_TTL_SECONDS:
        return cached[0]

    # ★ 版本化键：v1 缓存（pgcr:roster:<iid>）永远不会被这里读到，
    #   因此不会被当成含 mt / from_beginning 的新结构使用。
    cache_key = f"pgcr:roster:v{_ROSTER_VERSION}:{key}"
    try:
        from core.database import get_cache, get_session

        async with get_session() as session:
            row = await get_cache(session, cache_key)
        if isinstance(row, dict) and row.get("v") == _ROSTER_VERSION and row.get("players"):
            _roster_cache[key] = (row, time.monotonic())
            return row
    except Exception as exc:  # noqa: BLE001 - 缓存层坏了不能拖垮业务
        logger.warning(f"[bungie_api] 名单缓存读取失败 | instanceId={key} | {exc}")

    try:
        response = await _get_json(f"/Destiny2/Stats/PostGameCarnageReport/{key}/", "")
    except BungieError as exc:
        logger.warning(f"[bungie_api] PGCR 名单拉取失败 | instanceId={key} | {exc}")
        return {}

    def _val(vals: dict[str, Any], name: str) -> float:
        raw = ((vals.get(name) or {}).get("basic") or {}).get("value")
        return float(raw) if isinstance(raw, (int, float)) else 0.0

    players: dict[str, dict[str, Any]] = {}
    dur = 0.0
    for entry in response.get("entries") or []:
        info = ((entry.get("player") or {}).get("destinyUserInfo") or {})
        mid = str(info.get("membershipId") or "")
        if not mid:
            continue
        vals = entry.get("values") or {}
        # ★ membershipType：查该玩家**自己的**历史必须知道平台。
        #   取不到就记 None —— 调用方必须把它当「平台未知」，不是「没有历史」。
        raw_mt = info.get("membershipType")
        mt = int(raw_mt) if isinstance(raw_mt, (int, float)) and raw_mt else None
        one = {
            "mt": mt,
            "completed": 1 if _val(vals, "completed") == 1 else 0,
            "start": _val(vals, "startSeconds"),
            "played": _val(vals, "timePlayedSeconds"),
            "kills": _val(vals, "kills"),
            "deaths": _val(vals, "deaths"),
            "score": _val(vals, "score"),
        }
        dur = max(dur, _val(vals, "activityDurationSeconds"))
        old = players.get(mid)
        if old is None:
            players[mid] = one
            continue
        # 掉线重连：completed 取或、start 取最早、其余取最大
        old["completed"] = max(old["completed"], one["completed"])
        old["start"] = min(old["start"], one["start"])
        for field in ("played", "kills", "deaths", "score"):
            old[field] = max(old[field], one[field])
        if old.get("mt") is None and one["mt"] is not None:
            old["mt"] = one["mt"]

    ref = (response.get("activityDetails") or {}).get("referenceId")
    roster = {
        "v": _ROSTER_VERSION,
        "ref": int(ref) & 0xFFFFFFFF if isinstance(ref, (int, float)) else None,
        "spi": response.get("startingPhaseIndex"),
        "from_beginning": response.get("activityWasStartedFromBeginning"),
        "period": str(response.get("period") or ""),
        "dur": dur,
        "players": players,
    }
    _roster_cache[key] = (roster, time.monotonic())
    try:
        from core.database import get_session, set_cache

        async with get_session() as session:
            # ttl=None = 永不过期：PGCR 一旦生成永不变化
            await set_cache(session, cache_key, roster, ttl_seconds=None)
    except Exception as exc:  # noqa: BLE001
        logger.warning(f"[bungie_api] 名单缓存写入失败 | instanceId={key} | {exc}")
    return roster


async def get_activity_history(
    membership_type: int,
    membership_id: str,
    character_ids: list[str],
    access_token: str = "",
    mode: int | None = MODE_RAID,
    max_pages: int = 0,
    stop_before: str = "",
    natural_end_out: dict[str, Any] | None = None,
) -> list[dict[str, Any]]:
    """拉取玩家（跨全部角色）的活动历史原始条目。

    mode=None 时不带 mode 过滤（全模式）——用于补充抓取未被活动模式标记的条目。
    count 固定 PAGE_SIZE=250，翻页取到底（页数上限 MAX_HISTORY_PAGES，短页即停）。

    max_pages：覆盖单角色页数上限（0=用默认）。/热力图 12 个月需要更深的翻页。
    stop_before：ISO 日期（如 "2025-09-23"）——条目按新→旧返回，整页都早于该日期
    就提前停翻（12 个月窗口没必要把玩家的 2020 年历史也拉下来）。
    natural_end_out：可选出参（dict）。填 ``{"reached_end": bool}`` —— 是不是
    **每一个**（角色 × 模式）流都翻到了历史真正的底（最后一页是短页）。
    导师判定要靠它区分「他压根没打过更早的」和「我们没翻到」（2026-10-13 六次修订）。

    每条目形如：
        {
          "period": "2024-06-10T14:22:33Z",
          "activityDetails": {"directorActivityHash": 123..., ...},
          "values": {"completed": {"basic": {"value": 1}}, "activityDurationSeconds": {...}},
        }
    这里只做「拉全 + 轻整理」，难度归属 / 聚合统计在 activity_catalog 里做 ——
    那边要和 Manifest 的定义对齐，放在离数据近的地方。
    """
    client = bungie_oauth._get_client()
    entries: list[dict[str, Any]] = []
    page_cap = max_pages if max_pages and max_pages > 0 else MAX_HISTORY_PAGES
    def _page_ends_scan(activities: list[Any]) -> bool:
        """这一页是不是「最后一页」—— 短页，或整页都早于 stop_before。

        条目按新 → 旧排序，所以**短页之后的页必然为空**，可以直接停。
        """
        if len(activities) < PAGE_SIZE:
            return True
        if stop_before:
            periods = [
                str(a.get("period") or "")[:10]
                for a in activities
                if isinstance(a, dict)
            ]
            if periods and min(periods) < stop_before:
                return True
        return False

    async def _fetch_page(
        character_id: str, page: int
    ) -> tuple[int, list[dict[str, Any]]]:
        """拉单页。失败抛给 gather 兜底；429 / ErrorCode=36 在这里触发全局降级。

        ⚠️ character_id 必须作参数传进来：本函数是 get_activity_history 的**内层函数**，
        拿不到 _fetch_character 的形参（写进闭包会 NameError，而 py_compile 抓不到）。
        """
        # ⚠️ 路径勘误（2026-09-22 实测定论）：正确路径是 .../Stats/Activities/
        # **不带页号路径段**，翻页走 query 参数 page=N —— 页号写进路径
        # （ .../Activities/0/）或漏掉 /Stats 段，Bungie 都返回 404 XML 错误页。
        mode_q = f"&mode={mode}" if mode is not None else ""
        path = (
            f"/Destiny2/{membership_type}/Account/{membership_id}"
            f"/Character/{character_id}/Stats/Activities/"
            f"?count={PAGE_SIZE}{mode_q}&page={page}"
        )
        # 全局信号量：全进程同时在飞的活动历史请求 ≤ _HISTORY_CONCURRENCY
        async with _HISTORY_SEMAPHORE:
            _history_note_inflight(1)
            try:
                response = await _get_json(path, access_token)
            except BungieError as exc:
                if exc.status == 429 or exc.error_code == _EC_THROTTLE:
                    _history_throttle_down(exc)
                raise
            finally:
                _history_note_inflight(-1)
        return page, list(response.get("activities") or [])

    async def _fetch_character(character_id: str) -> tuple[list[dict[str, Any]], int, float, bool]:
        """拉**单个角色**的全部页：首页串行探底，其余**按波次并发**。

        返回 (该角色条目, 翻页数, 耗时ms, 是否翻到自然底)。异常向上抛给 gather 统一兜底。

        ⚠️ 为什么不是「首页拿 totalResults 算总页数」：2026-09-26 实测响应体**只有**
        `activities` 一个字段（`report_totalres.txt`：顶层字段 = ['activities']，
        totalResults = None）。没有总数 ⇒ 只能**探测**：并发拉一批页，遇到短页
        （或整页早于 stop_before）就说明后面没有了，停。

        ⚠️ 最后一个是「到底」标志，**两条返回路径都必须给齐 4 个值**：
        首页失败的那条 early-return 曾经只返回 3 个（2026-10-13 实测 ValueError），
        使 gather 处的 4 元解包抛 ValueError，把**整个玩家**的历史证据一起报废
        （该角色的错升级成了全玩家的 history_fail）⇒ 槽位证据全变 UNVERIFIABLE。
        """
        pages: dict[int, list[dict[str, Any]]] = {}
        started = time.perf_counter()

        # ---- 第 0 页：串行拉，用它判断这个角色到底值不值得继续翻 ----
        try:
            _, activities = await _fetch_page(character_id, 0)
        except BaseException as exc:  # noqa: BLE001
            logger.warning(
                f"[bungie_api] 活动历史 | 角色={character_id} | mode={mode} | "
                f"首页拉取失败，跳过该角色 | {type(exc).__name__}: {exc}"
            )
            # 第 4 个值 False：这个角色没拉全 ⇒ 整个玩家不能算「翻到底」
            # （其余角色的数据仍然有效，只是 reached_end 会被置 False）
            return [], 0, (time.perf_counter() - started) * 1000, False
        pages[0] = activities
        waves = 0
        # 是否翻到了历史**真正的底**：触发停翻的那一页是「短页」⇒ 后面必然没有条目。
        # ⚠️ 与「整页早于 stop_before 而停」严格区分：后者只是**够深了**，后面还有没有
        #    并不知道 ⇒ 不能当「到底」用。导师判定要靠它把「他压根没打过更早的」
        #    和「我们没翻到」分开（2026-10-13 六次修订）。
        ended_natural = len(activities) < PAGE_SIZE

        if not _page_ends_scan(activities):
            next_page = 1
            while next_page < page_cap:
                wave = list(range(next_page, min(next_page + _HISTORY_CONCURRENCY, page_cap)))
                waves += 1
                results = await asyncio.gather(
                    *(_fetch_page(character_id, p) for p in wave), return_exceptions=True
                )
                stop_here = False
                stop_by_short = False
                for page_no, res in zip(wave, results):
                    if isinstance(res, BaseException):
                        # 单页失败只丢这一页，其余页照常出数据
                        logger.warning(
                            f"[bungie_api] 活动历史 | 角色={character_id} | mode={mode} | "
                            f"页={page_no} 拉取失败，丢弃该页 | {type(res).__name__}: {res}"
                        )
                        continue
                    _, acts = res
                    pages[page_no] = acts
                    if _page_ends_scan(acts):
                        stop_here = True
                        if len(acts) < PAGE_SIZE:
                            stop_by_short = True
                if stop_here:
                    ended_natural = stop_by_short
                    break
                next_page = wave[-1] + 1

        # ⚠️ 必须按 page 升序拼接 —— 与改动前的串行顺序**逐条一致**
        char_entries: list[dict[str, Any]] = []
        for page_no in sorted(pages):
            for activity in pages[page_no]:
                if not isinstance(activity, dict):
                    continue
                # ⚠️ Bungie 的响应条目里**没有** characterId（角色只体现在请求路径上），
                #    但 /生涯 的「职业明细」需要按角色分桶聚合 ⇒ 这里补一个。
                #    用 setdefault 而不是直接赋值：万一将来 Bungie 自己加了这个字段，
                #    以它的为准。对 raid/dungeon/gambit 是无副作用的增量字段。
                activity.setdefault("characterId", str(character_id))
                char_entries.append(activity)
        elapsed = (time.perf_counter() - started) * 1000
        logger.info(
            f"[bungie_api] 活动历史 | 角色={character_id} | mode={mode} | "
            f"翻页={len(pages)} | 波次={waves} | 条目={len(char_entries)} | "
            f"到底={ended_natural} | 耗时={elapsed:.0f}ms"
        )
        return char_entries, len(pages), elapsed, ended_natural

    # 角色间并发（页内并发）。return_exceptions=True：单个角色失败只丢该角色，
    # 其余角色照常出数据 —— 与原来「整函数抛异常」的降级语义保持一致地更宽容。
    _history_maybe_restore()  # 距上次限流降级满 10 分钟 → 并发恢复回初始值
    _history_reset_peak()
    started = time.perf_counter()
    results = await asyncio.gather(
        *(_fetch_character(cid) for cid in character_ids),
        return_exceptions=True,
    )
    total_ms = (time.perf_counter() - started) * 1000
    # ⚠️ gather 按入参顺序返回 ⇒ entries 的拼接顺序与改动前**完全一致**
    #    （角色1全部页 → 角色2全部页 → …），下游按角色分桶/按时间排序都不受影响。
    stream_flags: list[bool] = []
    for character_id, res in zip(character_ids, results):
        if isinstance(res, BaseException):
            logger.warning(
                f"[bungie_api] 活动历史 | 角色={character_id} | mode={mode} | "
                f"拉取失败，跳过该角色 | {type(res).__name__}: {res}"
            )
            stream_flags.append(False)  # 该角色没拉全 ⇒ 不能算「到底」
            continue
        char_entries, pages_used, elapsed, ended_natural = res
        entries.extend(char_entries)
        stream_flags.append(bool(ended_natural))
    if natural_end_out is not None:
        # 每一个（角色 × 本模式）流都翻到了底，才算「这份历史是完整的」。
        natural_end_out["reached_end"] = bool(stream_flags) and all(stream_flags)
        natural_end_out["streams"] = len(stream_flags)
    logger.info(
        f"[bungie_api] 活动历史拉取完成 | mode={mode} | 角色={len(character_ids)} | "
        f"条目={len(entries)} | 到底={natural_end_out.get('reached_end') if natural_end_out is not None else '-'} | "
        f"耗时={total_ms:.0f}ms | 并发上限={_HISTORY_CONCURRENCY} | "
        f"在飞峰值={_HISTORY_PEAK}"
    )
    return entries
