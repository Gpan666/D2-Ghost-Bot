# -*- coding: utf-8 -*-
"""机灵大哥 · QQ 机器人入口。

本文件只做「启动编排」，不含任何业务逻辑。职责共八项：

    1. 定位飞牛 fnOS 上的绝对路径（config / data / logs / src）；
    2. 读取 dotenv 配置（统一走 core.config），交给 NoneBot 初始化 Driver 与 Config；
    3. 注册 **QQ 开放平台官方适配器**（nonebot.adapters.qq，Webhook 模式）；
    4. 按 pyproject.toml 的 [tool.nonebot].plugin_dirs 注册插件目录；
    5. 把 loguru 文件日志挂到 logs 目录；
    6. 启动时建表（init_db）并打印配置自检结果；
    7. 启动 / 停止 OAuth 回调服务器（独立端口，见 core/oauth_server.py）；
    8. **后台**下载 / 更新本地 Manifest（见 core/manifest_db.py，绝不阻塞启动）；
    9. 关机时释放图片渲染用的无头 Chromium（见 core/img_renderer.py）。

适配层说明（Webhook 模式）
--------------------------
QQ 官方服务器的推送是**入站**的，因此本项目需要一个对外可达的 ASGI 服务：

    QQ 官方服务器
      → https://<YOUR_DOMAIN>/qq/webhook      （QQ 开放平台里登记的回调地址）
      → Cloudflare → Lucky → http://<NAS_LAN_IP>:18080
      → 容器 8080（NoneBot 主服务；/qq/webhook 路由由 qq 适配器注册）

鉴权：适配器对每个推送请求校验 `X-Signature-Ed25519`（密钥由 QQ_BOTS 的 secret 派生），
      并对 op=13 的验证请求回签名；换 access_token 与回发消息走**出站** HTTPS。
      `use_websocket` 为 false ⇒ 不建立任何 WebSocket 连接，不需要 NapCat 之类的协议端。

不可变约束（改动前请确认后果）：
    - 容器内路径与飞牛宿主机路径**完全一致**（均为 /app/...），
      靠 docker-compose 的「同路径挂载」实现。因此这里可以直写绝对路径，
      不需要区分「容器内 / 容器外」两套路径。
    - 非「/」开头的消息必须不做任何响应（见 .env 的 COMMAND_START）。
    - **工作目录必须是 src**：NoneBot 用 `path_to_module_name()` 推导插件模块名，
      而它依赖 `Path.cwd()`。cwd 不对会出现「插件搜到了但导入失败」。
      下面用 chdir 把这件事变成确定性行为。
"""

from __future__ import annotations

import asyncio
import os
import sys
from pathlib import Path

# ---------------------------------------------------------------------------
# 一、先修正 sys.path 与工作目录，再导入项目内模块
# ---------------------------------------------------------------------------
# 为什么放在最前面：`core` / `plugins` 都相对 src 目录导入，
# 而下面这几行本身不依赖任何项目内模块，所以可以安全地先执行。
_SRC_DIR = Path(os.environ.get("QQBOT_SRC_DIR", "/app"))
if str(_SRC_DIR) not in sys.path:
    sys.path.insert(0, str(_SRC_DIR))
# cwd 必须落在 src：决定 NoneBot 推导出的插件模块名是否为 `plugins.xxx`
if Path.cwd() != _SRC_DIR:
    os.chdir(_SRC_DIR)

import nonebot  # noqa: E402
from nonebot.adapters.qq import Adapter as QQAdapter  # noqa: E402
from nonebot.log import logger  # noqa: E402

from core import config, img_renderer, manifest_db, oauth_server  # noqa: E402
from core.database import dispose_db, init_db  # noqa: E402

# ---------------------------------------------------------------------------
# 二、初始化 NoneBot
# ---------------------------------------------------------------------------
# nonebot.init() 内部会用 Env() 决定 Environment 字样；Env 读的是「当前工作目录的
# .env」，而我们的 .env 在 CONFIG_DIR，因此显式同步一次，避免日志与实际环境不符。
# 用 setdefault：不覆盖运维通过容器环境变量显式指定的值。
os.environ.setdefault("ENVIRONMENT", config.ENVIRONMENT)

# 显式传入 env 文件（NoneBot 收到可迭代对象时按原样使用，不再拼接 ".env"）
nonebot.init(_env_file=tuple(str(path) for path in config.ENV_FILES))

# 文件日志：按天切分、保留 30 天、异步入队不阻塞事件循环。
# diagnose=False 是关键：否则异常堆栈会把局部变量快照写进日志，可能泄露 API Key、
# access_token 等凭据。
logger.add(
    str(config.LOG_DIR / "jiling_{time:YYYY-MM-DD}.log"),
    level=config.setting("LOG_LEVEL", "INFO"),
    rotation="00:00",
    retention="30 days",
    encoding="utf-8",
    enqueue=True,
    backtrace=True,
    diagnose=False,
    format=(
        "{time:YYYY-MM-DD HH:mm:ss.SSS} | {level: <8} | "
        "{name}:{function}:{line} - {message}"
    ),
)

# Webhook 路由（由 qq 适配器在 startup 时注册到主 ASGI 应用上，共三条：
# POST /qq/webhook、POST /qq/webhook/、POST /qq/）。对外只暴露第一条。
QQ_WEBHOOK_PATH = "/qq/webhook"
QQ_WEBHOOK_PUBLIC_URL = f"https://<YOUR_DOMAIN>{QQ_WEBHOOK_PATH}"

# 后台长任务（当前只有 Manifest 下载）。NoneBot 不会替我们持有 task 引用，
# 而 asyncio 对「无人引用的 task」只保留弱引用 —— 不存进集合的话，
# 任务可能在下载途中被 GC 掉（表现为「日志打了开始就没了」）。
# 用集合持有 + done_callback 自动移除，既防 GC 又不泄漏。
_BACKGROUND_TASKS: set[asyncio.Task] = set()


# ---------------------------------------------------------------------------
# 三、注册 QQ 开放平台官方适配器
# ---------------------------------------------------------------------------
# nonebot2 **没有** `nonebot.load_adapter()`（那是 nonebot1 的 API），
# 适配器注册一律走 driver.register_adapter()。这一行会在内部触发 Adapter.setup()：
#   1. 校验 driver 具备 ASGIMixin        —— Webhook 需要 ASGI 服务端；
#   2. 校验 driver 具备 HTTPClientMixin  —— 换 token / 回发消息需要 HTTP 客户端。
# 因此 .env 的 DRIVER 必须是 "~fastapi+~httpx"；只写 "~fastapi" 会在这一行
# 直接抛 RuntimeError: does not support http client requests。
_driver = nonebot.get_driver()
_driver.register_adapter(QQAdapter)


# ---------------------------------------------------------------------------
# 三·五、加载 apscheduler 插件（供「后台预取」定时任务用）
# ---------------------------------------------------------------------------
# nonebot-plugin-apscheduler 是**常规插件**：只有被加载时才会注册自己的
# startup/shutdown 钩子，把 AsyncIOScheduler 跑起来。本项目 plugin_dirs 只扫
# plugins/，所以必须显式加载，否则 scheduler 存在但永不 start（任务静默不跑）。
# 加载失败只告警：机器人主体功能不受影响，只是没有每日定时预取。
try:
    nonebot.load_plugin("nonebot_plugin_apscheduler")
    _APSCHEDULER_OK = True
except Exception as _exc:  # noqa: BLE001
    _APSCHEDULER_OK = False
    logger.warning(
        f"[startup] apscheduler 插件加载失败，定时预取不可用 | {type(_exc).__name__}: {_exc}"
    )


# ---------------------------------------------------------------------------
# 四、启动 / 停止钩子
# ---------------------------------------------------------------------------
@_driver.on_startup
async def _on_startup() -> None:
    """建表 + 配置自检 + 拉起 OAuth 回调服务。"""
    await init_db()
    logger.info(f"[startup] 数据库就绪：{config.DB_FILE}")

    missing = config.missing_required_keys()
    if missing:
        # 只告警不退出：绑定功能会明确拒绝，但其他不依赖用户令牌的指令仍可用。
        logger.warning("[startup] 以下必需配置缺失，绑定与用户级查询将不可用：" + "；".join(missing))
    else:
        logger.info(
            "[startup] 配置自检通过 | API Key={} | Client ID={} | 回调地址={}".format(
                config.masked(config.bungie_api_key()),
                config.masked(config.BUNGIE_CLIENT_ID),
                config.DESTINY_OAUTH_REDIRECT_URI,
            )
        )

    # QQ 官方机器人自检：QQ_BOTS 由适配器自己解析，这里只判断「有没有配」，
    # 绝不打印其内容（里面含 AppSecret，进日志即泄露）。
    if config.setting("QQ_BOTS"):
        logger.info(
            "[startup] 适配层 = QQ 官方机器人（Webhook）模式 | "
            f"推送路径 {QQ_WEBHOOK_PATH} | 沙箱={config.setting('QQ_IS_SANDBOX', 'false')}"
        )
        logger.info(
            f"[startup] QQ 官方后台登记的回调地址应为 {QQ_WEBHOOK_PUBLIC_URL}"
            "（需逐字符一致，不带端口）"
        )
    else:
        logger.warning(
            "[startup] 未配置 QQ_BOTS，QQ 官方适配器不会接入任何机器人。"
            "请在 config/.env.prod 填好 id / secret / token 后重启。"
        )

    # ---- Manifest（本地静态数据）----
    # 为什么放后台任务而不是 await：首次要下 36 MB + 解压 348 MB + 建索引，
    # 若在这里 await，ASGI 服务在完成前不会对外提供服务，QQ 的 Webhook
    # 验证请求会直接超时 —— 等于机器人起不来。
    # 已有且版本一致时，它在毫秒级就返回（只发一次轻量元数据请求），成本可忽略。
    if config.MANIFEST_AUTO_DOWNLOAD:
        info = manifest_db.manifest_info()
        if info["ready"]:
            logger.info(
                "[startup] 本地 Manifest 已存在 | version={} | 语言={} | 条目={} | {}".format(
                    info["version"], info["language"], info["item_count"], info["path"]
                )
            )
        else:
            logger.info("[startup] 本地 Manifest 不存在，后台开始下载（首次约 10~60 秒）")

        manifest_task = asyncio.create_task(manifest_db.refresh_manifest_in_background())
        _BACKGROUND_TASKS.add(manifest_task)
        manifest_task.add_done_callback(_BACKGROUND_TASKS.discard)
    else:
        logger.info(
            "[startup] MANIFEST_AUTO_DOWNLOAD=false，跳过自动下载"
            "（可手动执行 python -m core.manifest_db）"
        )

    # ---- 派生索引预热（/perk查询、/称号 用）----
    # 这两个指令的首次调用要全量扫 Manifest 建索引：特性→武器反查索引本机 ~3 秒、
    # NAS 上更慢，而且 QQ 的 Webhook 回执有超时限制，卡在首次调用上有可能让平台
    # 判超时重推。索引建好会落盘（data/manifest/*.json），之后启动只读缓存。
    warm_task = asyncio.create_task(_warm_gear_caches())
    _BACKGROUND_TASKS.add(warm_task)
    warm_task.add_done_callback(_BACKGROUND_TASKS.discard)

    # ---- 图片渲染：可用性探测 + Chromium 预热 ----
    # 以前只探测不启动，把 Chromium 冷启动（生产实测 0.43~1.48s）留给第一张卡去付；
    # 实测 /raid 全流程 18.73s 里它占 1.49s，重启后第一条指令必吃这一下。
    # 现在改为启动即预热（后台任务，见 _prewarm_renderer 的注释）。
    render_ok, render_reason = img_renderer.is_available()
    if render_ok:
        template_ok = config.TEMPLATE_DIR.is_dir()
        logger.info(
            "[startup] 图片渲染就绪 | playwright=可用 | 模板目录={} | 宽度={}px | 超时={}s".format(
                "存在" if template_ok else f"缺失({config.TEMPLATE_DIR})",
                config.IMG_RENDER_WIDTH,
                config.IMG_RENDER_TIMEOUT,
            )
        )
        if not template_ok:
            logger.warning("[startup] 模板目录缺失，图片卡片将全部降级为纯文本")
    else:
        logger.warning(f"[startup] 图片渲染不可用，卡片将降级为纯文本 | {render_reason}")

    # ---- Chromium 预热（省掉重启后首张卡的冷启动）----
    prewarm_task = asyncio.create_task(_prewarm_renderer())
    _BACKGROUND_TASKS.add(prewarm_task)
    prewarm_task.add_done_callback(_BACKGROUND_TASKS.discard)

    # ---- 后台预取（phase + records）：每天凌晨跑一次 ----
    # 只预取「体积小、收益大」的 pgcr:phase 与 records（见 core/prefetch.py）。
    # 注册失败只告警，绝不影响启动与主流程。
    if _APSCHEDULER_OK:
        try:
            from nonebot_plugin_apscheduler import scheduler

            from core import prefetch

            hour = config.setting_int("PREFETCH_HOUR", 3)
            minute = config.setting_int("PREFETCH_MINUTE", 0)
            tz = prefetch.prefetch_timezone()
            scheduler.add_job(
                prefetch.run_prefetch,
                trigger="cron",
                hour=hour,
                minute=minute,
                timezone=tz,
                id="prefetch_daily",
                replace_existing=True,
                coalesce=True,
                max_instances=1,
                misfire_grace_time=3600,
            )
            logger.info(
                f"[startup] 预取定时任务已注册 | 每天 {hour:02d}:{minute:02d} | 时区={tz} | "
                f"并发={config.setting_int('PREFETCH_CONCURRENCY', 8)} | "
                f"上限={config.setting_int('PREFETCH_MAX_PLAYERS', 50)} 人"
            )
        except Exception as exc:  # noqa: BLE001 - 定时任务注册失败不影响主流程
            logger.warning(
                f"[startup] 预取定时任务注册失败（不影响主流程）| {type(exc).__name__}: {exc}"
            )

        # ---- GuardianProfile 档案清理：每天一次，排在预取之后 ----
        # 预取（3:00）刚写完缓存，清理 4:30 跑：先失效 90/180 天档案的派生数据，
        # 当夜的预取还能用到留下的热数据；两者错开半小时，不抢同一波写锁。
        try:
            from core import guardian

            g_hour = config.setting_int("GUARDIAN_CLEANUP_HOUR", 4)
            g_minute = config.setting_int("GUARDIAN_CLEANUP_MINUTE", 30)
            scheduler.add_job(
                guardian.run_cleanup,
                trigger="cron",
                hour=g_hour,
                minute=g_minute,
                timezone=prefetch.prefetch_timezone(),
                id="guardian_cleanup_daily",
                replace_existing=True,
                coalesce=True,
                max_instances=1,
                misfire_grace_time=3600,
            )
            logger.info(
                f"[startup] 档案清理定时任务已注册 | 每天 {g_hour:02d}:{g_minute:02d} | "
                f"COLD>{guardian.COLD_DAYS} 天 | EXPIRED>{guardian.ARCHIVE_DAYS} 天"
            )
        except Exception as exc:  # noqa: BLE001 - 清理注册失败不影响主流程
            logger.warning(
                f"[startup] 档案清理定时任务注册失败（不影响主流程）| "
                f"{type(exc).__name__}: {exc}"
            )
    else:
        logger.info("[startup] 跳过预取定时任务（apscheduler 不可用）")


async def _prewarm_renderer() -> None:
    """启动就把无头 Chromium 拉起来，之后所有卡片共用这一个实例。

    为什么放后台任务而不是在 _on_startup 里直接 await：
    `_ensure_browser()` 要 fork 浏览器进程，慢盘/内存紧张时可能卡住；直接 await
    会把整个启动流程拖死 ⇒ ASGI 起不来 ⇒ QQ 的 Webhook 验证超时 ⇒ 机器人整体
    不可用。放后台后最坏情况只是「预热没赶上」，退化成改动前的行为（首张卡自己
    付 1~1.5s），绝不阻塞主流程。

    ⚠️⚠️ 2026-09-26 修复「预热看似成功、首张卡还是冷启动」：
    img_renderer 的 `_playwright` / `_browser` 确实是模块级全局，但 `render_html_to_png`
    里的 `_sync_loop()` 判据是 `if _loop is not loop: 全部丢弃`。而**预热路径根本不经过
    `_sync_loop()`** ⇒ 预热完 `_loop` 仍然是 None ⇒ 第一次渲染时 `loop is not None`
    成立 ⇒ 判定「换了 loop」⇒ 把刚预热好的 Browser **连同 Playwright 句柄一起丢掉**，
    然后 `_ensure_browser()` 再启动一次。表现就是日志里同时出现
    「[startup] Chromium 预热完成」和「[render] 启动无头 Chromium」。
    修法：预热前先调一次 `_sync_loop()`，把全局状态**锚定到当前 loop**，
    之后渲染再调 `_sync_loop()` 时 `_loop is loop` 成立 ⇒ 复用预热实例。
    """
    try:
        ok, reason = img_renderer.is_available()
        logger.info(f"[startup] 预热检查 | available={ok} | reason={reason or '-'}")
        if not ok:
            logger.warning(f"[startup] 跳过 Chromium 预热 | {reason}")
            return
        # ★ 关键一行：先把全局状态锚定到当前 event loop（见上面 docstring 的踩坑说明）
        img_renderer._sync_loop()
        await img_renderer._ensure_browser()
        logger.info("[startup] Chromium 预热完成")
    except Exception as exc:  # noqa: BLE001 —— 预热失败只降级，绝不影响启动
        logger.warning(f"[startup] Chromium 预热失败（不影响启动）：{type(exc).__name__}: {exc}")


async def _warm_gear_caches() -> None:
    """等 Manifest 就绪后，把 /perk查询 与 /称号 的派生索引先建出来（失败只记日志）。

    为什么需要：这两个索引是「全量扫 Manifest」的产物，第一次调用现场建会让
    那一条消息等十几秒；QQ 的 Webhook 回执有时限，首次调用正好撞上就可能被平台
    判超时。索引落盘后（data/manifest/*.json）后续启动是毫秒级读取。
    """
    from core import gear_catalog

    # Manifest 是后台下载的，这里轮询等它就绪（最多等 15 分钟，够慢盘的 NAS 下完）
    for _ in range(180):
        if manifest_db.manifest_ready():
            break
        await asyncio.sleep(5)
    else:
        logger.warning("[warmup] 等 Manifest 就绪超时，跳过派生索引预热")
        return

    try:
        titles = await gear_catalog.load_title_catalog()
        logger.info(f"[warmup] 称号目录就绪 | 条目={len(titles)}")
    except Exception as exc:  # noqa: BLE001 - 预热失败绝不能影响启动
        logger.warning(f"[warmup] 称号目录预热失败（忽略）| {type(exc).__name__}: {exc}")

    try:
        index = await gear_catalog._perk_weapon_index()
        logger.info(
            f"[warmup] 特性→武器反查索引就绪 | 插件={len(index)} | "
            f"关联武器={len({w for ids in index.values() for w in ids})}"
        )
    except Exception as exc:  # noqa: BLE001
        logger.warning(f"[warmup] 特性索引预热失败（忽略）| {type(exc).__name__}: {exc}")

    # ---- Manifest 全表扫描预热（/raid、/地牢、/称号 用）----
    # 这三张定义表都是「首次全表 JSON 解析」很贵：冷路径实测 活动=675ms / 成就=372ms
    # （解析 4061 + 6168 条 JSON），首卡必吃这 ~1s。结果在 manifest_db 里已按 manifest
    # 文件 mtime 缓存（比固定 TTL 更准：manifest 不变就永久有效、一变更即刻失效），
    # 这里只需在启动时把缓存「捂热」，重启后的第一条指令就不再付这一秒。
    try:
        acts = await manifest_db.list_activity_definitions()
        recs = await manifest_db.list_record_definitions()
        mets = await manifest_db.list_metric_definitions()
        logger.info(
            f"[warmup] Manifest 全表扫描预热就绪 | 活动={len(acts)} | "
            f"成就={len(recs)} | 指标={len(mets)}"
        )
    except Exception as exc:  # noqa: BLE001 - 预热失败绝不能影响启动
        logger.warning(f"[warmup] Manifest 全表扫描预热失败（忽略）| {type(exc).__name__}: {exc}")


@_driver.on_shutdown
async def _on_shutdown() -> None:
    """释放数据库连接池，并取消仍在跑的后台任务。"""
    # 取消时机可能在下载途中，后台线程（解压 / 建索引）无法被真正中断，
    # 但它写的是 .tmp 文件，不会破坏已有的正式库 —— 下次启动重下即可。
    for task in list(_BACKGROUND_TASKS):
        task.cancel()
    _BACKGROUND_TASKS.clear()

    await dispose_db()
    logger.info("[shutdown] 数据库连接池已释放")

    # 关闭图片渲染常驻的 Chromium 进程（未启动过时是空操作）
    await img_renderer.close_browser()


# OAuth 回调服务（独立端口，与主服务同事件循环）
oauth_server.setup(_driver)


# ---------------------------------------------------------------------------
# 五、注册插件目录
# ---------------------------------------------------------------------------
# 插件目录集中声明在 pyproject.toml 的 [tool.nonebot].plugin_dirs（绝对路径），
# 与 nb-cli 等官方工具链保持一致；目录中以 `_` 开头的模块不会被加载。
PYPROJECT_FILE = config.SRC_DIR / "pyproject.toml"
if not PYPROJECT_FILE.is_file():
    raise FileNotFoundError(f"缺少项目文件：{PYPROJECT_FILE}")
nonebot.load_from_toml(str(PYPROJECT_FILE))

_PLUGINS = sorted(plugin.name for plugin in nonebot.get_loaded_plugins())
logger.info(f"[startup] 已加载插件：{_PLUGINS or '（无）'}")


# ---------------------------------------------------------------------------
# 六、启动
# ---------------------------------------------------------------------------
if __name__ == "__main__":
    logger.info(
        "机灵大哥启动 | env={} | 适配层=QQ 官方机器人(Webhook) | "
        "ASGI 监听 {}:{} | QQ 推送 {} | Bungie 回调 {}:{} | db={}".format(
            config.ENVIRONMENT,
            config.setting("HOST", "0.0.0.0"),
            config.setting("PORT", "8080"),
            QQ_WEBHOOK_PUBLIC_URL,
            config.DESTINY_OAUTH_HOST,
            config.DESTINY_OAUTH_PORT,
            config.DB_FILE,
        )
    )
    # HOST / PORT 由 .env 提供，nonebot.run() 会透传给 Driver
    nonebot.run()
