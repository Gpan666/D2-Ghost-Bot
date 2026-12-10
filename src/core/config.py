# -*- coding: utf-8 -*-
"""机灵大哥 · 配置中心（唯一来源）。

为什么单独抽一个模块
--------------------
`bot.py`（读 dotenv 决定加载哪些文件）、`core/*`（连数据库、调 Bungie）、
`plugins/*`（生成授权链接、验签 state）三处都需要读环境变量。
若各写一份，会出现「加载顺序不一致」「默认值不一致」这类难以定位的问题。
因此这里集中解析一次，其余模块一律 `from core.config import ...`。

优先级：**真实环境变量 > dotenv 文件（后者覆盖前者）> 代码默认值**。

密钥策略：
    - 代码里**不出现任何真实密钥**，也不给密钥设默认值；
    - 密钥只从 `/app/config/.env.prod` 读取；
    - 缺失时通过 `require()` / `missing_required_keys()` **显式报错**，绝不静默降级。
"""

from __future__ import annotations

import os
from pathlib import Path

from dotenv import dotenv_values

# ---------------------------------------------------------------------------
# 一、定位配置文件
# ---------------------------------------------------------------------------
# 配置目录必须有个写死的默认值：否则会陷入「要先读 .env，才知道 .env 在哪」的循环。
# 允许用真实环境变量 QQBOT_CONFIG_DIR 覆盖（docker-compose / 测试脚本里可改）。
CONFIG_DIR = Path(os.environ.get("QQBOT_CONFIG_DIR", "/app/config"))

# 运行环境：prod / dev，决定叠加哪一个 .env.{environment} 覆盖文件
ENVIRONMENT = os.environ.get("ENVIRONMENT", "prod")

# 加载顺序：先 .env（公共项），再用 .env.{environment} 覆盖同名键（密钥 / 生产差异项）
ENV_FILES: list[Path] = [CONFIG_DIR / ".env"]
_ENV_OVERRIDE = CONFIG_DIR / f".env.{ENVIRONMENT}"
if _ENV_OVERRIDE.is_file():
    ENV_FILES.append(_ENV_OVERRIDE)

# 解析一次，后续所有取值都查这张表（值不会为 None，过滤掉空键）
_DOTENV: dict[str, str] = {}
for _path in ENV_FILES:
    _DOTENV.update({k: v for k, v in dotenv_values(_path).items() if v is not None})

# ---------------------------------------------------------------------------
# 二、取值接口
# ---------------------------------------------------------------------------


def setting(key: str, default: str = "") -> str:
    """按「环境变量 > dotenv 文件 > 默认值」取字符串配置。"""
    value = os.environ.get(key) or _DOTENV.get(key)
    return value if value else default


def setting_int(key: str, default: int) -> int:
    """取整数配置；非法值回退默认值（避免一个笔误让整个服务起不来）。"""
    raw = setting(key, "")
    if not raw:
        return default
    try:
        return int(str(raw).strip())
    except ValueError:
        return default


def setting_bool(key: str, default: bool = False) -> bool:
    """取布尔配置，接受 1/true/yes/on（大小写不敏感）。"""
    raw = setting(key, "").strip().lower()
    if not raw:
        return default
    return raw in {"1", "true", "yes", "on"}


def require(key: str) -> str:
    """取**必需**配置，缺失即抛错。

    用于密钥类配置：宁可启动失败并打印明确的键名，也不要拿空 Key 去调 Bungie API
    后返回一堆看不懂的 403 —— 那才是真正的排查灾难。
    """
    value = setting(key, "")
    if not value:
        raise RuntimeError(
            f"缺少必需配置项 {key}。请在 {CONFIG_DIR / f'.env.{ENVIRONMENT}'} 中补齐后重启。"
        )
    return value


# ---------------------------------------------------------------------------
# 三、飞牛 fnOS 绝对路径规范
# ---------------------------------------------------------------------------
# 容器内路径与宿主机完全一致（docker-compose「同路径挂载」），因此这些值在两边都成立。
DATA_DIR = Path(setting("QQBOT_DATA_DIR", "/app/data"))
LOG_DIR = Path(setting("QQBOT_LOG_DIR", "/app/logs"))
SRC_DIR = Path(setting("QQBOT_SRC_DIR", "/app"))

# 本地 SQLite：绑定关系、缓存等持久化数据都落在这里
DB_FILE = DATA_DIR / setting("QQBOT_DB_FILENAME", "jiling.db")
DB_URL = f"sqlite+aiosqlite:///{DB_FILE}"

# 本地 Manifest 目录（下载与查询见 core/manifest_db.py）。
# 里面会有 world_sql_content.db（解压后的静态数据）+ manifest_meta.json（版本元数据）。
# 需要约 1.5 GB 可用空间：下载中的 zip + 解压出的 SQLite + 派生名称索引表。
MANIFEST_DIR = Path(setting("MANIFEST_DIR", str(DATA_DIR / "manifest")))

# ---- 图片渲染（见 core/img_renderer.py）----
# 模板目录：src/templates/。它属于**源码**（随 src 一起以只读方式挂进容器），
# 因此不进下面的 mkdir 自愈列表 —— 缺模板是「代码没传全」，应当立刻报错而不是悄悄建空目录。
TEMPLATE_DIR = Path(setting("TEMPLATE_DIR", str(SRC_DIR / "templates")))
# 渲染输出宽度（px，高度由内容自适应）与单次渲染的总超时（秒）。
# 超时默认 60：/raid、/地牢 是全副本 × 全难度的长卡（30+ 行 + 十几张封面图），
# 30s 在慢盘 / 冷缓存下会偶发超时。
IMG_RENDER_WIDTH = setting_int("IMG_RENDER_WIDTH", 800)
IMG_RENDER_TIMEOUT = setting_int("IMG_RENDER_TIMEOUT", 60)

# ---- 图片本地缓存（见 core/image_cache.py）----
# 容器渲染时**不联网**：卡片里的武器图标 / 框架图标 / perk 图标 / 武器截图
# 必须提前从 www.bungie.net 下到本地，模板再用 file:// 引用。
# 下设两个子目录（由 image_cache 按需创建）：
#     images/icons/        物品图标、框架图标、perk 图标
#     images/screenshots/  武器截图
# 注意它挂在 DATA_DIR 下而不是 SRC_DIR 下：src 是**只读**挂载，写不进去。
IMAGE_CACHE_DIR = Path(setting("IMAGE_CACHE_DIR", str(DATA_DIR / "images")))

# 目录自愈：宿主机挂载点首次创建时可能为空
for _directory in (CONFIG_DIR, DATA_DIR, LOG_DIR, MANIFEST_DIR, IMAGE_CACHE_DIR):
    _directory.mkdir(parents=True, exist_ok=True)

# ---------------------------------------------------------------------------
# 四、Bungie API 与 OAuth
# ---------------------------------------------------------------------------
# ---- 密钥类（无默认值，缺失时由 require() / missing_required_keys() 暴露）----
BUNGIE_CLIENT_ID = setting("BUNGIE_CLIENT_ID", "")
BUNGIE_CLIENT_SECRET = setting("BUNGIE_CLIENT_SECRET", "")
OAUTH_STATE_SECRET = setting("OAUTH_STATE_SECRET", "")

# Bungie API Key（会以 X-API-Key 请求头发给 Bungie，属账号级凭据，不可外泄）。
# 兼容旧键名 QQBOT_BUNGIE_API_KEY：骨架第一阶段用的是这个名字，避免升级即挂。
BUNGIE_API_KEY_ENV = "BUNGIE_API_KEY"
_LEGACY_API_KEY_ENV = "QQBOT_BUNGIE_API_KEY"


def bungie_api_key() -> str:
    """取 Bungie API Key，优先新键名，回退旧键名。"""
    return setting(BUNGIE_API_KEY_ENV, "") or setting(_LEGACY_API_KEY_ENV, "")

# ---- 非密钥类（有合理默认值，缺失也能跑）----
# 用户浏览器与 Bungie 重定向都使用这个**不带端口**的 HTTPS 地址，
# 必须与 Bungie 开发者门户里登记的 Redirect URL 逐字符一致。
DESTINY_OAUTH_REDIRECT_URI = setting(
    "DESTINY_OAUTH_REDIRECT_URI", "https://<YOUR_DOMAIN>/callback"
)
# OAuth 回调服务器在**容器内**监听的端口；宿主机由 18765 映射到它。
DESTINY_OAUTH_HOST = setting("DESTINY_OAUTH_HOST", "0.0.0.0")
DESTINY_OAUTH_PORT = setting_int("DESTINY_OAUTH_PORT", 8765)

# ---- 业务默认值 ----
BUNGIE_LOCALE = setting("QQBOT_BUNGIE_LOCALE", "zh-chs")
# Manifest 的语言版本：决定 mobileWorldContentPaths 取哪一份（zh-chs / zh-cht / en …）。
# 注意它和 BUNGIE_LOCALE 是两件事：前者是「下载哪份清单」，后者是「API 返回什么语言」。
# 实测中文清单里装备名是中文（"隼月"），符合 /武器 的检索预期。
BUNGIE_MANIFEST_LANGUAGE = setting("BUNGIE_MANIFEST_LANGUAGE", "zh-chs")
# 启动时是否在**后台**自动检查 / 下载 Manifest。
#   生产保持 true：首次启动自动就绪，之后只发一次轻量版本请求（约 0.6s）即跳过。
#   测试 / CI 关掉：冒烟测试用的是全新临时数据目录，开着就每个用例都真下 36 MB
#   （还会写 400 MB 到临时盘），既慢又不确定。关掉后可用 CLI 手动下载。
MANIFEST_AUTO_DOWNLOAD = setting_bool("MANIFEST_AUTO_DOWNLOAD", True)
API_TIMEOUT = setting_int("QQBOT_API_TIMEOUT", 15)
# OAuth state 有效期（秒）。默认 15 分钟：足够用户登录 Bungie，又不至于长期可重放。
OAUTH_STATE_TTL = setting_int("QQBOT_OAUTH_STATE_TTL", 900)

# Bungie 官方 OAuth 端点（摘自 Bungie-net/api Wiki「OAuth Documentation」）。
# 允许用同名环境变量覆盖：仅用于本地冒烟测试指向 mock 服务，
# 生产环境不要设置这些变量（默认值即官方地址）。
BUNGIE_AUTHORIZE_URL = setting(
    "BUNGIE_AUTHORIZE_URL", "https://www.bungie.net/en/OAuth/Authorize"
)
BUNGIE_TOKEN_URL = setting(
    "BUNGIE_TOKEN_URL", "https://www.bungie.net/Platform/App/OAuth/Token/"
)
BUNGIE_MEMBERSHIP_URL = setting(
    "BUNGIE_MEMBERSHIP_URL",
    "https://www.bungie.net/Platform/User/GetMembershipsForCurrentUser/",
)
BUNGIE_API_BASE = setting("BUNGIE_API_BASE", "https://www.bungie.net/Platform")


def missing_required_keys() -> list[str]:
    """返回当前缺失的**必需密钥键名**（空列表 = 配置齐全）。

    启动时调用，把「配置不全」变成一条明确的启动日志，而不是运行期的 401/403。
    """
    required = {
        BUNGIE_API_KEY_ENV: "Bungie API Key（X-API-Key 请求头）",
        "BUNGIE_CLIENT_ID": "Bungie OAuth 应用 Client ID",
        "OAUTH_STATE_SECRET": "OAuth state HMAC 签名密钥",
    }
    missing = [f"{k}（{v}）" for k, v in required.items() if not setting(k, "")]
    # API Key 允许用旧键名兜底：只有新旧都没配才算缺失。
    if any(item.startswith(BUNGIE_API_KEY_ENV) for item in missing) and setting(
        _LEGACY_API_KEY_ENV, ""
    ):
        missing = [m for m in missing if not m.startswith(BUNGIE_API_KEY_ENV)]
    return missing


def masked(value: str, keep: int = 4) -> str:
    """把密钥打码后再进日志：只保留首尾少量字符。

    日志里出现完整密钥是最常见的泄露途径，所有涉及密钥的日志都必须走这里。
    """
    if not value:
        return "<空>"
    if len(value) <= keep * 2:
        return "*" * len(value)
    return f"{value[:keep]}...{value[-keep:]}（len={len(value)}）"
