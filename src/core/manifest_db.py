# -*- coding: utf-8 -*-
"""机灵大哥 · Bungie Manifest 本地库（下载 / 解压 / 建索引 / 查询）。

Manifest 是什么
---------------
Bungie 官方发布的「游戏全部静态数据」快照：武器、护甲、Perk、活动、掉落表……
线上接口 ``GET /Platform/Destiny2/Manifest/`` **只给索引**，真正的数据在一个
``.content`` 文件里。这个 ``.content`` 其实是个 **ZIP**，解压后是一个 SQLite：

    world_sql_content_xxx.content      ZIP，约 150~250 MB
      └── world_sql_content_xxx        SQLite，约 600~800 MB
            └── 表 DestinyInventoryItemDefinition(id INTEGER PRIMARY KEY, json TEXT)

``id`` = 物品 hash，``json`` = 该物品的完整定义
（displayProperties / itemType / inventory.tierTypeName / defaultDamageType …）。

为什么还要自己建一张索引表
--------------------------
``/武器 隼月`` 这类指令要按**名称模糊匹配**。如果直接在
``DestinyInventoryItemDefinition`` 上做
``json_extract(json,'$.displayProperties.name') LIKE '%隼月%'``，
会退化成全表扫描：60 万行 × 每行 5~20 KB JSON ≈ 每次查询解析数 GB 文本，
耗时可达几十秒，足以把事件循环拖死。

因此下载完成后额外建一张**窄表** ``item_name_index``（只留名称 + 展示用得到的
几个字段，约 40 MB）。查询时先在这张表上跑 LIKE（几十毫秒），再回原表按 id 取
完整定义。**原表 `DestinyInventoryItemDefinition` 始终是唯一数据源**，
索引表只是它的派生，删掉后重跑一次下载即可重建。

为什么重活要丢到线程里
----------------------
下载是 IO（async 原生支持），但「解压 600 MB」和「建 60 万行索引」都是**阻塞型
CPU/磁盘操作**。若直接在事件循环里跑，机器人会在这几分钟内完全无法响应 QQ 推送。
所以这两步统一走 ``asyncio.to_thread()``，事件循环始终保持可响应。

磁盘占用：``MANIFEST_DIR`` 需预留约 1.5 GB
（下载中的 zip + 解压出的 SQLite + 索引表）。
"""

from __future__ import annotations

import asyncio
import json
import os
import re
import shutil
import sqlite3
import zipfile
from collections.abc import AsyncIterator, Iterable, Sequence
from contextlib import asynccontextmanager
from datetime import datetime, timezone
from pathlib import Path

import aiosqlite
import httpx

from core import config

# ---------------------------------------------------------------------------
# 日志：生产环境跟随 NoneBot 的 loguru（会落进 logs/ 目录）；
# 离线脚本 / 单测环境没装 nonebot2 时退化为 stdlib 日志，保证本模块可独立运行。
# 注意：所有日志一律用 f-string 预格式化，两种 logger 都能正确输出。
# ---------------------------------------------------------------------------
try:  # pragma: no cover - 取决于运行环境
    from nonebot.log import logger
except Exception:  # pragma: no cover
    import logging

    logger = logging.getLogger("jiling.manifest")

# ---------------------------------------------------------------------------
# 一、常量与路径
# ---------------------------------------------------------------------------
# 解压出来的 SQLite 固定叫这个名字（Bungie 那边的原名带版本 hash，会一直变，
# 我们归一化成一个稳定文件名，代码里就不必再猜）。
MANIFEST_DB_NAME = "world_sql_content.db"
# 元数据文件：记录本地库对应的 manifest version、语言、下载时间、条目数。
MANIFEST_META_NAME = "manifest_meta.json"

MANIFEST_DB_FILE: Path = config.MANIFEST_DIR / MANIFEST_DB_NAME
MANIFEST_META_FILE: Path = config.MANIFEST_DIR / MANIFEST_META_NAME

# 下载中的临时文件（成功后 os.replace 换名，失败则残留，下次覆盖）
_DOWNLOAD_TMP = config.MANIFEST_DIR / "world_content.zip"
_EXTRACT_TMP = config.MANIFEST_DIR / "world_sql_content.db.tmp"

# Manifest 内容文件的静态资源域名（与 API 域名不同：这里是 CDN，不需要鉴权）
CONTENT_BASE_URL = "https://www.bungie.net"

# 我们自建的派生素引表
INDEX_TABLE = "item_name_index"

# ---- 定义表名（拼进 SQL，因此必须走白名单，见 _normalize_table）----
ITEM_TABLE = "DestinyInventoryItemDefinition"
PLUG_SET_TABLE = "DestinyPlugSetDefinition"
STAT_TABLE = "DestinyStatDefinition"
STAT_GROUP_TABLE = "DestinyStatGroupDefinition"
SOCKET_CATEGORY_TABLE = "DestinySocketCategoryDefinition"
ACTIVITY_TABLE = "DestinyActivityDefinition"
RECORD_TABLE = "DestinyRecordDefinition"
# 传说护甲的套装（/护甲）：只能通过它反查「这件护甲属于哪个套装」——
# 物品定义侧**没有**指向套装的字段，只能扫 setItems 建反向索引。
SET_TABLE = "DestinyEquipableItemSetDefinition"
# 异域特性 / 套装效果的文案来源（/护甲）
SANDBOX_PERK_TABLE = "DestinySandboxPerkDefinition"

ALLOWED_DEFINITION_TABLES: frozenset[str] = frozenset(
    {
        ITEM_TABLE,
        PLUG_SET_TABLE,
        STAT_TABLE,
        STAT_GROUP_TABLE,
        SOCKET_CATEGORY_TABLE,
        "DestinySocketTypeDefinition",
        "DestinyDamageTypeDefinition",
        ACTIVITY_TABLE,
        RECORD_TABLE,
        SET_TABLE,
        SANDBOX_PERK_TABLE,
    }
)

# 单条 `IN (...)` 里最多塞多少个占位符。
# SQLite 旧版的 SQLITE_MAX_VARIABLE_NUMBER 是 999；而每个 hash 都要探
# signed + unsigned 两次 ⇒ 400 个 hash = 800 个占位符，留足余量。
_DEFINITION_CHUNK = 400


def _normalize_table(table: str) -> str:
    """校验定义表名。表名无法参数化，只能白名单 —— 这是本模块唯一的注入面。"""
    if table not in ALLOWED_DEFINITION_TABLES:
        raise ValueError(
            f"不允许查询的定义表：{table!r}；"
            f"如需扩展请加入 ALLOWED_DEFINITION_TABLES"
        )
    return table


# 同一时刻只允许一个下载任务（启动时的后台任务 + 手动 CLI 可能并发）
_DOWNLOAD_LOCK = asyncio.Lock()

# 建索引时一次性抽出的字段（single-pass：json_extract 只解析一次 JSON）
_INDEX_FIELD_PATHS = (
    "'$.displayProperties.name',"
    "'$.itemType',"
    "'$.itemTypeDisplayName',"
    "'$.inventory.tierTypeName',"
    "'$.defaultDamageType',"
    "'$.displayProperties.icon'"
)

_INDEX_INSERT_SQL = f"""
INSERT OR IGNORE INTO {INDEX_TABLE}
    (id, name, item_type_id, type_display, tier, damage_type, icon)
SELECT
    id,
    json_extract(_f, '$[0]'),
    json_extract(_f, '$[1]'),
    json_extract(_f, '$[2]'),
    json_extract(_f, '$[3]'),
    json_extract(_f, '$[4]'),
    json_extract(_f, '$[5]')
FROM (
    SELECT id, json_extract(json, {_INDEX_FIELD_PATHS}) AS _f
    FROM DestinyInventoryItemDefinition
)
WHERE json_extract(_f, '$[0]') IS NOT NULL
  AND json_extract(_f, '$[0]') <> ''
"""


class ManifestNotReady(RuntimeError):
    """本地 Manifest 尚未就绪（还没下载完，或库文件缺失）。

    调用方（插件）应当捕获它并给用户一句人话，而不是把 500 抛到 QQ 那边。
    """


# ---------------------------------------------------------------------------
# 二、hash 的正负号陷阱
# ---------------------------------------------------------------------------
# Bungie 的 item hash 是 **uint32**，但 SQLite 的 INTEGER 是 **int64/signed**，
# 而 Manifest JSON 里写出来的 hash 常常已经是**负的**（高位为 1 时溢出成负数）。
# 于是「拿一个正常写法的 hash 去查库」可能一条都查不到。统一办法：
# 查询时把 signed / unsigned 两种写法都试一遍。
_UINT32 = 0x100000000
_SIGN_BIT = 0x80000000


def to_unsigned_hash(value: int | str | None) -> int:
    """把任意写法（可能是负数）的 hash 归一化成 uint32 正整数。"""
    try:
        raw = int(value)  # type: ignore[arg-type]
    except (TypeError, ValueError):
        return 0
    return raw & (_UINT32 - 1)


def to_signed_hash(value: int | str | None) -> int:
    """把 hash 归一化成 Manifest / SQLite 里常见的 int32 有符号写法。"""
    unsigned = to_unsigned_hash(value)
    return unsigned - _UINT32 if unsigned >= _SIGN_BIT else unsigned


# ---------------------------------------------------------------------------
# 三、元数据读写
# ---------------------------------------------------------------------------
def _read_meta() -> dict:
    """读本地元数据；文件损坏或不存在都当作「没有」。"""
    try:
        with open(MANIFEST_META_FILE, encoding="utf-8") as fh:
            data = json.load(fh)
        return data if isinstance(data, dict) else {}
    except (OSError, json.JSONDecodeError):
        return {}


def _write_meta(meta: dict) -> None:
    """原子写元数据（先写 .tmp 再 replace，避免半截文件）。"""
    tmp = MANIFEST_META_FILE.with_suffix(".json.tmp")
    with open(tmp, "w", encoding="utf-8") as fh:
        json.dump(meta, fh, ensure_ascii=False, indent=2)
    os.replace(tmp, MANIFEST_META_FILE)


def manifest_db_path() -> Path | None:
    """本地 Manifest SQLite 的路径；尚未下载则返回 None。"""
    return MANIFEST_DB_FILE if MANIFEST_DB_FILE.is_file() else None


def manifest_ready() -> bool:
    """本地库是否可用（插件在查询前用它做一次快速判断，避免抛异常）。"""
    return manifest_db_path() is not None


def manifest_info() -> dict:
    """给日志 / 运维看的当前状态快照。"""
    db = manifest_db_path()
    meta = _read_meta()
    return {
        "ready": db is not None,
        "path": str(db) if db else None,
        "size_mb": round(db.stat().st_size / 1048576, 1) if db else 0.0,
        "version": meta.get("version"),
        "language": meta.get("language"),
        "downloaded_at": meta.get("downloaded_at"),
        "item_count": meta.get("item_count"),
    }


# ---------------------------------------------------------------------------
# 四、打开数据库（只读）
# ---------------------------------------------------------------------------
def _readonly_uri(path: Path) -> str:
    """构造 SQLite 只读 URI。

    用 ``as_uri()`` 而不是手工拼 ``file:`` + ``as_posix()``：Windows 上
    ``file:C:/x`` 会被 SQLite 把 ``C:`` 当成 authority 解析，必须写成
    ``file:///C:/x``；Linux 上则是 ``file:///path/to/...``。``as_uri()`` 两种平台
    都给对。
    """
    return path.as_uri() + "?mode=ro"


@asynccontextmanager
async def get_manifest_db() -> AsyncIterator[aiosqlite.Connection]:
    """异步上下文：拿到一个**只读** Manifest 连接，退出时自动关闭。

        async with get_manifest_db() as conn:
            ...

    为什么强制只读：这是 CPU/磁盘都吃紧的大库，运行期任何误写都可能让下一次
    版本比对失效。唯一需要写的是「建索引」，那一步走独立的同步函数。

    ``isolation_level=None`` = 自动提交模式，读查询不起事务（省一次 BEGIN/COMMIT）。
    """
    path = manifest_db_path()
    if path is None:
        raise ManifestNotReady(
            f"本地 Manifest 不存在：{MANIFEST_DB_FILE}。"
            "可在容器内执行 `python -m core.manifest_db` 手动下载。"
        )
    conn = await aiosqlite.connect(_readonly_uri(path), uri=True, isolation_level=None)
    try:
        yield conn
    finally:
        await conn.close()


async def _table_exists(conn: aiosqlite.Connection, name: str) -> bool:
    cursor = await conn.execute(
        "SELECT 1 FROM sqlite_master WHERE type='table' AND name = ? LIMIT 1", (name,)
    )
    return await cursor.fetchone() is not None


# ---------------------------------------------------------------------------
# 五、下载
# ---------------------------------------------------------------------------
async def fetch_manifest_metadata() -> dict:
    """向 Bungie 拉 Manifest 索引（很轻，一次 HTTP）。

    返回 ``Response`` 内容，关键字段：
        version                     —— 清单版本号（用来判断是否需要重新下载）
        mobileWorldContentPaths     —— {语言: 相对路径}，指向那个 ``.content`` ZIP

    关于 API Key：``/Destiny2/Manifest/`` 目前**不强制** ``X-API-Key``（实测无 Key
    也返回 200）；但 Bungie 随时可能收紧，而且带 Key 能避免被当成匿名流量限流。
    因此策略是「有就带，没有也照发」，只在缺失时告警 —— 不要因为一个可选凭据
    让整条数据链路瘫掉。
    """
    api_key = config.bungie_api_key()
    if not api_key:
        logger.warning(
            "[manifest] 未配置 BUNGIE_API_KEY，将以匿名身份请求 Manifest（可能被限流）"
        )

    url = f"{config.BUNGIE_API_BASE}/Destiny2/Manifest/"
    headers = {"X-API-Key": api_key} if api_key else {}
    async with httpx.AsyncClient(timeout=config.API_TIMEOUT) as client:
        response = await client.get(url, headers=headers)
    response.raise_for_status()

    payload = response.json()
    # Bungie 的响应是 HTTP 200 + 业务错误码，必须显式判定 ErrorCode
    if payload.get("ErrorCode") != 1:
        raise RuntimeError(
            "Bungie Manifest 接口返回错误："
            f"{payload.get('ErrorStatus')} / {payload.get('Message')}"
        )
    return payload.get("Response") or {}


async def _download_file(url: str, dest: Path, *, api_key: str) -> int:
    """流式下载到 ``dest``（先写 .part 再改名），返回字节数。"""
    part = dest.with_suffix(dest.suffix + ".part")
    total = 0
    last_logged = 0
    # 读超时放大到 300s：这个文件有 200 MB 左右，NAS 上跑满几分钟很正常。
    timeout = httpx.Timeout(connect=15.0, read=300.0, write=60.0, pool=15.0)
    headers = {"X-API-Key": api_key} if api_key else {}

    async with httpx.AsyncClient(timeout=timeout, follow_redirects=True) as client:
        async with client.stream("GET", url, headers=headers) as response:
            response.raise_for_status()
            declared = int(response.headers.get("Content-Length") or 0)
            with open(part, "wb") as fh:
                async for chunk in response.aiter_bytes(1 << 20):
                    fh.write(chunk)
                    total += len(chunk)
                    if total - last_logged >= 20 << 20:
                        last_logged = total
                        if declared:
                            logger.info(
                                f"[manifest] 下载中 {total / 1048576:.0f}/"
                                f"{declared / 1048576:.0f} MB"
                            )
                        else:
                            logger.info(f"[manifest] 下载中 {total / 1048576:.0f} MB")

    os.replace(part, dest)
    return total


def _extract_single_member(zip_path: Path, out_path: Path) -> str:
    """把 .content（ZIP）里唯一那个成员解出来，返回成员名。

    同步函数 —— 调用方必须用 ``asyncio.to_thread`` 包住（600 MB 的 IO）。
    取「解压后最大的那个成员」而不是 ``namelist()[0]``：ZIP 里偶尔会附带
    README / 校验文件之类的小文件，取最大的一定是真正的 SQLite。
    """
    with zipfile.ZipFile(zip_path) as archive:
        members = [name for name in archive.namelist() if not name.endswith("/")]
        if not members:
            raise RuntimeError(f"{zip_path} 是空的 ZIP，不是 Manifest 内容文件")
        member = max(members, key=lambda name: archive.getinfo(name).file_size)
        with archive.open(member) as src, open(out_path, "wb") as dst:
            shutil.copyfileobj(src, dst, 4 << 20)
    return member


def _build_index_sync(db_path: Path) -> int:
    """在已解压的 Manifest SQLite 上建 ``item_name_index``，返回条目数。

    同步函数（60 万行 INSERT…SELECT，分钟级），调用方用 ``asyncio.to_thread``。

    三个 PRAGMA 是刻意的：这是一次性批量写，不需要 WAL 的崩溃安全，也不需要
    每条语句都 fsync —— 关掉能快好几倍。库本身是刚从 ZIP 解出来的新文件，
    没有并发读者，牺牲这些安全性没有代价。
    """
    connection = sqlite3.connect(str(db_path))
    try:
        connection.execute("PRAGMA journal_mode=OFF")
        connection.execute("PRAGMA synchronous=OFF")
        connection.execute("PRAGMA temp_store=MEMORY")

        present = connection.execute(
            "SELECT 1 FROM sqlite_master "
            "WHERE type='table' AND name='DestinyInventoryItemDefinition'"
        ).fetchone()
        if not present:
            raise RuntimeError(
                f"{db_path} 中不存在 DestinyInventoryItemDefinition 表，"
                "下载到的可能不是 world content 库"
            )

        connection.execute(f"DROP TABLE IF EXISTS {INDEX_TABLE}")
        connection.execute(
            f"CREATE TABLE {INDEX_TABLE} ("
            "  id INTEGER PRIMARY KEY,"
            "  name TEXT NOT NULL,"
            "  item_type_id INTEGER,"
            "  type_display TEXT,"
            "  tier TEXT,"
            "  damage_type INTEGER,"
            "  icon TEXT"
            ")"
        )
        connection.execute(_INDEX_INSERT_SQL)
        row = connection.execute(f"SELECT COUNT(*) FROM {INDEX_TABLE}").fetchone()
        count = int(row[0]) if row else 0

        connection.execute(f"CREATE INDEX idx_item_name ON {INDEX_TABLE}(name)")
        connection.execute(f"CREATE INDEX idx_item_type ON {INDEX_TABLE}(item_type_id)")
        connection.commit()
        return count
    finally:
        connection.close()


async def download_manifest(force: bool = False) -> Path:
    """下载 / 更新本地 Manifest，返回 SQLite 路径。

    ``force=False``（默认）：先拉一次远端元数据，``version`` 与本地一致就直接返回，
    不重复下载 200 MB。远端不可达时**沿用已有本地库**（只在完全没有本地库时才抛错）。
    ``force=True``：忽略版本比较，强制重新下载（怀疑本地库损坏时用）。
    """
    config.MANIFEST_DIR.mkdir(parents=True, exist_ok=True)

    async with _DOWNLOAD_LOCK:
        existing = manifest_db_path()
        meta = _read_meta()

        # ---- 1. 取远端元数据（这一步同时兼作「Bungie 是否可达」的健康检查）----
        try:
            remote = await fetch_manifest_metadata()
        except Exception as exc:
            if existing is not None:
                logger.warning(f"[manifest] 拉取远端元数据失败，沿用本地清单：{exc}")
                return existing
            raise

        version = str(remote.get("version") or "")
        if existing is not None and not force and meta.get("version") == version:
            logger.info(f"[manifest] 已是最新（version={version}），跳过下载")
            return existing

        # ---- 2. 选语言，缺失时回退英文 ----
        paths = remote.get("mobileWorldContentPaths") or {}
        language = config.BUNGIE_MANIFEST_LANGUAGE
        relative = paths.get(language)
        if not relative:
            fallback = paths.get("en")
            if not fallback:
                raise RuntimeError(
                    f"Manifest 里没有 {language} 也没有 en，可用语言：{sorted(paths)}"
                )
            logger.warning(f"[manifest] 语言 {language} 不可用，回退 en")
            language, relative = "en", fallback

        url = relative if relative.startswith("http") else f"{CONTENT_BASE_URL}{relative}"
        logger.info(f"[manifest] 开始下载 language={language} version={version}")
        logger.info(f"[manifest] url={url}")

        # ---- 3. 下载 → 解压 → 建索引（后两步丢线程，别卡住事件循环）----
        size = await _download_file(url, _DOWNLOAD_TMP, api_key=config.bungie_api_key())
        logger.info(f"[manifest] 下载完成 {size / 1048576:.1f} MB，开始解压…")

        member = await asyncio.to_thread(_extract_single_member, _DOWNLOAD_TMP, _EXTRACT_TMP)
        logger.info(f"[manifest] 解压完成（member={member}），开始建名称索引（分钟级）…")

        count = await asyncio.to_thread(_build_index_sync, _EXTRACT_TMP)
        logger.info(f"[manifest] 索引就绪，共 {count} 条")

        # ---- 4. 原子换名 + 落元数据；失败时本地旧库不受影响 ----
        os.replace(_EXTRACT_TMP, MANIFEST_DB_FILE)
        _DOWNLOAD_TMP.unlink(missing_ok=True)
        _write_meta(
            {
                "version": version,
                "language": language,
                "source_path": relative,
                "downloaded_at": datetime.now(timezone.utc).isoformat(timespec="seconds"),
                "item_count": count,
                "db_size_bytes": MANIFEST_DB_FILE.stat().st_size,
            }
        )
        logger.info(f"[manifest] 就绪：{MANIFEST_DB_FILE}")
        return MANIFEST_DB_FILE


async def refresh_manifest_in_background() -> None:
    """给启动钩子用的「安全版」下载：任何异常都只记日志，绝不外抛。

    启动流程的可用性优先：拿不到新清单不该让机器人起不来。
    """
    try:
        path = await download_manifest(force=False)
        info = manifest_info()
        logger.info(
            "[manifest] 后台任务结束 | version={} | 语言={} | 条目={} | {}".format(
                info["version"], info["language"], info["item_count"], path
            )
        )
    except Exception as exc:  # noqa: BLE001 - 启动期任何失败都不该阻断服务
        logger.warning(f"[manifest] 后台下载失败（不影响启动，稍后可手动重试）：{exc}")


# ---------------------------------------------------------------------------
# 六、查询
# ---------------------------------------------------------------------------
def _parse_definition(raw: str | bytes | None) -> dict | None:
    """把 ``json`` 列解析成 dict；坏数据当作查不到，不抛异常。"""
    if raw is None:
        return None
    if isinstance(raw, bytes):
        raw = raw.decode("utf-8", "replace")
    try:
        data = json.loads(raw)
    except (json.JSONDecodeError, TypeError):
        return None
    return data if isinstance(data, dict) else None


async def _fetch_definitions_from(
    conn: aiosqlite.Connection, table: str, ids: Sequence[int]
) -> dict[int, dict]:
    """按 id 批量取完整定义，键 = 表里存的**原始 id**（可能是负数）。

    表名会被直接拼进 SQL（SQLite 不支持参数化表名），因此只能来自
    `ALLOWED_DEFINITION_TABLES` 白名单 —— 否则这里就是一个 SQL 注入点。
    """
    table = _normalize_table(table)
    if not ids:
        return {}
    placeholders = ",".join("?" * len(ids))
    cursor = await conn.execute(
        f"SELECT id, json FROM {table} WHERE id IN ({placeholders})",
        list(ids),
    )
    rows = await cursor.fetchall()
    result: dict[int, dict] = {}
    for row in rows:
        definition = _parse_definition(row[1])
        if definition is not None:
            result[int(row[0])] = definition
    return result


async def _fetch_definitions(
    conn: aiosqlite.Connection, ids: list[int]
) -> dict[int, dict]:
    """按 id 批量取物品定义（``DestinyInventoryItemDefinition``）。"""
    return await _fetch_definitions_from(conn, ITEM_TABLE, ids)


async def get_definitions(table: str, hashes: Iterable[int]) -> dict[int, dict]:
    """按 hash **批量**取任意定义表的完整定义，返回 ``{unsigned_hash: definition}``。

    为什么需要它：组装一张武器卡片要一次性解析 Perk 池里的几十上百个 plug，
    逐个 hash 发一次查询会产生上百次数据库往返（每次都要开连接 / 解析 9 KB JSON）。
    这里合并成少数几条 ``IN (...)`` 查询，耗时从「百毫秒级 ×N」降到一次往返。

    Args:
        table: 定义表名，必须在 `ALLOWED_DEFINITION_TABLES` 白名单内。
        hashes: 目标 hash 集合（signed / unsigned 都可以传）。

    Returns:
        ``{unsigned_hash: definition}``；查不到的 hash 直接不出现在结果里。
    """
    wanted = {to_unsigned_hash(h) for h in hashes if h is not None}
    if not wanted:
        return {}
    table = _normalize_table(table)

    ordered = sorted(wanted)
    result: dict[int, dict] = {}
    async with get_manifest_db() as conn:
        for start in range(0, len(ordered), _DEFINITION_CHUNK):
            chunk = ordered[start : start + _DEFINITION_CHUNK]
            # signed / unsigned 两种写法都探一次，命中后统一按 unsigned 归档
            probe: list[int] = []
            for value in chunk:
                probe.append(value)
                signed = to_signed_hash(value)
                if signed != value:
                    probe.append(signed)
            raw = await _fetch_definitions_from(conn, table, probe)
            for raw_id, definition in raw.items():
                result.setdefault(to_unsigned_hash(raw_id), definition)
    return result


# ---------------------------------------------------------------------------
# 活动定义全表扫描（/raid、/地牢 用）
# ---------------------------------------------------------------------------
# 缓存：(manifest 文件 mtime, 解析结果)。活动定义只在 Manifest 更新时才会变，
# 而全表 JSON 解析要数秒，必须缓存。Manifest 更新后 mtime 变化 → 缓存自动失效。
_ACTIVITY_CACHE: tuple[float, list[dict]] | None = None


def _scan_activities_sync(db_path: Path) -> list[dict]:
    """同步扫全 DestinyActivityDefinition 表并解析 JSON（供 to_thread 调用）。"""
    connection = sqlite3.connect(f"file:{db_path}?mode=ro", uri=True)
    try:
        rows = connection.execute("SELECT json FROM DestinyActivityDefinition").fetchall()
    finally:
        connection.close()
    parsed: list[dict] = []
    for (raw,) in rows:
        definition = _parse_definition(raw)
        if definition is not None and not definition.get("blacklisted") and not definition.get("redacted"):
            parsed.append(definition)
    return parsed


async def list_activity_definitions() -> list[dict]:
    """返回 Manifest 里**全部**有效活动定义（不做难度/模式筛选，交给调用方）。

    为什么是全表扫描而不是按 hash 批量查：/raid、/地牢 需要「玩家没玩过的活动」，
    这些活动的 hash 无从得知 —— 只有把表扫一遍才知道完整名单。

    4069 行 JSON 解析在异步事件循环里直接做会卡住心跳，丢给线程池；
    结果按 Manifest 文件的 mtime 缓存，Manifest 没更新就不重复扫。
    """
    global _ACTIVITY_CACHE
    db_path = manifest_db_path()
    if db_path is None:
        raise ManifestNotReady("本地 Manifest 尚未就绪")
    mtime = db_path.stat().st_mtime
    if _ACTIVITY_CACHE is not None and _ACTIVITY_CACHE[0] == mtime:
        return _ACTIVITY_CACHE[1]
    parsed = await asyncio.to_thread(_scan_activities_sync, db_path)
    _ACTIVITY_CACHE = (mtime, parsed)
    logger.info(f"[manifest] 活动定义全表扫描完成，共 {len(parsed)} 条有效定义")
    return parsed


# 指标定义全表扫描（/raid 担任导师列用）
# ---------------------------------------------------------------------------
# DestinyMetricDefinition 表很小（几百行），但仍是全表 + JSON 解析，同样缓存。
_METRIC_CACHE: tuple[float, list[dict]] | None = None


def _scan_metrics_sync(db_path: Path) -> list[dict]:
    """同步扫全 DestinyMetricDefinition 表，返回有名字的指标定义（供 to_thread）。"""
    connection = sqlite3.connect(f"file:{db_path}?mode=ro", uri=True)
    try:
        rows = connection.execute("SELECT id, json FROM DestinyMetricDefinition").fetchall()
    finally:
        connection.close()
    parsed: list[dict] = []
    for rid, raw in rows:
        try:
            definition = json.loads(raw)
        except (TypeError, ValueError):
            continue
        name = ((definition.get("displayProperties") or {}).get("name") or "").strip()
        if not name:
            continue
        parsed.append(
            {
                # id 列是 int32（可能为负）；API 响应里的 metricHash 是 uint32。
                # 这里统一归一化成 uint32，调用方直接拿 str(hash) 匹配 metrics key。
                "hash": to_unsigned_hash(rid),
                "name": name,
                "trait_hashes": [
                    to_unsigned_hash(t) for t in (definition.get("traitHashes") or [])
                ],
            }
        )
    return parsed


async def list_metric_definitions() -> list[dict]:
    """返回 Manifest 里全部有名字的指标定义 [{hash, name, trait_hashes}]。

    hash 一律 uint32（与 Metrics 响应 key 的字符串值一致）。
    结果按 Manifest mtime 缓存，同 list_activity_definitions。
    """
    global _METRIC_CACHE
    db_path = manifest_db_path()
    if db_path is None:
        raise ManifestNotReady("本地 Manifest 尚未就绪")
    mtime = db_path.stat().st_mtime
    if _METRIC_CACHE is not None and _METRIC_CACHE[0] == mtime:
        return _METRIC_CACHE[1]
    parsed = await asyncio.to_thread(_scan_metrics_sync, db_path)
    _METRIC_CACHE = (mtime, parsed)
    logger.info(f"[manifest] 指标定义全表扫描完成，共 {len(parsed)} 条有名指标")
    return parsed


# 展示节点定义全表扫描（/地牢 排序用：图鉴「地牢」子序 = Bungie 官方发布序）
# ---------------------------------------------------------------------------
# DestinyActivityDefinition 没有任何可用日期字段（releaseTime 全 0、无 releaseDate），
# 但「图鉴 → 地牢」展示节点（DestinyPresentationNodeDefinition）的子节点是 Bungie
# 官方按发布先后排好的地牢列表 —— 这是 Manifest 内唯一的发布序来源，同样全表扫描。
_PRESENTATION_CACHE: tuple[float, list[dict]] | None = None


def _scan_presentation_nodes_sync(db_path: Path) -> list[dict]:
    """同步扫全 DestinyPresentationNodeDefinition 表（供 to_thread 调用）。"""
    connection = sqlite3.connect(f"file:{db_path}?mode=ro", uri=True)
    try:
        rows = connection.execute("SELECT json FROM DestinyPresentationNodeDefinition").fetchall()
    finally:
        connection.close()
    parsed: list[dict] = []
    for (raw,) in rows:
        definition = _parse_definition(raw)
        if definition is not None and not definition.get("blacklisted") and not definition.get("redacted"):
            parsed.append(definition)
    return parsed


async def list_presentation_nodes() -> list[dict]:
    """返回 Manifest 里全部有效展示节点定义。结果按 Manifest mtime 缓存。"""
    global _PRESENTATION_CACHE
    db_path = manifest_db_path()
    if db_path is None:
        raise ManifestNotReady("本地 Manifest 尚未就绪")
    mtime = db_path.stat().st_mtime
    if _PRESENTATION_CACHE is not None and _PRESENTATION_CACHE[0] == mtime:
        return _PRESENTATION_CACHE[1]
    parsed = await asyncio.to_thread(_scan_presentation_nodes_sync, db_path)
    _PRESENTATION_CACHE = (mtime, parsed)
    logger.info(f"[manifest] 展示节点全表扫描完成，共 {len(parsed)} 条有效定义")
    return parsed


# 成就（Record）定义全表扫描（无暇判定用：要按名字/描述反查副本归属）
# ---------------------------------------------------------------------------
# 只保留判据需要的三列（hash/name/description），6000+ 条 JSON 解析后不驻留大对象。
_RECORD_CACHE: tuple[float, list[dict]] | None = None


def _scan_records_sync(db_path: Path) -> list[dict]:
    """同步扫全 DestinyRecordDefinition 表，抽出 hash/名字/描述（供 to_thread）。"""
    connection = sqlite3.connect(f"file:{db_path}?mode=ro", uri=True)
    try:
        rows = connection.execute("SELECT id, json FROM DestinyRecordDefinition").fetchall()
    finally:
        connection.close()
    parsed: list[dict] = []
    for rid, raw in rows:
        try:
            definition = json.loads(raw)
        except (TypeError, ValueError):
            continue
        if definition.get("redacted") or definition.get("blacklisted"):
            continue
        props = definition.get("displayProperties") or {}
        parsed.append(
            {
                "hash": to_unsigned_hash(rid),
                "name": (props.get("name") or "").strip(),
                "description": (props.get("description") or "").strip(),
            }
        )
    return parsed


async def list_record_definitions() -> list[dict]:
    """返回 Manifest 里全部有效成就定义 [{hash, name, description}]，按 mtime 缓存。"""
    global _RECORD_CACHE
    db_path = manifest_db_path()
    if db_path is None:
        raise ManifestNotReady("本地 Manifest 尚未就绪")
    mtime = db_path.stat().st_mtime
    if _RECORD_CACHE is not None and _RECORD_CACHE[0] == mtime:
        return _RECORD_CACHE[1]
    parsed = await asyncio.to_thread(_scan_records_sync, db_path)
    _RECORD_CACHE = (mtime, parsed)
    logger.info(f"[manifest] 成就定义全表扫描完成，共 {len(parsed)} 条有效 Record")
    return parsed


# 官方「首发窗口」成就（首日 DayOne 判定用）
# ---------------------------------------------------------------------------
# Manifest 里唯一权威的「首日」定义就是这类 Record，描述形如：
#     在“梦魇根源”发布后48小时内将其完成。
#     在“玻璃拱顶”突袭开放后24小时内完成它以及所有遭遇战挑战。
# ⚠️ 目前只有**突袭**有这类成就（共 10 条）；地牢一条都没有 ——
#    所以地牢卡片不存在「首日」荣誉，给地牢挂 DayOne 一定是错的。
_DAYONE_CACHE: tuple[float, list[dict]] | None = None
_DAYONE_WINDOW_RE = re.compile(r"(?:发布后|开放后)\s*(\d+)\s*小时")
_DAYONE_QUOTED_RE = re.compile(r"[“\"「]([^”\"」]+)[”\"」]")


def _scan_dayone_records_sync(records: list[dict]) -> list[dict]:
    """从成就列表里挑出「N 小时内完成」类，抽出窗口小时数与活动名（纯计算）。"""
    parsed: list[dict] = []
    for rec in records:
        desc = rec.get("description") or ""
        matched = _DAYONE_WINDOW_RE.search(f"{rec.get('name') or ''} {desc}")
        if not matched:
            continue
        quoted = _DAYONE_QUOTED_RE.search(desc)
        parsed.append(
            {
                "hash": rec["hash"],
                "name": rec.get("name") or "",
                "hours": int(matched.group(1)),
                "activity": quoted.group(1).strip() if quoted else "",
                # 「永恒沙漠」与「永恒沙漠（史诗）」是两条成就，靠描述里的「史诗」区分
                "epic": "史诗" in desc,
                "desc": desc[:110],
            }
        )
    return parsed


async def list_dayone_records() -> list[dict]:
    """返回官方首发窗口成就 [{hash, name, hours, activity, epic, desc}]，按 mtime 缓存。

    复用已缓存的成就全表扫描结果，不额外读库。
    """
    global _DAYONE_CACHE
    db_path = manifest_db_path()
    if db_path is None:
        raise ManifestNotReady("本地 Manifest 尚未就绪")
    mtime = db_path.stat().st_mtime
    if _DAYONE_CACHE is not None and _DAYONE_CACHE[0] == mtime:
        return _DAYONE_CACHE[1]
    records = await list_record_definitions()
    parsed = _scan_dayone_records_sync(records)
    _DAYONE_CACHE = (mtime, parsed)
    logger.info(f"[manifest] 官方首发窗口成就扫描完成，共 {len(parsed)} 条")
    return parsed


# 官方「竞赛模式通关」成就（Contest 标签用）
# ---------------------------------------------------------------------------
# 描述形如：
#     以竞赛模式完成“晚星之主”地牢。
#     以竞赛难度完成“分离教义”地牢。
#     完成竞赛难度的“平衡”地牢。
# 突袭侧另有「挑战模式」变体（无成就），由活动 hash 路径兜底，两条来源取并集。
_CONTEST_CACHE: tuple[float, list[dict]] | None = None
_CONTEST_DESC_RE = re.compile(r"竞赛\s*(?:模式|难度)")


def _scan_contest_records_sync(records: list[dict]) -> list[dict]:
    """挑出「以竞赛模式/难度完成”X“」类成就，抽出活动名（纯计算）。"""
    parsed: list[dict] = []
    for rec in records:
        desc = rec.get("description") or ""
        if not _CONTEST_DESC_RE.search(desc):
            continue
        quoted = _DAYONE_QUOTED_RE.search(desc)
        parsed.append(
            {
                "hash": rec["hash"],
                "name": rec.get("name") or "",
                "activity": quoted.group(1).strip() if quoted else "",
                "epic": "史诗" in desc,
                "desc": desc[:110],
            }
        )
    return parsed


async def list_contest_records() -> list[dict]:
    """返回官方竞赛通关成就 [{hash, name, activity, epic, desc}]，按 mtime 缓存。"""
    global _CONTEST_CACHE
    db_path = manifest_db_path()
    if db_path is None:
        raise ManifestNotReady("本地 Manifest 尚未就绪")
    mtime = db_path.stat().st_mtime
    if _CONTEST_CACHE is not None and _CONTEST_CACHE[0] == mtime:
        return _CONTEST_CACHE[1]
    records = await list_record_definitions()
    parsed = _scan_contest_records_sync(records)
    _CONTEST_CACHE = (mtime, parsed)
    logger.info(f"[manifest] 官方竞赛通关成就扫描完成，共 {len(parsed)} 条")
    return parsed


# 赛季定义全表扫描（/生涯 赛季历程用）
# ---------------------------------------------------------------------------
# 28 条，字段 seasonNumber / startDate / endDate + 海报图源。
# ★ 海报图源按优先级五级取（2026-09-22 实测，**每个赛季都有图，不存在无图赛季**）：
#   ① backgroundImagePath  —— S08/09、S16~S28，720×405 / 1440×810 宽幅背景原图；
#   ② preview.images[].highResImage —— S13~S15，1920×1080 官方宣传图；
#   ③ 「赛季奖励套装容器」物品的 displayProperties.icon —— S10~S12 靠它，246×108；
#      识别方式 = 物品 uiItemDisplayStyle == 'ui_display_style_set_container'
#      （**结构字段判据**，不是按名字猜）；
#   ④ 同名展示节点的 displayProperties.icon —— S10 208×126 / S11 208×126 也是真主视觉，
#      但 S12 那张是透明 PNG，只能在④的位次兜底；
#   ⑤ SeasonDefinition.displayProperties.icon —— 150×150 缩略占位（1~9 KB），最后兜底。
#   ⛔ S11/S12 的 ⑤ 只有 3 KB / 1 KB，糊到不能用；S10 的 SeasonDefinition 更是
#      hasIcon=false、无 bg、无 preview —— 所以 ③④ 必须排在 ⑤ 前面。
#   下发 art 字段（已按优先级挑好），调用方不必自己判断。
# ⚠️ 赛季「等级」在 Profile 里查不到（progressions 没有 seasonHash，见 L5 探针），
#    所以本表只提供静态定义，不提供等级。
_SEASON_CACHE: tuple[float, list[dict]] | None = None

# 「赛季奖励套装容器」物品的展示样式 —— 用它精准定位每个赛季的官方宽幅头图（246×108）。
_SET_CONTAINER_STYLE = "ui_display_style_set_container"


def _scan_seasons_sync(db_path: Path) -> list[dict]:
    """同步扫全 DestinySeasonDefinition 表，抽出卡片要的字段（供 to_thread）。"""
    connection = sqlite3.connect(f"file:{db_path}?mode=ro", uri=True)
    try:
        rows = connection.execute("SELECT id, json FROM DestinySeasonDefinition").fetchall()
        # 展示节点名 → 图标：给 S10 这类 SeasonDefinition 自身无图的赛季兜底。
        node_icon_by_name: dict[str, str] = {}
        for (node_blob,) in connection.execute(
            "SELECT json FROM DestinyPresentationNodeDefinition"
        ).fetchall():
            try:
                node = json.loads(node_blob)
            except (TypeError, ValueError):
                continue
            node_props = node.get("displayProperties") or {}
            node_name = (node_props.get("name") or "").strip()
            node_icon = (node_props.get("icon") or "").strip()
            if node_name and node_icon and not node_icon_by_name.get(node_name):
                node_icon_by_name[node_name] = node_icon
        # 赛季名 → 「赛季奖励套装容器」物品的宽幅主视觉（246×108 官方季票头图）。
        # 识别依据是**结构字段**而不是名字猜：物品的 ``uiItemDisplayStyle`` 等于
        # ``ui_display_style_set_container``（该赛季奖励套装集合的入口物品）。
        # 先用字符串预筛再解析 JSON —— 36679 条里只有 356 条命中，全表扫 0.9s。
        set_art_by_name: dict[str, str] = {}
        # 赛季名 → 官方美术图（2026-09-23 海报修复）：
        #   · 「闪回：<赛季名>」物品 icon —— 709×538 官方 showcase 美术
        #     （Destinies 时间线同源；S10 英杰 / S11 影临 / S12 狂猎 / S13 天选等靠它）
        #   · 「季票」类型物品 icon —— 278×315 官方竖版海报（S15 神隐 = Mithrax 肖像）
        # ⚠️ S10~S15 的 SeasonDefinition 没有 bg、preview 只是武器/装备照片
        #    （探针 S3/S6 定论，CDN background_season_10~15 也 404）——
        #    这两级是 Bungie 侧**唯一**的官方美术，优先级必须压过 preview。
        flashback_art_by_name: dict[str, str] = {}
        pass_art_by_name: dict[str, str] = {}
        for _item_id, item_blob in connection.execute(
            "SELECT id, json FROM DestinyInventoryItemDefinition"
        ).fetchall():
            _is_set = _SET_CONTAINER_STYLE in (item_blob or "")
            _is_flashback = "闪回：" in (item_blob or "")
            _is_pass = '"季票"' in (item_blob or "")
            if not (_is_set or _is_flashback or _is_pass):
                continue
            try:
                item = json.loads(item_blob)
            except (TypeError, ValueError):
                continue
            item_props = item.get("displayProperties") or {}
            item_name = (item_props.get("name") or "").strip()
            item_icon = (item_props.get("icon") or "").strip()
            if not item_name or not item_icon:
                continue
            if item.get("uiItemDisplayStyle") == _SET_CONTAINER_STYLE:
                if not set_art_by_name.get(item_name):
                    set_art_by_name[item_name] = item_icon
            elif item_name.startswith("闪回："):
                season_name = item_name[len("闪回："):].strip()
                if season_name and not flashback_art_by_name.get(season_name):
                    flashback_art_by_name[season_name] = item_icon
            elif item.get("itemTypeDisplayName") == "季票":
                if not pass_art_by_name.get(item_name):
                    pass_art_by_name[item_name] = item_icon
        # ★ 赛季等级（Lv.XX）的真实链路（2026-09-23 探针定论）：
        #   SeasonDefinition.seasonPassList[].seasonPassHash
        #     → DestinySeasonPassDefinition.rewardProgressionHash
        #     → Profile 组件 202 characterProgressions[该 hash].level
        # 一个赛季可能有**多个季票**（季票按约半年分段：S27/S28 各有 2 段），
        # 每段一个独立进度哈希，Profile 里都留档 —— 所以**历史赛季等级也能拿到**。
        pass_reward: dict[int, int] = {}
        for _pass_id, pass_blob in connection.execute(
            "SELECT id, json FROM DestinySeasonPassDefinition"
        ).fetchall():
            try:
                pass_def = json.loads(pass_blob)
            except (TypeError, ValueError):
                continue
            reward = pass_def.get("rewardProgressionHash")
            if reward:
                pass_reward[to_unsigned_hash(pass_def.get("hash") or _pass_id)] = (
                    to_unsigned_hash(reward)
                )
    finally:
        connection.close()
    parsed: list[dict] = []
    for rid, raw in rows:
        try:
            definition = json.loads(raw)
        except (TypeError, ValueError):
            continue
        props = definition.get("displayProperties") or {}
        start = (definition.get("startDate") or "").strip()
        end = (definition.get("endDate") or "").strip()
        if not start or not end:
            # 没有起止时间的赛季无法用于「按时间落赛季」，直接丢（实测只有 1 条空名记录）
            continue
        name = (props.get("name") or "").strip()
        bg = (definition.get("backgroundImagePath") or "").strip()
        icon = (props.get("icon") or "").strip()
        hi = ""
        for image in ((definition.get("preview") or {}).get("images") or []):
            if isinstance(image, dict) and (image.get("highResImage") or "").strip():
                hi = image["highResImage"].strip()
                break
        node_icon = node_icon_by_name.get(name, "")
        set_art = set_art_by_name.get(name, "")
        flashback_art = flashback_art_by_name.get(name, "")
        pass_art = pass_art_by_name.get(name, "")
        # 优先级（Y 批 2026-09-23 三次修正：node_icon 提到 set_art 前 ——
        #   S14 永夜的套装容器图是 246×108 宽幅徽标，cover 拉伸成一片绿色模糊，
        #   用户仍报「海报错误」；方形节点图标走「模糊底+居中徽记」反而干净）：
        #   ① backgroundImagePath（S08/09、S16~S28，官方宽幅 720×405 / 1440×810）
        #   ② 「季票」物品盒绘（278×315，S15 神隐）
        #   ③ 「闪回：赛季名」官方 showcase 美术（709×538，S10~S13）
        #   ④ 同名展示节点图标（方形，S14 永夜靠它）
        #   ⑤ 赛季奖励套装容器图标（246×108）
        #   ⑥ preview.images[].highResImage（⚠️ 武器照片，最后才会轮到）
        #   ⑦ SeasonDefinition 图标（最后的兜底）
        # 该赛季的季票进度哈希列表（可能多段）—— 用来查 Lv.XX
        pass_progressions: list[int] = []
        # ★ 季票**分段窗口**（2026-09-24 探针定论）：Bungie 从 S28 起把「一整年」打包成
        #   **一条** SeasonDefinition，内部靠 seasonPassList 的 start/end 划分子赛季
        #   （S28 凯旋纪念碑 = 无序 2025-12-02→2026-06-09 ＋ 凯旋 2026-06-09→2099，
        #    而其 backgroundImagePath 仍是 background_season_28_lawless.png）。
        #   卡片要按这两段拆格，所以把每段的窗口连同该段自己的进度哈希一起带出来。
        pass_segments: list[dict] = []
        for item in definition.get("seasonPassList") or []:
            sp_hash = item.get("seasonPassHash") if isinstance(item, dict) else item
            reward = pass_reward.get(to_unsigned_hash(sp_hash)) if sp_hash else None
            if reward and reward not in pass_progressions:
                pass_progressions.append(reward)
            if isinstance(item, dict):
                pass_segments.append(
                    {
                        "start": (item.get("seasonPassStartDate") or "").strip(),
                        "end": (item.get("seasonPassEndDate") or "").strip(),
                        "progression": int(reward) if reward else 0,
                    }
                )
        direct = definition.get("seasonPassProgressionHash")
        if direct:
            direct_hash = to_unsigned_hash(direct)
            if direct_hash and direct_hash not in pass_progressions:
                pass_progressions.append(direct_hash)
        art = bg or pass_art or flashback_art or node_icon or set_art or hi or icon
        parsed.append(
            {
                "hash": to_unsigned_hash(definition.get("hash") or rid),
                "name": name,
                "number": definition.get("seasonNumber"),
                "start": start,
                "end": end,
                "bg": bg,
                "hi": hi,
                "set_art": set_art,
                "flashback_art": flashback_art,
                "pass_art": pass_art,
                "icon": icon,
                "node_icon": node_icon,
                # 已按优先级挑好的海报图（永远非空 —— 各级里至少一级有值）
                "art": art,
                # 赛季等级查询用的进度哈希（组件 202）
                "pass_progressions": pass_progressions,
                # 季票分段窗口（Bungie「一条定义含多段赛季」时用来拆格）
                "pass_segments": pass_segments,
            }
        )
    # 按开始时间升序 —— 卡片按此顺序展示「赛季历程」
    parsed.sort(key=lambda s: s["start"])
    return parsed


async def list_season_definitions() -> list[dict]:
    """返回全部**有起止时间**的赛季定义（按开始时间升序），按 mtime 缓存。

    每条：``{hash, name, number, start, end, bg, hi, icon, node_icon, art}``
    （时间均为 Bungie 的 UTC 字符串；``art`` 是已按优先级挑好的海报图相对路径）。
    """
    global _SEASON_CACHE
    db_path = manifest_db_path()
    if db_path is None:
        raise ManifestNotReady("本地 Manifest 尚未就绪")
    mtime = db_path.stat().st_mtime
    if _SEASON_CACHE is not None and _SEASON_CACHE[0] == mtime:
        return _SEASON_CACHE[1]
    parsed = await asyncio.to_thread(_scan_seasons_sync, db_path)
    _SEASON_CACHE = (mtime, parsed)
    logger.info(f"[manifest] 赛季定义全表扫描完成，共 {len(parsed)} 条")
    return parsed


# 活动模式定义全表扫描（/生涯 活动类型拆分用：modeType → 中文名）
# ---------------------------------------------------------------------------
# 75 条。同一个 modeType 可能对应多条记录（不同活动家族），取名字非空的第一条。
_MODE_CACHE: tuple[float, list[dict]] | None = None


def _scan_activity_modes_sync(db_path: Path) -> list[dict]:
    """同步扫全 DestinyActivityModeDefinition 表（供 to_thread 调用）。"""
    connection = sqlite3.connect(f"file:{db_path}?mode=ro", uri=True)
    try:
        rows = connection.execute("SELECT id, json FROM DestinyActivityModeDefinition").fetchall()
    finally:
        connection.close()
    parsed: list[dict] = []
    for rid, raw in rows:
        try:
            definition = json.loads(raw)
        except (TypeError, ValueError):
            continue
        mode_type = definition.get("modeType")
        if mode_type is None:
            continue
        props = definition.get("displayProperties") or {}
        parsed.append(
            {
                "hash": to_unsigned_hash(definition.get("hash") or rid),
                "mode_type": int(mode_type),
                "name": (props.get("name") or "").strip(),
                "icon": (props.get("icon") or "").strip(),
            }
        )
    return parsed


async def list_activity_mode_definitions() -> list[dict]:
    """返回全部活动模式定义 ``[{hash, mode_type, name, icon}]``，按 mtime 缓存。"""
    global _MODE_CACHE
    db_path = manifest_db_path()
    if db_path is None:
        raise ManifestNotReady("本地 Manifest 尚未就绪")
    mtime = db_path.stat().st_mtime
    if _MODE_CACHE is not None and _MODE_CACHE[0] == mtime:
        return _MODE_CACHE[1]
    parsed = await asyncio.to_thread(_scan_activity_modes_sync, db_path)
    _MODE_CACHE = (mtime, parsed)
    logger.info(f"[manifest] 活动模式定义全表扫描完成，共 {len(parsed)} 条")
    return parsed


async def get_definition(table: str, hash_value: int) -> dict | None:
    """按 hash 查单个定义（如 DestinyInventoryItemDefinition 里的徽章）。

    hash 双写法都试：API 给 uint32，表里 id 列是 int32。查不到返回 None。
    单条主键查询本身极快，不做缓存。
    """
    db_path = manifest_db_path()
    if db_path is None:
        raise ManifestNotReady("本地 Manifest 尚未就绪")
    wanted = to_unsigned_hash(hash_value)
    if not wanted:
        return None
    candidates = (wanted, wanted - _UINT32)  # uint32 原值 / int32 负数写法

    def _query() -> dict | None:
        connection = sqlite3.connect(f"file:{db_path}?mode=ro", uri=True)
        try:
            for rid in candidates:
                row = connection.execute(
                    f"SELECT json FROM {table} WHERE id=?", (rid,)
                ).fetchone()
                if row:
                    return json.loads(row[0])
        finally:
            connection.close()
        return None

    return await asyncio.to_thread(_query)


async def get_item_by_name(
    name: str,
    *,
    limit: int = 10,
    item_type: int | None = None,
    exact: bool = False,
) -> list[dict]:
    """按名称匹配物品，返回完整定义列表。

    ``exact=False``（默认）**模糊**匹配，顺序 = 相关度：
    完全同名优先 → 名字短的优先（``隼月`` 比 ``隼月（限定版）`` 更可能是用户想要的那个）
    → 字典序兜底。

    ``exact=True`` **精确**匹配 ``displayProperties.name``：只有名字完全一致才命中
    （大小写不敏感，兼容英文武器名），``隼月`` 不会再带出「隼」系列其它武器。
    `/武器` 走的就是这条路，用户输不全时宁可报「没找到」也不撒网。

    ``item_type`` 可选过滤（3 = 武器，2 = 护甲，见 DestinyItemType 枚举）。
    `/武器` 传 3，就能把「名叫 XX 的任务道具」之类噪声挡掉。

    实现上先查窄表 ``item_name_index`` 拿 id（几十毫秒），再回原表取完整 JSON。
    若索引表缺失（有人手工换了库文件），退回直接扫原表 —— 慢，但保证查得到。
    """
    keyword = (name or "").strip()
    if not keyword:
        return []

    pattern = keyword if exact else f"%{keyword}%"
    # 精确模式用 `=`（NOCASE 只影响 ASCII，中文名不受影响），模糊模式用 LIKE
    op = "=" if exact else "LIKE"
    async with get_manifest_db() as conn:
        ids: list[int] = []

        if await _table_exists(conn, INDEX_TABLE):
            sql = f"SELECT id FROM {INDEX_TABLE} WHERE name {op} ? COLLATE NOCASE"
            params: list[object] = [pattern]
            if item_type is not None:
                sql += " AND item_type_id = ?"
                params.append(item_type)
            if exact:
                sql += " ORDER BY id ASC LIMIT ?"
            else:
                sql += " ORDER BY (name = ?) DESC, length(name) ASC, name ASC LIMIT ?"
                params.append(keyword)
            params.append(limit)
            cursor = await conn.execute(sql, params)
            ids = [int(row[0]) for row in await cursor.fetchall()]
        else:
            logger.warning(
                f"[manifest] 缺少索引表 {INDEX_TABLE}，退回全表扫描（会明显变慢）"
            )
            sql = (
                "SELECT id FROM DestinyInventoryItemDefinition "
                "WHERE json_extract(json, '$.displayProperties.name') "
                f"COLLATE NOCASE {op} ?"
            )
            params = [pattern]
            if item_type is not None:
                sql += " AND json_extract(json, '$.itemType') = ?"
                params.append(item_type)
            sql += " LIMIT ?"
            params.append(limit)
            cursor = await conn.execute(sql, params)
            ids = [int(row[0]) for row in await cursor.fetchall()]

        if not ids:
            return []

        by_id = await _fetch_definitions(conn, ids)

    return [by_id[item_id] for item_id in ids if item_id in by_id]


async def get_items_by_type_name(
    type_keyword: str,
    *,
    limit: int = 10,
    item_type: int | None = None,
) -> list[dict]:
    """按**类型名**模糊匹配物品（``itemTypeDisplayName``，如「自动步枪」「霰弹枪」）。

    `/武器` 的第三级兜底：武器名里不含类型词（没有哪把枪叫「XX 自动步枪」），
    用户输入「自动步枪」时名称精确/模糊都查不到，但那明显是想按类型撒网 ——
    用索引窄表里的 ``type_display`` 列做 LIKE（无需重建索引），
    名称短优先 → 字典序，与名称模糊一致。
    """
    keyword = (type_keyword or "").strip()
    if not keyword:
        return []

    pattern = f"%{keyword}%"
    async with get_manifest_db() as conn:
        ids: list[int] = []
        if await _table_exists(conn, INDEX_TABLE):
            sql = (
                f"SELECT id FROM {INDEX_TABLE} "
                "WHERE type_display LIKE ? COLLATE NOCASE"
            )
            params: list[object] = [pattern]
            if item_type is not None:
                sql += " AND item_type_id = ?"
                params.append(item_type)
            sql += " ORDER BY length(name) ASC, name ASC LIMIT ?"
            params.append(limit)
            cursor = await conn.execute(sql, params)
            ids = [int(row[0]) for row in await cursor.fetchall()]
        else:
            # 索引缺失时退回原表扫描（慢，但保证查得到）
            sql = (
                "SELECT id FROM DestinyInventoryItemDefinition "
                "WHERE json_extract(json, '$.itemTypeDisplayName') "
                "COLLATE NOCASE LIKE ?"
            )
            params = [pattern]
            if item_type is not None:
                sql += " AND json_extract(json, '$.itemType') = ?"
                params.append(item_type)
            sql += " LIMIT ?"
            params.append(limit)
            cursor = await conn.execute(sql, params)
            ids = [int(row[0]) for row in await cursor.fetchall()]

        if not ids:
            return []

        by_id = await _fetch_definitions(conn, ids)

    return [by_id[item_id] for item_id in ids if item_id in by_id]


async def get_item_by_hash(item_hash: int | str) -> dict | None:
    """按 item hash 精确取一个物品的完整定义；查不到返回 None。

    同时尝试 signed / unsigned 两种写法 —— 见上文「hash 的正负号陷阱」。
    """
    async with get_manifest_db() as conn:
        cursor = await conn.execute(
            "SELECT id, json FROM DestinyInventoryItemDefinition "
            "WHERE id = ? OR id = ? LIMIT 1",
            (to_unsigned_hash(item_hash), to_signed_hash(item_hash)),
        )
        row = await cursor.fetchone()

    if row is None:
        return None
    return _parse_definition(row[1])


# ---------------------------------------------------------------------------
# 七、命令行入口（容器内手动下载 / 更新用）
# ---------------------------------------------------------------------------
# 用法：
#     docker compose exec qqbot-jiling python -m core.manifest_db
#     docker compose exec qqbot-jiling python -m core.manifest_db --force
def _main() -> int:
    import argparse

    # Windows 控制台默认 cp936，中文日志会乱码；Linux 容器里这行是空操作。
    try:
        import sys

        sys.stdout.reconfigure(encoding="utf-8")  # type: ignore[union-attr]
    except Exception:  # pragma: no cover
        pass

    parser = argparse.ArgumentParser(description="下载 / 更新 Bungie Manifest 本地库")
    parser.add_argument("--force", action="store_true", help="忽略版本比较，强制重新下载")
    parser.add_argument("--status", action="store_true", help="只打印当前状态，不下载")
    args = parser.parse_args()

    if args.status:
        print(json.dumps(manifest_info(), ensure_ascii=False, indent=2))
        return 0

    path = asyncio.run(download_manifest(force=args.force))
    print(f"Manifest 就绪：{path}")
    print(json.dumps(manifest_info(), ensure_ascii=False, indent=2))
    return 0


if __name__ == "__main__":  # pragma: no cover
    raise SystemExit(_main())
