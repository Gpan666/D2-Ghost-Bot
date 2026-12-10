# -*- coding: utf-8 -*-
"""机灵大哥 · 数据模型（SQLAlchemy 2.0 DeclarativeBase 风格）。

两张表：
    users —— 用户标识与 Bungie 档案的绑定关系 + OAuth 凭据
    cache —— 通用 KV 缓存（Bungie 接口返回、激活码等），带过期时间

字段类型上的两个刻意选择
------------------------
1. **所有「大整数 ID」都用字符串存**（qq_id / bungie_membership_id）。
   Bungie 的 membershipId 是 64 位无符号量级（如 4611686018484639822），
   QQ 号也已逼近 32 位上限。存成整数迟早会遇到溢出或跨库不一致；
   字符串既无损又便于直接拼进 URL。
2. **所有时间都存「UTC 且不带时区」的 naive datetime**。
   SQLite 没有原生时区类型，SQLAlchemy 写入时会静默丢掉 tzinfo，
   若代码里混用 aware / naive，`token_expires_at > now()` 这类比较会直接抛异常。
   因此统一约定：库里一律 naive UTC，取出来用时按需要用 `as_utc()` 补时区。

迁移提示（OneBot → QQ 开放平台官方机器人）
------------------------------------------
`qq_id` 这一**列名保留**（避免改表迁移），但它存的内容变了：
    - OneBot v11 时代：真实 QQ 号（纯数字）；
    - QQ 官方机器人时代：**用户 openid**（形如 A1B2C3D4... 的字母数字串）——官方接口
      不下发 QQ 号，`event.get_user_id()` 返回的就是 openid。
结论：旧库里按 QQ 号存的记录**迁移后全部对不上号**（等价于需要重新绑定）。
"""

from __future__ import annotations

from datetime import datetime, timedelta, timezone

from sqlalchemy import DateTime, Index, Integer, String, Text, UniqueConstraint
from sqlalchemy.orm import DeclarativeBase, Mapped, mapped_column


def utcnow() -> datetime:
    """返回「当前 UTC 时间」。返回 naive datetime —— 与库中存储约定保持一致。"""
    return datetime.now(timezone.utc).replace(tzinfo=None)


def as_utc(value: datetime | None) -> datetime | None:
    """把库中取出的 naive datetime 标记为 UTC（用于与 timezone-aware 时间比较）。"""
    if value is None:
        return None
    return value if value.tzinfo else value.replace(tzinfo=timezone.utc)


class Base(DeclarativeBase):
    """所有模型的基类。`Base.metadata.create_all()` 即建表入口（见 database.init_db）。"""


class User(Base):
    """一名用户与其 Bungie 档案的绑定关系。

    唯一性由 `qq_id` 保证：一个用户标识同时只能绑定一个 Bungie 档案，
    换绑必须先 `/解绑`（业务层约束，见 plugins/bind.py）。
    """

    __tablename__ = "users"
    __table_args__ = (
        UniqueConstraint("qq_id", name="uq_users_qq_id"),
        # 后续按 Bungie 档案反查用户（如定时任务按玩家聚合同伴）会用到
        Index("ix_users_membership", "bungie_membership_id", "bungie_membership_type"),
    )

    id: Mapped[int] = mapped_column(Integer, primary_key=True, autoincrement=True)

    # 用户标识。**列名沿用 qq_id**（避免改表），实际存的是 QQ 官方机器人的 openid：
    # 形如 A1B2C3D4E5F6...(通常 32 位十六进制)，故按 64 留冗余。
    # 说明：SQLite 不强制 VARCHAR 长度，这里改宽主要是语义正确 + 便于日后换库。
    qq_id: Mapped[str] = mapped_column(String(64), nullable=False, unique=True, index=True)

    # Bungie 档案标识
    bungie_membership_id: Mapped[str | None] = mapped_column(String(32), nullable=True, index=True)
    # 1=Xbox 2=PSN 3=Steam 4=战网 5=Stadia 6=Epic 254=BungieNext
    bungie_membership_type: Mapped[int | None] = mapped_column(Integer, nullable=True)
    # 展示名：Bungie 新版用 bungieGlobalDisplayName，旧版用 displayName，取到哪个存哪个
    display_name: Mapped[str | None] = mapped_column(String(64), nullable=True)

    # OAuth 凭据。
    # 安全提示：这是明文存储，访问控制完全依赖 jiling.db 的文件权限
    # （宿主机 uid 1000 独占，容器同身份运行）。不要在容器内额外暴露该文件。
    access_token: Mapped[str | None] = mapped_column(Text, nullable=True)
    refresh_token: Mapped[str | None] = mapped_column(Text, nullable=True)
    token_expires_at: Mapped[datetime | None] = mapped_column(DateTime, nullable=True)

    created_at: Mapped[datetime] = mapped_column(DateTime, nullable=False, default=utcnow)
    updated_at: Mapped[datetime] = mapped_column(
        DateTime, nullable=False, default=utcnow, onupdate=utcnow
    )

    def __repr__(self) -> str:  # pragma: no cover - 调试用
        return (
            f"<User qq_id={self.qq_id} membership={self.bungie_membership_type}"
            f"/{self.bungie_membership_id} name={self.display_name!r}>"
        )

    @property
    def is_bound(self) -> bool:
        """是否已拿到可用的 Bungie 档案。"""
        return bool(self.bungie_membership_id and self.bungie_membership_type)

    def is_token_expired(self, skew_seconds: int = 60) -> bool:
        """访问令牌是否已过期（默认提前 60 秒判过期，留出请求往返时间）。"""
        expires = as_utc(self.token_expires_at)
        if expires is None:
            return True
        return expires <= datetime.now(timezone.utc) + timedelta(seconds=skew_seconds)


class Cache(Base):
    """通用 KV 缓存。

    `cache_value` 存 JSON 文本而非结构化列：不同接口的返回形状差异很大，
    用 JSON 可以一个表装下所有类型，读取方按自己的 schema 反序列化。
    过期判定的权威依据是 `expires_at`；不做物理删除，由 `purge_expired()` 定期清理。
    """

    __tablename__ = "cache"
    __table_args__ = (UniqueConstraint("cache_key", name="uq_cache_key"),)

    id: Mapped[int] = mapped_column(Integer, primary_key=True, autoincrement=True)
    cache_key: Mapped[str] = mapped_column(String(255), nullable=False, unique=True, index=True)
    cache_value: Mapped[str] = mapped_column(Text, nullable=False)
    # 过期时间；为 NULL 表示永不过期
    expires_at: Mapped[datetime | None] = mapped_column(DateTime, nullable=True)
    created_at: Mapped[datetime] = mapped_column(DateTime, nullable=False, default=utcnow)

    def __repr__(self) -> str:  # pragma: no cover - 调试用
        return f"<Cache key={self.cache_key!r} expires_at={self.expires_at}>"

    def is_expired(self) -> bool:
        """是否已过期（expires_at 为空表示永不过期）。"""
        expires = as_utc(self.expires_at)
        if expires is None:
            return False
        return expires <= datetime.now(timezone.utc)


# ---------------------------------------------------------------------------
# GuardianProfile 玩家档案（2026-10-14 新增，见 core/guardian.py）
# ---------------------------------------------------------------------------
# 设计取舍（为什么不在 users 表上扩列）：
#   users 表一行 = 一条 QQ↔Bungie 绑定，是「账号凭据」表；玩家档案是「数据资产」表，
#   一个 Bungie 档案可能被多个 QQ 号绑定（同一人两个号），档案内容按
#   (membership_type, membership_id) 唯一、与绑定关系解耦，单独建表。
class PlayerProfile(Base):
    """玩家档案主表：一行一个 Bungie 档案（按 membership_type+membership_id 唯一）。

    status 取值（BUILDING / ACTIVE / COLD / EXPIRED，见 core/guardian.py）：
        BUILDING —— 建档/重建进行中（后台任务在跑）；
        ACTIVE  —— 数据就绪，90 天内有查询；
        COLD    —— 90 天无查询，已清 PGCR/图片/临时缓存，保留身份；
        EXPIRED —— 180 天无查询，已清全部派生数据，只留身份行（避免重新绑定）。
    """

    __tablename__ = "player_profile"
    __table_args__ = (
        UniqueConstraint(
            "membership_type", "membership_id", name="uq_player_profile_member"
        ),
    )

    id: Mapped[int] = mapped_column(Integer, primary_key=True, autoincrement=True)
    membership_type: Mapped[int] = mapped_column(Integer, nullable=False, index=True)
    membership_id: Mapped[str] = mapped_column(String(64), nullable=False, index=True)
    # Bungie 侧显示名（global/unique name 与 display name 都可能是它）
    bungie_name: Mapped[str] = mapped_column(String(128), nullable=False, default="")
    display_name: Mapped[str] = mapped_column(String(128), nullable=False, default="")
    created_at: Mapped[datetime] = mapped_column(DateTime, nullable=False, default=utcnow)
    # 用户任何一次主动查询都刷新（last_query_at 是清理判定的唯一时钟）
    last_query_at: Mapped[datetime] = mapped_column(DateTime, nullable=False, default=utcnow)
    # 上一次成功构建完成的时刻（Profile/Metrics 24h 刷新策略的时间锚点）
    last_build_at: Mapped[datetime | None] = mapped_column(DateTime, nullable=True)
    status: Mapped[str] = mapped_column(String(16), nullable=False, default="BUILDING", index=True)
    # 最近一次构建的错误摘要（空 = 无错误）；每步独立失败只追加不清零历史
    build_error: Mapped[str] = mapped_column(Text, nullable=False, default="")

    def __repr__(self) -> str:  # pragma: no cover - 调试用
        return (
            f"<PlayerProfile {self.membership_type}/{self.membership_id} "
            f"status={self.status}>"
        )


class PlayerData(Base):
    """玩家档案数据表：一个 (档案, data_type) 一份 JSON。

    data_type ∈ profile / metrics / raid_history / dungeon_history / sherpa / dayone / titles。
    每步**独立保存**：某一步失败只缺那一行，绝不影响其他行（导师失败仍保留生涯数据）。
    json_data 一律经 DAO 的 json.dumps 序列化（与 Cache 同约定）。
    """

    __tablename__ = "player_data"
    __table_args__ = (
        UniqueConstraint(
            "membership_type", "membership_id", "data_type",
            name="uq_player_data_slot",
        ),
    )

    id: Mapped[int] = mapped_column(Integer, primary_key=True, autoincrement=True)
    membership_type: Mapped[int] = mapped_column(Integer, nullable=False, index=True)
    membership_id: Mapped[str] = mapped_column(String(64), nullable=False, index=True)
    data_type: Mapped[str] = mapped_column(String(32), nullable=False, index=True)
    json_data: Mapped[str] = mapped_column(Text, nullable=False)
    updated_at: Mapped[datetime] = mapped_column(DateTime, nullable=False, default=utcnow)

    def __repr__(self) -> str:  # pragma: no cover - 调试用
        return f"<PlayerData {self.membership_type}/{self.membership_id}:{self.data_type}>"
