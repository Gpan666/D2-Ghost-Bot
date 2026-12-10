# -*- coding: utf-8 -*-
"""机灵大哥 · Bungie 图片本地缓存（图标 / 武器截图）。

为什么需要它
------------
容器**渲染时不联网**：`core/img_renderer.py` 会把 http(s) 子资源一律 abort
（既因为容器出网慢/不稳，也因为渲染卡在等图会让 /武器 超时）。
所以卡片里所有图片都必须**提前落盘**，模板用 `file://` 引用。

⚠️ 由此引出一个硬约束：渲染器必须让**页面本身**是 file:// 文档
（`page.goto(file://…)`），否则 Chromium 会以「Not allowed to load local
resource」拒载 file:// 子资源。实测 `page.set_content()`（origin=about:blank）
下 file:// 图片 100% 加载失败，加 `--allow-file-access-from-files` 也无效。
详见 `core/img_renderer._render_once()` 的注释。

缓存布局
--------
    {IMAGE_CACHE_DIR}/icons/<文件名>        物品 / 框架 / perk 图标
    {IMAGE_CACHE_DIR}/screenshots/<文件名>  通用截图（历史遗留，新代码用 weapons/）
    {IMAGE_CACHE_DIR}/activities/<文件名>   副本封面（pgcrImage）
    {IMAGE_CACHE_DIR}/emblems/<文件名>      玩家徽章（名片背景）
    {IMAGE_CACHE_DIR}/items/<文件名>        商人售卖物品图标
    {IMAGE_CACHE_DIR}/records/<文件名>      称号证章图标
    {IMAGE_CACHE_DIR}/seasons/<文件名>      赛季海报
    {IMAGE_CACHE_DIR}/weapons/<文件名>      武器截图（顶部 banner）

文件名 = URL 路径的最后一段。Bungie 的图标与截图都是按 hash 命名的
（如 `.../icons/3c9e0a4d….png`），因此天然去重，不需要额外算哈希。

设计约束（这几条都是「宁可少一张图，也别把卡片搞挂」）
------------------------------------------------------
1. **绝不抛异常**。拿不到图只是少一张图，调用方拿到 None 就回退首字徽标；
   任何一张图失败都不允许影响卡片渲染。
2. **已存在且大小 > 0 即命中缓存**，不重复下载。同一个 perk 图标常在一张卡里
   出现多次，`ensure_many` 内部也先去重，避免同一 URL 打两遍。
3. **并发上限 8**。NAS 是低功耗小机器，几十个并发连接会把 socket 与内存打满。
4. **超时 15 秒、失败重试 1 次**（共 2 次尝试），仍失败返回 None。
5. **先写 `.part` 再原子改名**。否则「下到一半进程被杀」会留下一个半截文件，
   下次因为「存在且非空」被当成缓存命中，于是永远是一张坏图。
6. 内容类型做一次轻校验：Bungie 在鉴权/参数异常时会返回 200 + HTML 错误页，
   若直接落盘成 `.png`，Chromium 那边表现为「图片加载失败」而**没有任何提示**。
"""

from __future__ import annotations

import asyncio
import hashlib
import os
import re
from pathlib import Path

import httpx
from nonebot.log import logger

from core import config

# ---- 常量 -----------------------------------------------------------------
KIND_ICONS = "icons"
KIND_SCREENSHOTS = "screenshots"
# 活动封面（副本 pgcrImage 等），与武器截图分开目录，便于单独清理
KIND_ACTIVITIES = "activities"
# 玩家徽章（emblem secondaryIcon，卡片顶部名片背景用）
KIND_EMBLEMS = "emblems"
# 商人售卖物品图标（/老九 等），与通用 icon 分开目录
KIND_ITEMS = "items"
# 称号证章（/称号）—— Record 侧图标单独一处，便于区分「称号缺图」与「普通物品缺图」
KIND_RECORDS = "records"
# 赛季海报（/生涯 赛季历程）—— DestinySeasonDefinition.backgroundImagePath
KIND_SEASONS = "seasons"
# 武器截图（/武器 顶部 banner）—— 与其它截图分开目录，便于单独清理/预热
KIND_WEAPONS = "weapons"
VALID_KINDS: frozenset[str] = frozenset(
    {
        KIND_ICONS,
        KIND_SCREENSHOTS,
        KIND_ACTIVITIES,
        KIND_EMBLEMS,
        KIND_ITEMS,
        KIND_RECORDS,
        KIND_SEASONS,
        KIND_WEAPONS,
    }
)

# 单次请求超时（秒）；连接、读、写、池等待都用它
DOWNLOAD_TIMEOUT = 15.0
# 总共尝试次数：首次 + 重试 1 次
MAX_ATTEMPTS = 2
# 并发上限：太大的话 NAS 上容易把连接数/内存打满
MAX_CONCURRENCY = 8

# Bungie 静态资源的基地址。与 manifest_db.CONTENT_BASE_URL 同源；
# 这里刻意独立写一份并注明来源，避免 core 内部模块互相 import 造成循环依赖。
CDN_BASE = "https://www.bungie.net"

# 文件名安全白名单：只允许字母数字与 . _ -，防止 rel_path 里混进 ../ 之类做路径穿越
_SAFE_NAME = re.compile(r"[^A-Za-z0-9._-]")
_IMAGE_EXT = (".png", ".jpg", ".jpeg", ".webp", ".gif", ".bmp", ".svg")


def cache_dir(kind: str) -> Path:
    """返回某一类的缓存目录（顺带建好）。kind 非法时抛 ValueError（内部调用保证不会传错）。"""
    if kind not in VALID_KINDS:
        raise ValueError(f"未知的图片类别：{kind!r}（应为 {sorted(VALID_KINDS)} 之一）")
    target = config.IMAGE_CACHE_DIR / kind
    target.mkdir(parents=True, exist_ok=True)
    return target


def _filename(relative_path: str, disambiguate: bool = False) -> str | None:
    """从 Bungie 的相对路径里取文件名并做安全清洗。

    ``/common/destiny2_content/icons/abc.png?v=2`` -> ``abc.png``
    取不到（空串、只有目录、清洗后为空）时返回 None。

    ``disambiguate=True`` 会在扩展名前插入**完整相对路径的短哈希**。为什么需要它：
    只看「最后一段」会让不同目录下的同名文件互相覆盖 —— 实测
    ``.../preview/season14/item0-highres.jpg`` 与 ``.../season15/item0-highres.jpg``
    会落到同一个 ``item0-highres.jpg``，S15 的海报就会变成 S14 的（串图）。
    默认关闭，避免影响既有缓存的文件名（其余类别都是 hash 命名，本来就不会撞）。
    """
    path = (relative_path or "").split("?")[0].split("#")[0]
    name = path.rstrip("/").rsplit("/", 1)[-1]
    name = _SAFE_NAME.sub("", name)
    # 去掉开头的点，避免产出 ``.part`` 之类的隐藏文件
    name = name.lstrip(".")
    if not name:
        return None
    if disambiguate:
        digest = hashlib.sha1(path.encode("utf-8")).hexdigest()[:8]
        stem, dot, suffix = name.rpartition(".")
        name = f"{stem}.{digest}.{suffix}" if dot else f"{name}.{digest}"
    return name


def _full_url(relative_path: str) -> str | None:
    """拼出完整 URL。已经是绝对 URL 的原样返回（容错，避免未来数据形态变化时炸掉）。"""
    path = (relative_path or "").strip()
    if not path:
        return None
    if path.startswith(("http://", "https://")):
        return path
    if path.startswith("//"):
        return f"https:{path}"
    return CDN_BASE + (path if path.startswith("/") else f"/{path}")


def _is_usable_extension(path: Path) -> bool:
    """扩展名看着像图片才收 —— 挡掉明显不是静态资源的情况。"""
    return path.suffix.lower() in _IMAGE_EXT


def _looks_like_image(content_type: str, body_len: int) -> bool:
    """内容类型轻校验。

    没有 Content-Type 时放行（只看长度）；有的话必须是 image/* ——
    Bungie 异常时会返回 200 + text/html 错误页，那种东西落盘成 .png
    只会让后续排查变得莫名其妙。
    """
    if body_len <= 0:
        return False
    kind = (content_type or "").split(";")[0].strip().lower()
    if not kind:
        return True
    return kind.startswith("image/")


async def _download_once(
    client: httpx.AsyncClient, url: str, dest: Path, api_key: str
) -> bool:
    """单次尝试：流式写 ``.part`` 再原子改名。成功返回 True。

    ⚠️ 2026-09-22 实测：Bungie CDN 对**同一条 URL**会按请求形态返回不同编码的
    同图（缓冲读取拿到 408606B、流式拿到 361578B，两者都是合法 720×405 PNG）。
    这不是本模块的缺陷，所以缓存文件名用**路径哈希**而非内容哈希 —— 键稳定，
    CDN 给哪个变体都落在同一个文件上。别因为「两次下载字节不同」去改这里的逻辑。
    """
    headers = {"X-API-Key": api_key} if api_key else {}
    part = dest.with_name(f"{dest.name}.part{os.getpid()}")
    try:
        async with client.stream("GET", url, headers=headers) as response:
            response.raise_for_status()
            content_type = response.headers.get("Content-Type") or ""
            written = 0
            with open(part, "wb") as handle:
                async for chunk in response.aiter_bytes(1 << 16):
                    handle.write(chunk)
                    written += len(chunk)
            if not _looks_like_image(content_type, written):
                logger.warning(
                    f"[image_cache] 响应不像图片，丢弃 | url={url[:120]} | "
                    f"content-type={content_type or '空'} | bytes={written}"
                )
                return False
        os.replace(part, dest)
        return True
    except Exception as exc:  # noqa: BLE001 - 下载失败一律不抛，交给上层决定重试
        logger.warning(
            f"[image_cache] 下载失败：{type(exc).__name__}: {exc} | url={url[:120]}"
        )
        return False
    finally:
        # 失败路径下把半截文件清掉，避免污染缓存
        if part.exists():
            try:
                part.unlink()
            except OSError:
                pass


async def _fetch(
    client: httpx.AsyncClient,
    semaphore: asyncio.Semaphore,
    relative_path: str,
    kind: str,
    api_key: str,
    disambiguate: bool = False,
) -> str | None:
    """下载并返回本地绝对路径；失败返回 None（不抛）。"""
    url = _full_url(relative_path)
    name = _filename(relative_path, disambiguate)
    if not url or not name:
        return None

    try:
        dest = cache_dir(kind) / name
    except ValueError:
        return None

    if not _is_usable_extension(dest):
        # 扩展名不认识时不猜，直接放弃（这类路径在 Manifest 里没见过，
        # 真出现说明数据形态变了，静默跳过比落一个怪文件更好）。
        logger.debug(f"[image_cache] 跳过非图片扩展名 | path={relative_path[:120]}")
        return None

    async with semaphore:
        for attempt in range(1, MAX_ATTEMPTS + 1):
            if await _download_once(client, url, dest, api_key):
                return str(dest)
            if attempt < MAX_ATTEMPTS:
                logger.debug(f"[image_cache] 重试第 {attempt} 次 | url={url[:120]}")
    return None


async def ensure_many(
    relative_paths: list[str], kind: str, disambiguate: bool = False
) -> dict[str, str]:
    """批量确保图片可用，返回 ``{相对路径: 本地绝对路径}``。

    只包含**成功**的条目；失败的调用方拿不到键，回退首字徽标即可。
    入参里的 None / 空串 / 重复项都会被安静跳过。

    ``disambiguate=True`` 时缓存文件名会带上相对路径的短哈希，避免不同目录下的
    同名文件互相覆盖（见 ``_filename`` 的说明）。只在确实会撞的类别上开。
    """
    if kind not in VALID_KINDS:
        logger.warning(f"[image_cache] ensure_many 收到未知类别 {kind!r}，已忽略")
        return {}

    # 去重保序：同一张图标常被多个 perk 引用，没必要请求两次
    unique: list[str] = []
    seen: set[str] = set()
    for raw in relative_paths or []:
        path = (raw or "").strip()
        if not path or path in seen:
            continue
        seen.add(path)
        unique.append(path)

    result: dict[str, str] = {}
    cached: dict[str, str] = {}
    to_download: list[str] = []
    for path in unique:
        name = _filename(path, disambiguate)
        target = (config.IMAGE_CACHE_DIR / kind / name) if name else None
        # 已存在且非空 == 上次已经下好了，直接用
        if target is not None and target.is_file() and target.stat().st_size > 0:
            cached[path] = str(target)
        else:
            to_download.append(path)

    logger.info(
        f"[image_cache] 待下载 {len(relative_paths or [])} 张 | 已缓存 {len(cached)} 张 "
        f"| 需下载 {len(to_download)} 张"
    )
    result.update(cached)
    if not to_download:
        return result

    api_key = config.bungie_api_key()
    semaphore = asyncio.Semaphore(MAX_CONCURRENCY)
    timeout = httpx.Timeout(DOWNLOAD_TIMEOUT)
    async with httpx.AsyncClient(timeout=timeout, follow_redirects=True) as client:
        tasks = [
            _fetch(client, semaphore, path, kind, api_key, disambiguate)
            for path in to_download
        ]
        # return_exceptions=True 是双保险：_fetch 内部已经全捕获，这里再兜一层，
        # 保证「一张图炸掉」永远不会演变成「整张卡片炸掉」。
        outcomes = await asyncio.gather(*tasks, return_exceptions=True)

    failed = 0
    for path, outcome in zip(to_download, outcomes):
        if isinstance(outcome, BaseException) or not outcome:
            failed += 1
            continue
        result[path] = str(outcome)
    if failed:
        logger.info(
            f"[image_cache] 完成 | 成功 {len(result)} 张（其中缓存 {len(cached)} 张）"
            f" | 失败 {failed} 张（对应图片将回退首字徽标）"
        )
    else:
        logger.info(f"[image_cache] 完成 | 全部可用，共 {len(result)} 张")
    return result


async def ensure_icon(relative_path: str) -> str | None:
    """确保某个**图标**在本地；失败（含空路径）返回 None。"""
    mapping = await ensure_many([relative_path] if relative_path else [], KIND_ICONS)
    return mapping.get(relative_path)


async def ensure_screenshot(relative_path: str) -> str | None:
    """确保某张**武器截图**在本地；失败（含空路径）返回 None。"""
    mapping = await ensure_many(
        [relative_path] if relative_path else [], KIND_SCREENSHOTS
    )
    return mapping.get(relative_path)


async def ensure_activity_image(relative_path: str) -> str | None:
    """确保某张**活动封面**（副本 pgcrImage）在本地；失败（含空路径）返回 None。

    落 data/images/activities/，文件名取相对路径最后一段 —— 天然按文件名去重：
    同一副本的普通/大师变体共用同一张 pgcrImage，只有第一个变体会真正下载。
    """
    mapping = await ensure_many(
        [relative_path] if relative_path else [], KIND_ACTIVITIES
    )
    return mapping.get(relative_path)


async def ensure_emblem(relative_path: str) -> str | None:
    """确保某张**玩家徽章**（secondaryIcon，名片背景）在本地；失败返回 None。

    落 data/images/emblems/。
    """
    mapping = await ensure_many(
        [relative_path] if relative_path else [], KIND_EMBLEMS
    )
    return mapping.get(relative_path)


async def ensure_item(relative_path: str) -> str | None:
    """确保某个**售卖物品图标**在本地；失败返回 None。

    落 data/images/items/。
    """
    mapping = await ensure_many(
        [relative_path] if relative_path else [], KIND_ITEMS
    )
    return mapping.get(relative_path)


async def ensure_record(relative_path: str) -> str | None:
    """确保某个**称号证章图标**在本地；失败（含空路径）返回 None。

    落 data/images/records/。称号图标多数来自
    ``DestinyRecordDefinition.displayProperties.icon``，少数退回展示节点图标
    （见 gear_catalog._build_title_catalog）。
    """
    mapping = await ensure_many(
        [relative_path] if relative_path else [], KIND_RECORDS
    )
    return mapping.get(relative_path)


async def ensure_season(relative_path: str) -> str | None:
    """【已弃用】请改用 :func:`ensure_season_art`。

    保留仅为兼容旧探针脚本。它会委托到 ``ensure_season_art``，从而与正式链路
    使用**同一套**缓存文件名 —— 绝不能在这里另起一套命名，否则同一张图会在
    seasons/ 下留两份（这正是 2026-09-22 排查到的「同名两副本、字节不同」现场）。
    """
    return await ensure_season_art(relative_path)


def season_art_kind(relative_path: str) -> str:
    """赛季图按路径前缀选缓存目录：``/common/`` 走 icons，其余走 seasons。"""
    path = (relative_path or "").strip()
    return KIND_ICONS if path.startswith("/common/") else KIND_SEASONS


# ---------------------------------------------------------------------------
# 纯 Python 读图片像素尺寸（不引入 Pillow）—— 卡片按真实宽高比决定排版
# ---------------------------------------------------------------------------
def image_size(path: str | Path) -> tuple[int, int] | None:
    """读 PNG / JPEG / GIF / WebP 的 (宽, 高)；认不出来返回 None。

    卡片需要一个「这张图是宽幅主视觉还是方形徽记」的判断，而 Manifest 只给相对路径、
    不给尺寸。与其按字段猜，不如读一下文件头 —— 只读前若干字节，代价可以忽略。
    """
    try:
        with open(path, "rb") as handle:
            head = handle.read(32)
            if head[:8] == b"\x89PNG\r\n\x1a\n":
                return (int.from_bytes(head[16:20], "big"), int.from_bytes(head[20:24], "big"))
            if head[:6] in (b"GIF87a", b"GIF89a"):
                return (int.from_bytes(head[6:8], "little"), int.from_bytes(head[8:10], "little"))
            if head[:4] == b"RIFF" and head[8:12] == b"WEBP":
                # VP8X / VP8L / VP8（三种子格式的尺寸位置各不相同）
                handle.seek(12)
                chunk = handle.read(10)
                if chunk[:4] == b"VP8X":
                    w = int.from_bytes(chunk[4:7], "little") + 1
                    h = int.from_bytes(chunk[7:10], "little") + 1
                    return (w, h)
                handle.seek(0)
                data = handle.read(64 * 1024)
                pos = data.find(b"\x9d\x01\x2a")
                if pos > 0 and pos + 7 <= len(data):
                    w = int.from_bytes(data[pos + 3 : pos + 5], "little") & 0x3FFF
                    h = int.from_bytes(data[pos + 5 : pos + 7], "little") & 0x3FFF
                    return (w, h)
                return None
            if head[:2] != b"\xff\xd8":
                return None
            # JPEG：顺 SOI 段链找 SOFn（0xC0~0xCF，跳过 0xC4/0xC8/0xCC）
            handle.seek(2)
            while True:
                marker = handle.read(2)
                if len(marker) < 2 or marker[0] != 0xFF:
                    return None
                code = marker[1]
                if code in (0xD8, 0xD9) or 0xD0 <= code <= 0xD7:
                    continue
                length_bytes = handle.read(2)
                if len(length_bytes) < 2:
                    return None
                length = int.from_bytes(length_bytes, "big")
                if 0xC0 <= code <= 0xCF and code not in (0xC4, 0xC8, 0xCC):
                    body = handle.read(5)
                    if len(body) < 5:
                        return None
                    return (
                        int.from_bytes(body[3:5], "big"),
                        int.from_bytes(body[1:3], "big"),
                    )
                handle.seek(length - 2, 1)
    except (OSError, ValueError):
        return None
    return None


def is_wide_art(path: str | Path, threshold: float = 1.7) -> bool:
    """宽幅主视觉（16:9 = 1.78、季票头图 2.28）→ True；方形徽记 / 读不出来 → False。

    阈值取 1.7：实测宽幅素材是 1.78（720×405 / 1920×1080）和 2.28（246×108），
    而 S10/S11 展示节点图是 1.65、方形徽记是 1.00。
    """
    size = image_size(path)
    if not size or size[1] <= 0:
        return False
    return (size[0] / size[1]) >= threshold


async def ensure_season_art(relative_path: str) -> str | None:
    """确保**任意一种**赛季图（背景/宣传/季票头图/图标）在本地；失败返回 None。

    这是赛季图的**唯一正式入口**。传进来的 ``art`` 由 ``manifest_db`` 按优先级选好，
    赛季图的真实出处共有四种（2026-09-22 实测，**每个赛季都至少命中一种**）：
    ① ``backgroundImagePath``（S08/09、S16~S28，宽幅背景原图，最好）；
    ② ``preview.images[].highResImage``（S13~S15，1920×1080 宣传图）；
    ③ ``uiItemDisplayStyle == 'ui_display_style_set_container'`` 的季票头图
       （S10~S12，246×108，在 ``DestinyInventoryItemDefinition`` 里）；
    ④ 展示节点 / 物品定义的 ``displayProperties.icon``（兜底）。
    所以「没有图的赛季」不存在 —— 取不到只可能是链路写错了，不该用占位图糊弄。

    与旧 ``ensure_season`` 的区别：① 自动按路径前缀分目录（``/common/`` 走 icons，
    其余走 seasons），调用方不必关心图来自哪个字段；② 对 ``seasons`` 类别开启
    ``disambiguate`` —— 赛季宣传图在不同赛季目录下**同名**
    （``season14/item0-highres.jpg`` vs ``season15/item0-highres.jpg``），
    不区分就会串图。

    为什么只在 ``seasons`` 开：走 ``icons`` 的图（S10–S12 的季票头图）文件名本身
    就是内容哈希，天然唯一；给它加路径哈希反而多存一份、且与其它卡片用的图标缓存
    不共用。谁真会撞，谁才开。

    返回本地绝对路径，供模板 ``Path(...).as_uri()`` 使用。
    """
    path = (relative_path or "").strip()
    if not path:
        return None
    kind = season_art_kind(path)
    mapping = await ensure_many(
        [path], kind, disambiguate=(kind == KIND_SEASONS)
    )
    return mapping.get(path)


async def ensure_weapon_screenshot(relative_path: str) -> str | None:
    """确保某张**武器截图**在本地；失败返回 None。

    落 data/images/weapons/（与活动截图 activities/ 分开，便于单独预热/清理）。
    """
    mapping = await ensure_many(
        [relative_path] if relative_path else [], KIND_WEAPONS
    )
    return mapping.get(relative_path)


def cache_stats() -> dict[str, int]:
    """给运维/自检看的缓存规模快照：``{子目录: 文件数}``。"""
    stats: dict[str, int] = {}
    for kind in sorted(VALID_KINDS):
        directory = config.IMAGE_CACHE_DIR / kind
        stats[kind] = (
            sum(1 for item in directory.iterdir() if item.is_file())
            if directory.is_dir()
            else 0
        )
    return stats


# ---------------------------------------------------------------------------
# 命令行自测：不依赖 QQ、不依赖 Manifest，直接下两张固定图
# ---------------------------------------------------------------------------
def _main(argv: list[str] | None = None) -> int:
    import argparse
    import json

    parser = argparse.ArgumentParser(description="图片缓存自检")
    parser.add_argument(
        "--path",
        default="/common/destiny2_content/icons/1e0e4a3b1b0d4b1e9a3d5f3d4c2b1a0e.png",
        help="要下载的相对路径（默认一个大概率不存在的样例，用于验证失败不抛异常）",
    )
    parser.add_argument("--kind", default=KIND_ICONS, choices=sorted(VALID_KINDS))
    parser.add_argument("--stats", action="store_true", help="只打印缓存规模")
    args = parser.parse_args(argv)

    if args.stats:
        print(json.dumps(cache_stats(), ensure_ascii=False, indent=2))
        return 0

    print(f"缓存目录 : {config.IMAGE_CACHE_DIR}")
    print(f"API Key  : {'已配置' if config.bungie_api_key() else '缺失（下载大概率 401）'}")

    async def _run() -> int:
        local = await ensure_many([args.path], args.kind)
        print(f"结果     : {local}")
        print(f"缓存规模 : {cache_stats()}")
        # 这个 CLI 是「探活」用的：失败也返回 0，让人看输出而不是看退出码
        return 0

    return asyncio.run(_run())


if __name__ == "__main__":
    try:
        import sys

        sys.stdout.reconfigure(encoding="utf-8")  # type: ignore[union-attr]
    except Exception:  # pragma: no cover
        pass
    raise SystemExit(_main())
