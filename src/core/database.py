# -*- coding: utf-8 -*-
"""机灵大哥 · 数据库访问层（异步 SQLAlchemy + SQLite）。

职责：
    1. 创建异步引擎与 `async_sessionmaker`；
    2. `init_db()` 建表；
    3. 提供 users / cache 两组最小数据访问函数，供插件与 OAuth 回调用。

为什么把「数据访问函数」也放这里
--------------------------------
本项目刻意保持文件数精简：模型在 `models.py`，连接与会话在 `database.py`，
两组简单 CRUD 就近放在本文件，避免再引入一层 `repositories/`。
当业务查询（/raid、/PVP 等）开始变复杂时，再按需拆分。

SQLite 的三个关键调优（`_on_connect` 里执行）
--------------------------------------------
- `journal_mode=WAL`     读写分离，回调查询与指令查询不会互相阻塞；
- `busy_timeout=5000`    并发写入时等锁 5 秒再报错，而不是立刻抛 "database is locked"；
- `foreign_keys=ON`      预留给后续外键约束（SQLite 默认关闭）。
`pool_pre_ping=True` 让连接在长时间空闲后被 NAS 回收时能自动重连。
"""

from __future__ import annotations

import json
from collections.abc import AsyncIterator
from contextlib import asynccontextmanager
from datetime import datetime, timedelta

from sqlalchemy import delete, event, or_, select
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker, create_async_engine

from core.config import DB_URL
from core.models import Base, Cache, PlayerData, PlayerProfile, User, utcnow

# ---------------------------------------------------------------------------
# 一、引擎与会话工厂
# ---------------------------------------------------------------------------
engine = create_async_engine(
    DB_URL,
    echo=False,
    future=True,
    pool_pre_ping=True,
)


@event.listens_for(engine.sync_engine, "connect")
def _on_connect(dbapi_connection, _connection_record) -> None:
    """每条新连接建立时设置 SQLite PRAGMA（见模块 docstring）。"""
    cursor = dbapi_connection.cursor()
    try:
        cursor.execute("PRAGMA journal_mode=WAL")
        cursor.execute("PRAGMA synchronous=NORMAL")
        cursor.execute("PRAGMA busy_timeout=5000")
        cursor.execute("PRAGMA foreign_keys=ON")
    finally:
        cursor.close()


# expire_on_commit=False：commit 后对象仍可读属性，避免异步场景下
# 「隐式 IO 触发 MissingGreenlet」这个经典坑。
SessionFactory = async_sessionmaker(
    bind=engine,
    class_=AsyncSession,
    expire_on_commit=False,
    autoflush=False,
)


@asynccontextmanager
async def get_session() -> AsyncIterator[AsyncSession]:
    """异步会话上下文：**异常时回滚**，无论如何都归还连接。

    注意：**正常退出不会自动 commit**。写操作请在 DAO 函数内部显式 commit
    （见 `upsert_binding` / `set_cache`），让「是否落盘」在调用点一目了然，
    避免「以为会自动提交、实际没写进去」这类隐性数据丢失。
    """
    async with SessionFactory() as session:
        try:
            yield session
        except Exception:
            await session.rollback()
            raise


async def init_db() -> None:
    """建表（幂等）。应在 NoneBot 启动时调用一次，早于任何查询。"""
    async with engine.begin() as conn:
        await conn.run_sync(Base.metadata.create_all)


async def dispose_db() -> None:
    """释放连接池（进程退出时调用）。"""
    await engine.dispose()


# ---------------------------------------------------------------------------
# 二、users 数据访问
# ---------------------------------------------------------------------------
async def get_user(session: AsyncSession, qq_id: str | int) -> User | None:
    """按用户标识（QQ 官方机器人的 openid）查询绑定记录。"""
    result = await session.execute(select(User).where(User.qq_id == str(qq_id)))
    return result.scalar_one_or_none()


async def get_user_by_membership(
    session: AsyncSession, membership_id: str, membership_type: int
) -> User | None:
    """按 Bungie 档案反查绑定记录（同一档案可能被多个 QQ 绑定，取最早的一条）。"""
    result = await session.execute(
        select(User)
        .where(
            User.bungie_membership_id == str(membership_id),
            User.bungie_membership_type == membership_type,
        )
        .order_by(User.id)
        .limit(1)
    )
    return result.scalar_one_or_none()


async def upsert_binding(
    session: AsyncSession,
    *,
    qq_id: str | int,
    membership_id: str,
    membership_type: int,
    display_name: str | None,
    access_token: str,
    refresh_token: str | None,
    expires_in: int | None,
) -> User:
    """写入 / 更新一条绑定关系并返回该对象。

    用「先查后改」而不是 `ON CONFLICT`：SQLite 的 upsert 语法与 SQLAlchemy 的
    方言支持在跨版本时有差异，先查后改更易读，且本项目写并发极低（仅回调时触发）。
    """
    user = await get_user(session, qq_id)
    if user is None:
        user = User(qq_id=str(qq_id))
        session.add(user)

    user.bungie_membership_id = str(membership_id)
    user.bungie_membership_type = membership_type
    user.display_name = display_name
    user.access_token = access_token
    # 注意：Bungie 在刷新时可能不返回新 refresh_token，此时必须保留旧的，
    # 否则会把还能用的凭据覆盖成 None，导致用户被迫重新绑定。
    if refresh_token:
        user.refresh_token = refresh_token
    if expires_in is not None:
        user.token_expires_at = utcnow() + timedelta(seconds=expires_in)
    user.updated_at = utcnow()

    await session.commit()
    await session.refresh(user)
    return user


async def delete_user_binding(session: AsyncSession, qq_id: str | int) -> bool:
    """删除绑定记录。返回是否真的删掉了（False = 原本就没绑定）。"""
    result = await session.execute(delete(User).where(User.qq_id == str(qq_id)))
    await session.commit()
    return bool(result.rowcount)


# ---------------------------------------------------------------------------
# 三、cache 数据访问
# ---------------------------------------------------------------------------
async def get_cache(session: AsyncSession, key: str) -> object | None:
    """读缓存。命中且未过期返回已反序列化的对象，否则返回 None。"""
    result = await session.execute(select(Cache).where(Cache.cache_key == key))
    row = result.scalar_one_or_none()
    if row is None or row.is_expired():
        return None
    try:
        return json.loads(row.cache_value)
    except json.JSONDecodeError:
        # 缓存内容损坏不该拖垮业务：当作未命中
        return None


async def set_cache(
    session: AsyncSession, key: str, value: object, ttl_seconds: int | None = None
) -> None:
    """写缓存。`ttl_seconds=None` 表示永不过期。"""
    expires_at: datetime | None = (
        utcnow() + timedelta(seconds=ttl_seconds) if ttl_seconds is not None else None
    )
    result = await session.execute(select(Cache).where(Cache.cache_key == key))
    row = result.scalar_one_or_none()
    payload = json.dumps(value, ensure_ascii=False, default=str)
    if row is None:
        session.add(Cache(cache_key=key, cache_value=payload, expires_at=expires_at))
    else:
        row.cache_value = payload
        row.expires_at = expires_at
    await session.commit()


async def purge_expired_cache(session: AsyncSession) -> int:
    """清理过期缓存，返回删除条数。"""
    result = await session.execute(delete(Cache).where(Cache.expires_at < utcnow()))
    await session.commit()
    return int(result.rowcount or 0)


async def pop_cache(session: AsyncSession, key: str) -> object | None:
    """读一次并删除（一次性消费语义），返回反序列化后的值；不存在/损坏返回 None。

    用途：GuardianProfile 的「档案就绪通知」—— 记录时不设 TTL，被用户下次
    发言消费时才删，保证一条通知只发一次。
    """
    result = await session.execute(select(Cache).where(Cache.cache_key == key))
    row = result.scalar_one_or_none()
    if row is None:
        return None
    try:
        value = json.loads(row.cache_value)
    except (json.JSONDecodeError, TypeError):
        value = None
    await session.delete(row)
    await session.commit()
    return value


# ---------------------------------------------------------------------------
# 四、player_profile / player_data 数据访问（GuardianProfile，见 core/guardian.py）
# ---------------------------------------------------------------------------
async def get_profile(
    session: AsyncSession, membership_type: int, membership_id: str
) -> PlayerProfile | None:
    """按 Bungie 档案查玩家档案主行。"""
    result = await session.execute(
        select(PlayerProfile).where(
            PlayerProfile.membership_type == membership_type,
            PlayerProfile.membership_id == str(membership_id),
        )
    )
    return result.scalar_one_or_none()


async def create_profile(
    session: AsyncSession,
    membership_type: int,
    membership_id: str,
    *,
    display_name: str = "",
    bungie_name: str = "",
    status: str = "BUILDING",
) -> PlayerProfile:
    """新建一条玩家档案（同档案重复调用会抛 IntegrityError，调用方先查后建）。"""
    row = PlayerProfile(
        membership_type=membership_type,
        membership_id=str(membership_id),
        bungie_name=bungie_name,
        display_name=display_name,
        status=status,
        last_query_at=utcnow(),
        created_at=utcnow(),
    )
    session.add(row)
    await session.commit()
    await session.refresh(row)
    return row


async def touch_profile(
    session: AsyncSession, membership_type: int, membership_id: str, *, display_name: str = ""
) -> None:
    """刷新 last_query_at（用户任何一次主动查询都算）；顺带补显示名。"""
    row = await get_profile(session, membership_type, membership_id)
    if row is None:
        return
    row.last_query_at = utcnow()
    if display_name and display_name != row.display_name:
        row.display_name = display_name
    await session.commit()


async def update_profile_status(
    session: AsyncSession,
    profile_id: int,
    *,
    status: str | None = None,
    last_build_at: datetime | None = None,
    append_error: str | None = None,
) -> None:
    """按 id 更新档案状态（避免调用方持有可能已过期的 ORM 对象）。"""
    row = await session.get(PlayerProfile, profile_id)
    if row is None:
        return
    if status is not None:
        row.status = status
    if last_build_at is not None:
        row.last_build_at = last_build_at
    if append_error:
        row.build_error = (row.build_error + " | " + append_error)[-2000:]
    await session.commit()


async def get_player_data(
    session: AsyncSession, membership_type: int, membership_id: str, data_type: str
) -> object | None:
    """读一份档案数据；不存在返回 None，损坏按不存在处理。"""
    result = await session.execute(
        select(PlayerData).where(
            PlayerData.membership_type == membership_type,
            PlayerData.membership_id == str(membership_id),
            PlayerData.data_type == data_type,
        )
    )
    row = result.scalar_one_or_none()
    if row is None:
        return None
    try:
        return json.loads(row.json_data)
    except json.JSONDecodeError:
        return None


async def get_player_data_row(
    session: AsyncSession, membership_type: int, membership_id: str, data_type: str
) -> tuple[object | None, datetime | None]:
    """读一份档案数据 **+ updated_at**（卡片层做 24h 新鲜度判定用）。

    返回 (数据, 更新时间)；不存在 / 损坏返回 (None, None)。
    """
    result = await session.execute(
        select(PlayerData).where(
            PlayerData.membership_type == membership_type,
            PlayerData.membership_id == str(membership_id),
            PlayerData.data_type == data_type,
        )
    )
    row = result.scalar_one_or_none()
    if row is None:
        return (None, None)
    try:
        return (json.loads(row.json_data), row.updated_at)
    except json.JSONDecodeError:
        return (None, None)


async def set_player_data(
    session: AsyncSession,
    membership_type: int,
    membership_id: str,
    data_type: str,
    value: object,
) -> None:
    """写一份档案数据（upsert；每步独立保存，互不影响）。"""
    payload = json.dumps(value, ensure_ascii=False, default=str)
    result = await session.execute(
        select(PlayerData).where(
            PlayerData.membership_type == membership_type,
            PlayerData.membership_id == str(membership_id),
            PlayerData.data_type == data_type,
        )
    )
    row = result.scalar_one_or_none()
    if row is None:
        session.add(
            PlayerData(
                membership_type=membership_type,
                membership_id=str(membership_id),
                data_type=data_type,
                json_data=payload,
                updated_at=utcnow(),
            )
        )
    else:
        row.json_data = payload
        row.updated_at = utcnow()
    await session.commit()


async def delete_player_data(
    session: AsyncSession,
    membership_type: int,
    membership_id: str,
    data_types: list[str] | None = None,
) -> int:
    """删除档案数据（data_types=None 删全部，即 180 天终极清理）。"""
    stmt = delete(PlayerData).where(
        PlayerData.membership_type == membership_type,
        PlayerData.membership_id == str(membership_id),
    )
    if data_types is not None:
        stmt = stmt.where(PlayerData.data_type.in_(data_types))
    result = await session.execute(stmt)
    await session.commit()
    return int(result.rowcount or 0)


async def list_profiles(
    session: AsyncSession,
    *,
    statuses: list[str] | None = None,
    no_query_before: datetime | None = None,
    limit: int = 500,
) -> list[PlayerProfile]:
    """按状态 / 久未查询列档案（清理任务用）。"""
    stmt = select(PlayerProfile)
    if statuses:
        stmt = stmt.where(PlayerProfile.status.in_(statuses))
    if no_query_before is not None:
        stmt = stmt.where(PlayerProfile.last_query_at < no_query_before)
    result = await session.execute(stmt.order_by(PlayerProfile.last_query_at).limit(limit))
    return list(result.scalars().all())


async def delete_member_cache_rows(
    session: AsyncSession,
    prefixes: list[str],
    membership_type: int,
    membership_id: str,
    exact_keys: list[str] | None = None,
) -> int:
    """按前缀 + 档案标识删 KV 缓存行（PGCR / 导师等跨模式缓存）。

    key 形如 `pgcr:...:{mt}:{mid}:...` / `sherpa:...:{mt}:{mid}...`，
    没有统一的前缀+档案两段式可精确等值匹配的键名，因此用前缀粗筛 +
    `"{mt}:{mid}"` 子串精筛，在 Python 侧逐条判定后删除。
    `exact_keys` 用于无前缀的裸键（如 Metrics/账号统计的 `{mt}:{mid}`）。
    """
    result = await session.execute(
        select(Cache).where(or_(*[Cache.cache_key.like(p + "%") for p in prefixes]))
    )
    token = f"{membership_type}:{membership_id}"
    doomed = [row for row in result.scalars().all() if token in row.cache_key]
    removed = len(doomed)
    if exact_keys:
        wanted = sorted({k for k in exact_keys if k})
        result2 = await session.execute(select(Cache).where(Cache.cache_key.in_(wanted)))
        exact_rows = list(result2.scalars().all())
        removed += len(exact_rows)
        doomed.extend(exact_rows)
    for row in doomed:
        await session.delete(row)
    await session.commit()
    return removed
