# -*- coding: utf-8 -*-
"""机灵大哥 · 图片渲染基础设施。

把 HTML（字符串或 Jinja2 模板）渲染成 PNG bytes，供 QQ 机器人作为图片消息发送。
本模块是后续所有图片卡片（武器卡 / 老九卡 / raid 卡）的公共底座，
**不含任何业务语义** —— 业务数据由调用方组装。

对外接口
--------
    render_html_to_png(html, width=800, ...)        -> bytes      # HTML 字符串直接渲染
    render_template(name, data, width=800, ...)     -> bytes      # 模板 + 数据 -> PNG
    render_template_to_html(name, data)             -> str        # 只要 HTML（离线自测用）
    close_browser()                                 -> None       # 关机时释放

设计要点（每一条都是踩过或预判到的坑）
--------------------------------------
1. **browser 全局复用**
   Chromium 冷启动 0.5~2 秒（NAS 的 Celeron J4005 上更久）。若每次渲染新起进程，
   `/武器` 的响应会稳定慢上 1~2 秒。因此只懒启动一次，之后复用同一个 `Browser`，
   但**每个渲染任务各开一个独立的 BrowserContext + Page**：context 之间互相隔离
   （cookie/缓存不串味），且单页出问题只影响那一页，便于回收。

2. **asyncio.Lock 串行化**
   单页渲染峰值内存约 100~200 MB。NAS 是低功耗小内存机器，并发渲染几路就会被
   OOM killer 干掉（表现为「机器人莫名重启」）。这里用锁把渲染排队：
   宁可排队慢一点，也不要被内核杀。锁只覆盖渲染区间，不影响事件循环里其他任务。
   ⚠️ 锁按 event loop 绑定：换 loop（pytest-asyncio 每个用例一个新 loop）就整体重置，
      否则会踩 `Lock is bound to a different event loop`。

3. **全链路超时**
   `asyncio.wait_for` 兜住「启动浏览器 + 建页 + 等字体 + 截图」的总时长。
   只在 Playwright 内部设 timeout 是不够的 —— 卡在 browser 启动阶段它根本不生效。

4. **崩溃自愈**
   browser 进程可能被 OOM killer 干掉或异常退出。每次渲染前检查
   `browser.is_connected()`，断了就丢弃句柄重建，避免后续全部渲染连带失败。

5. **失败可排查**
   异常日志里带上 HTML 的 sha256 前 12 位与长度，可把日志里的失败对回具体那次渲染。

6. **中文字体**
   容器内装了 fonts-noto-cjk（思源黑体）。渲染前显式 `await document.fonts.ready`，
   确保字体加载完成再截图，否则会截到「豆腐块」（□□□）。

7. **零外部资源 + file:// 图片**
   模板要求不引用外网。这里额外用 `context.route` 把 http(s) 子资源**全部 abort**
   并打警告：既避免容器无外网时卡在等资源上，也能立刻暴露「谁偷偷引了外链」。

   ⚠️ 卡片要显示**本地图片**（`file://`）时，页面本体必须也是 `file://` 文档 ——
   即把 HTML 落盘后 `page.goto(file://…)`。若用 `page.set_content()`（origin 为
   about:blank），Chromium 会**静默拒载**所有 `file://` 子资源：不报错、不走 route、
   `naturalWidth` 恒为 0，结果就是「图标一个都不显示」。故 `_render_once` 走落盘方案。

线程模型约束
------------
    Playwright 的 async API 必须与创建它的 event loop 同一线程。
    本项目只有一条 loop（nonebot 的），所以全局单例安全；
    **切勿**在 `asyncio.to_thread` / 子线程里调用本模块。

命令行自测（不需要 QQ、不需要装其余依赖）
------------------------------------------
    cd src && python -m core.img_renderer --out card.png
    python -m core.img_renderer --template pvp_card.html --out pvp.png
    python -m core.img_renderer --template raid_card.html --html   # 只导 HTML

共用样式底座
------------
    `src/templates/base_card.css` 由本模块读成 `base_css` 变量注入每张模板，
    模板顶部写 `<style>{{ base_css|safe }}</style>` 内联（**必须 |safe**，
    否则 autoescape 会把 CSS 里的引号转成 `&#34;`，整份样式表静默失效）。
"""

from __future__ import annotations

import argparse
import asyncio
import hashlib
import os
import shutil
import sys
import tempfile
import time
from pathlib import Path
from typing import Any

from jinja2 import Environment, FileSystemLoader, TemplateNotFound, select_autoescape
from nonebot.log import logger

from core import config

# ---------------------------------------------------------------------------
# 可选依赖：Playwright
# ---------------------------------------------------------------------------
# 刻意**延迟容错**而不是直接 import 失败：生产镜像里一定有 playwright，
# 但若某个环境没装好（或 Chromium 缺失），也不该让 bot 整个起不来 ——
# weapon.py 会捕获本模块的 RenderError 并回退成纯文本，另外 18 条指令照常可用。
try:  # pragma: no cover - 取决于运行环境
    from playwright.async_api import async_playwright

    PLAYWRIGHT_IMPORT_ERROR: str | None = None
except Exception as _exc:  # noqa: BLE001 - 任何导入期异常都降级为「不可用」
    async_playwright = None  # type: ignore[assignment]
    PLAYWRIGHT_IMPORT_ERROR = f"{type(_exc).__name__}: {_exc}"

# ---------------------------------------------------------------------------
# 常量
# ---------------------------------------------------------------------------
# 输出宽度固定（高度自适应）；viewport 高度只是个初值，full_page 截图会按内容撑高
DEFAULT_WIDTH = config.IMG_RENDER_WIDTH
DEFAULT_HEIGHT = 600
# 单次渲染总超时（秒），含「启动浏览器」的时间
DEFAULT_TIMEOUT = float(config.IMG_RENDER_TIMEOUT)

# Chromium 启动参数（每一条都有明确理由，别随手删）
_CHROMIUM_ARGS: tuple[str, ...] = (
    # 容器以 uid 1000 非 root 运行，Chromium 的 setuid sandbox 用不了，必须关
    "--no-sandbox",
    # Docker 默认 /dev/shm 只有 64 MB，不禁用会随机崩（尤其大图）
    "--disable-dev-shm-usage",
    # 无 GPU，显式关掉省一次失败的 GPU 探测
    "--disable-gpu",
    # 截图场景不需要滚动条
    "--hide-scrollbars",
    # 统一关闭字形 hinting：不同宿主的字体 hinting 策略会让同一模板排版抖动
    "--font-render-hinting=none",
)

# 渲染时被允许放行的 URL scheme（模板应当**只**用这些，其余一律 abort）
_LOCAL_SCHEMES = ("data:", "about:", "blob:", "file:")

# 输出高度上限（px）。正常情况下卡片几百到一两千像素；超过这个量级基本是
# 模板里某处尺寸写错了（例如把某个列表整段铺开）。截断 + 告警，避免产出
# 一张 10 万像素高、QQ 打不开的图。
_MAX_SNAPSHOT_HEIGHT = 20_000

# ---- 输出体积控制：PNG 过大时改发 JPEG ----
# 卡片是深色底 + 文字/图标，JPEG(q85) 在这类内容上肉眼几乎无损，而体积通常只剩
# 1/3（/红框 实测 PNG 可达 1.3 MB，会顶到 QQ 的图片体验线）。
# ⚠️ 只对「超过阈值的大卡」转换，小卡保持无损 PNG（文字更锐利、也没有体积问题）。
_JPEG_THRESHOLD_BYTES = 300 * 1024
_JPEG_QUALITY = 85


class RenderError(RuntimeError):
    """渲染失败的统一异常基类。

    调用方（plugins/*）捕获它即可安全降级为纯文本，不必关心 Playwright 的异常谱系。
    """


class RenderTimeoutError(RenderError):
    """单次渲染超过总超时。"""


# ---------------------------------------------------------------------------
# 全局状态（绑定唯一 event loop）
# ---------------------------------------------------------------------------
_loop: asyncio.AbstractEventLoop | None = None
_playwright: Any = None
_browser: Any = None
_render_lock: asyncio.Lock | None = None
_template_env: Environment | None = None


def _sync_loop() -> asyncio.Lock:
    """把全局状态锚定到当前 event loop，返回串行锁。

    换 loop（进程重启之外，测试框架最常触发）时整体丢弃旧句柄：
    旧 loop 上的 Playwright 连接已经不能用了，留着只会抛
    `got Future attached to a different loop`。
    """
    global _loop, _playwright, _browser, _render_lock
    loop = asyncio.get_running_loop()
    if _loop is not loop:
        _loop = loop
        _playwright = None
        _browser = None
        _render_lock = asyncio.Lock()
    assert _render_lock is not None
    return _render_lock


def is_available() -> tuple[bool, str]:
    """返回 (是否可渲染, 不可用原因)。供启动自检 / 健康检查调用。"""
    if async_playwright is None:
        return False, f"playwright 未安装：{PLAYWRIGHT_IMPORT_ERROR}"
    return True, ""


async def _ensure_browser() -> Any:
    """返回可用的 Browser，必要时（首次 / 崩溃后）启动或重启。"""
    global _playwright, _browser

    if _browser is not None and _browser.is_connected():
        return _browser

    if async_playwright is None:
        raise RenderError(f"playwright 不可用：{PLAYWRIGHT_IMPORT_ERROR}")

    if _playwright is None:
        _playwright = await async_playwright().start()

    logger.info("[render] 启动无头 Chromium（首次约 0.5~2 秒，NAS 上更久）")
    started = time.perf_counter()
    _browser = await _playwright.chromium.launch(
        headless=True, args=list(_CHROMIUM_ARGS)
    )
    logger.info(
        "[render] Chromium 就绪 | version={} | 启动耗时={:.2f}s".format(
            _browser.version, time.perf_counter() - started
        )
    )
    return _browser


# ---------------------------------------------------------------------------
# Jinja2 环境
# ---------------------------------------------------------------------------
def _get_template_env() -> Environment:
    """懒加载 Jinja2 环境（模板目录不存在时抛出可读的错误）。"""
    global _template_env
    if _template_env is not None:
        return _template_env

    template_dir = config.TEMPLATE_DIR
    if not template_dir.is_dir():
        raise RenderError(
            f"模板目录不存在：{template_dir}。"
            "它属于源码（src/templates/），请确认已随 src 一起部署。"
        )

    _template_env = Environment(
        loader=FileSystemLoader(str(template_dir)),
        # autoescape 必须开：模板会被注入 Manifest 里的字段（名称、Perk 名等），
        # 一旦其中混入 < > & 之类的字符，关闭转义就等于给自己开了个 XSS 口子。
        autoescape=select_autoescape(
            enabled_extensions=("html", "htm", "xml"), default_for_string=True
        ),
        trim_blocks=True,
        lstrip_blocks=True,
        # 渲染结果不允许含未定义变量静默变空 —— 模板写错要能立刻看出来
        undefined=__import__("jinja2").StrictUndefined,
    )
    logger.debug(f"[render] 模板环境就绪 | dir={template_dir}")
    return _template_env


def _read_base_css() -> str:
    """读取共用样式底座 `templates/base_card.css` 的内容。

    读不到（文件没随 src 部署）时返回空串并**只告警**：
    缺了它卡片会退化成一堆没有样式的文本流，但**不该因此让整张卡片渲染失败** ——
    降级成「丑但能看」永远优于「一条消息都不回」。

    刻意每次都读盘而不是缓存：
      · src 是只读挂载、改模板要重启容器，运行期不会变；
      · 但缓存会让「改了 css 却没重启」的情况变得极难排查（现象和原因隔了一个进程）。
        21 张卡片共用一份 CSS，一次渲染多读 10 KB 的开销可以忽略。
    """
    path = config.TEMPLATE_DIR / "base_card.css"
    try:
        if path.is_file():
            return path.read_text(encoding="utf-8")
    except OSError as exc:  # noqa: BLE001 - 读盘异常不该炸掉渲染
        logger.warning(f"[render] 读取 base_card.css 失败：{type(exc).__name__}: {exc}")
    logger.warning(f"[render] 未找到 base_card.css（{path}），卡片将失去共用样式")
    return ""


def _resolve_template(template_name: str) -> str:
    """校验模板名，防目录穿越。Jinja 自身也会拦，这里给出更清楚的报错。"""
    name = (template_name or "").strip().lstrip("/\\")
    if not name:
        raise RenderError("render_template: 模板名不能为空")
    parts = Path(name).parts
    if any(part in ("..", "") for part in parts) or Path(name).is_absolute():
        raise RenderError(f"render_template: 非法模板名 {template_name!r}")
    if not parts[-1].endswith((".html", ".htm")):
        # 不强制，但绝大多数情况是写错了（比如漏了 .html）
        logger.warning(f"[render] 模板名不以 .html/.htm 结尾：{name}")
    return name


# ---------------------------------------------------------------------------
# 公开接口
# ---------------------------------------------------------------------------
def render_template_to_html(template_name: str, data: dict[str, Any] | None = None) -> str:
    """只做「模板 + 数据 -> HTML 字符串」，不碰浏览器。

    单独暴露出来是为了**离线自测**：CI 里可以只断言 HTML 结构（不装 Chromium），
    也方便把渲染失败的原因分成「模板错」和「浏览器错」两类。

    这里顺带把共用样式底座注入成 `base_css` 变量（见 `_read_base_css`）：

        <style>{{ base_css|safe }}</style>

    ⚠️ 模板里**必须写成 `|safe`**：Jinja 开了 autoescape（模板会被注入外部数据，
       关掉等于给自己开 XSS 口子），而 CSS 里全是双引号，不写 |safe 会被转成
       `&#34;`，整份样式表静默失效 —— 卡片退化成裸文本且不报任何错。

    注入放在**这里**而不是 render_template()：后者最终也是调本函数，
    这样 `--html` 导出、离线自检、线上渲染三条路径拿到的结果完全一致。
    """
    name = _resolve_template(template_name)
    env = _get_template_env()
    try:
        template = env.get_template(name)
    except TemplateNotFound as exc:
        raise RenderError(f"模板不存在：{name}（目录 {config.TEMPLATE_DIR}）") from exc

    # 用副本注入，绝不修改调用方传进来的 dict（调用方常把同一个 dict 复用给多张卡）
    payload: dict[str, Any] = dict(data or {})
    payload.setdefault("base_css", _read_base_css())

    try:
        return template.render(**payload)
    except Exception as exc:  # noqa: BLE001 - 模板语法/变量缺失统一包成 RenderError
        raise RenderError(f"模板渲染失败：{name} | {type(exc).__name__}: {exc}") from exc


async def render_html_to_png(
    html: str,
    width: int = DEFAULT_WIDTH,
    *,
    height: int = DEFAULT_HEIGHT,
    timeout: float | None = None,
    scale: int = 1,
) -> bytes:
    """把 HTML 字符串渲染成 PNG bytes。

    Args:
        html: 完整 HTML 文档（含 <html>/<body> 亦可）。内部会先落盘成临时
              `file://` 文档再加载 —— 这是 `file://` 本地图片能显示的前提，
              详见模块头「零外部资源 + file:// 图片」。
        width: 输出宽度（px）。高度由内容自适应，无需指定。
        height: viewport 初始高度，仅影响首屏布局计算，最终高度以内容为准。
        timeout: 总超时（秒），None 时取 config.IMG_RENDER_TIMEOUT。
        scale: 设备像素比。默认 1（即输出宽度 == width）；设 2 可得到 @2x 高清图，
               但 PNG 宽度会翻倍、体积约为 3~4 倍，QQ 侧流量与解码成本同步上升。

    Returns:
        PNG 二进制内容。

    Raises:
        ValueError: 入参非法。
        RenderTimeoutError: 超过 timeout 仍未完成。
        RenderError: 其余渲染失败（浏览器启动失败、截图失败等）。
    """
    if not html or not html.strip():
        raise ValueError("render_html_to_png: html 不能为空")
    if width <= 0:
        raise ValueError(f"render_html_to_png: width 必须为正整数，收到 {width}")
    if scale <= 0:
        raise ValueError(f"render_html_to_png: scale 必须为正整数，收到 {scale}")

    effective_timeout = float(timeout) if timeout and timeout > 0 else DEFAULT_TIMEOUT
    digest = hashlib.sha256(html.encode("utf-8")).hexdigest()[:12]
    lock = _sync_loop()
    started = time.perf_counter()

    try:
        async with lock:
            png = await asyncio.wait_for(
                _render_once(html, width=width, height=height, scale=scale),
                timeout=effective_timeout,
            )
    except asyncio.TimeoutError as exc:
        logger.error(
            "[render] 超时 | html_hash={} | len={} | width={} | timeout={:g}s".format(
                digest, len(html), width, effective_timeout
            )
        )
        raise RenderTimeoutError(
            f"渲染超时（>{effective_timeout:g}s）| html_hash={digest}"
        ) from exc
    except RenderError:
        raise
    except Exception as exc:  # noqa: BLE001 - 统一成 RenderError，便于调用方降级
        logger.error(
            "[render] 失败 | html_hash={} | len={} | width={} | {}".format(
                digest, len(html), width, f"{type(exc).__name__}: {exc}"
            )
        )
        raise RenderError(
            f"渲染失败 | html_hash={digest} | {type(exc).__name__}: {exc}"
        ) from exc

    logger.debug(
        "[render] 完成 | html_hash={} | {}x{}px | {} bytes | {:.2f}s".format(
            digest, width, 0, len(png), time.perf_counter() - started
        )
    )
    return png


async def render_template(
    template_name: str,
    data: dict[str, Any] | None = None,
    width: int = DEFAULT_WIDTH,
    *,
    height: int = DEFAULT_HEIGHT,
    timeout: float | None = None,
    scale: int = 1,
) -> bytes:
    """从 src/templates/ 加载 Jinja2 模板，注入 data 后渲染成 PNG bytes。

    参数语义与 `render_html_to_png` 完全一致，只是多了一步「模板 -> HTML」。
    """
    html = render_template_to_html(template_name, data)
    return await render_html_to_png(
        html, width=width, height=height, timeout=timeout, scale=scale
    )


# ---------------------------------------------------------------------------
# 高清卡片渲染（2 倍图 + 体积兜底）
# ---------------------------------------------------------------------------
# 卡片在 QQ 里会被手机压到屏宽显示 ⇒ **物理像素越多越清晰**（800px 的 1 倍图
# 放到手机上等于把 12px 的字压成几个像素糊成一团）。
# 用 deviceScaleFactor 放大而不是把 CSS 宽度改成 1600：后者会让所有字号/间距
# 一起翻倍重排，且 clip 与高度测量都会错位。
CARD_SCALE = 2
CARD_SCALE_FALLBACK = 1.5
CARD_MAX_BYTES = 2 * 1024 * 1024


async def render_card(
    template_name: str,
    data: dict[str, Any] | None = None,
    width: int = DEFAULT_WIDTH,
    *,
    timeout: float | None = None,
    scale: float = CARD_SCALE,
    max_bytes: int = CARD_MAX_BYTES,
) -> bytes:
    """渲染一张**高清卡片**（默认 2 倍图），超体积自动降一档重渲。

    - 2 倍图 = CSS 逻辑宽度不变、物理像素 ×2（800 → 1600px）；
    - 转 JPEG 后仍超过 ``max_bytes``（默认 2MB）→ 用 1.5 倍（1200px）**重渲一次**
      （只多一次截图编码，不重查数据、不重渲染页面数据）。
    """
    image = await render_template(
        template_name, data, width=width, timeout=timeout, scale=scale
    )
    if len(image) <= max_bytes:
        return image
    logger.info(
        "[render] 卡片体积 {:.0f}KB 超过 {}KB，{}x → {}x 重渲".format(
            len(image) / 1024, max_bytes // 1024, scale, CARD_SCALE_FALLBACK
        )
    )
    return await render_template(
        template_name, data, width=width, timeout=timeout, scale=CARD_SCALE_FALLBACK
    )


async def _render_once(html: str, *, width: int, height: int, scale: int) -> bytes:
    """单次渲染（调用方必须已持有串行锁）。"""
    browser = await _ensure_browser()

    context = await browser.new_context(
        viewport={"width": width, "height": height},
        device_scale_factor=scale,
        # 卡片不需要定位/通知等权限，收紧一点
        permissions=[],
    )
    # ⚠️ 页面本体必须落在**磁盘上的 file:// 文档**，不能用 page.set_content()。
    #    set_content 会让页面 origin = about:blank，此时 Chromium 会把 file:// 子资源
    #    （卡片里的武器图标 / 截图）**静默拒载** —— 不报错、不触发 route 回调，
    #    naturalWidth 恒为 0，卡片上就是「一个图都不显示」。四组对照实测（绝对
    #    file:// 路径 / <base href> / --allow-file-access-from-files）全部失败，
    #    只有真正的 file:// 文档才能加载同源的 file:// 图片。
    #    因此这里先把 HTML 写到临时文件，再 page.goto(file://…)。
    workdir = Path(tempfile.mkdtemp(prefix="qqbot-render-"))
    try:
        # 零外部资源：http(s) 子资源一律 abort，并留下警告便于排查
        await context.route("**/*", _route_handler)

        page = await context.new_page()
        page_file = workdir / "page.html"
        page_file.write_text(html, encoding="utf-8")
        # wait_until="load" 比 "networkidle" 更早返回；字体单独等一下更精确
        await page.goto(page_file.as_uri(), wait_until="load")

        # 中文字体就绪 —— 不做这一步会截到「豆腐块」
        await page.evaluate("document.fonts.ready.then(() => true)")

        # 要求等网络静默；模板无外链时应瞬时满足，超时也不致命（继续截图）
        try:
            await page.wait_for_load_state("networkidle", timeout=5_000)
        except Exception:  # noqa: BLE001 - 仅告警，不中断渲染
            logger.debug("[render] networkidle 未在 5s 内达成，继续截图")

        # 高度自适应：自己量内容高度，再用 full_page + clip 截取。
        #   · **不能**只用 clip：不带 full_page 时 clip 只作用于视口内，
        #     实测一张 1500px 高的页面会被裁成 viewport 的 600px（卡片腰斩）。
        #   · **也不能**只用 full_page：那样输出宽度 = 页面 scrollWidth，
        #     模板只要漏了 `body{margin:0}`（Chrome 默认左右各 8px），
        #     出来的就是 816px 宽而不是约定的 800px。
        # 两者一起用才能同时拿到「完整高度」和「精确宽度」。
        # 注意 documentElement.scrollHeight 永远 >= viewport 高：
        # 矮卡（<600px）会带一段空白尾巴，所以按 body 子元素的实际底边量高。
        metrics = await page.evaluate(
            "() => ({"
            "  w: document.documentElement.scrollWidth,"
            "  h: (() => { let m = 0;"
            "      for (const el of document.body.children) {"
            "        const r = el.getBoundingClientRect(); m = Math.max(m, r.bottom); }"
            "      return m > 0 ? Math.ceil(m) : document.documentElement.scrollHeight; })()"
            "})"
        )
        content_width = int((metrics or {}).get("w") or width)
        content_height = max(int((metrics or {}).get("h") or 0), 1)
        if content_width > width:
            logger.warning(
                "[render] 模板内容宽度 {}px 超过约定宽度 {}px，已按 {}px 裁剪；"
                "请检查模板是否漏了 body{{margin:0}} 或存在横向溢出".format(
                    content_width, width, width
                )
            )
        if content_height > _MAX_SNAPSHOT_HEIGHT:
            logger.warning(
                "[render] 内容高度 {}px 超过上限 {}px，已截断（检查是否有内容异常膨胀）".format(
                    content_height, _MAX_SNAPSHOT_HEIGHT
                )
            )
            content_height = _MAX_SNAPSHOT_HEIGHT

        clip = {"x": 0, "y": 0, "width": width, "height": content_height}
        png = await page.screenshot(type="png", full_page=True, clip=clip)
        # 超阈值才转 JPEG：小卡保持无损 PNG，避免为了「可能省几百 KB」牺牲清晰度。
        if len(png) <= _JPEG_THRESHOLD_BYTES:
            logger.info(
                f"[render] 输出 PNG | {len(png) / 1024:.0f}KB"
                f"（未超 {_JPEG_THRESHOLD_BYTES // 1024}KB 阈值，保持无损）"
            )
            return png
        # PNG 与 JPEG 是两套编码器，**不能靠改后缀**；page 还活着，同页再截一次即可
        # （只多一次编码，不重新加载页面，实测多花 ~0.2~0.4s）。
        jpeg = await page.screenshot(
            type="jpeg",
            quality=_JPEG_QUALITY,
            full_page=True,
            clip=clip,
        )
        logger.info(
            f"[render] 输出 JPEG(q{_JPEG_QUALITY}) | 尺寸={width}x{content_height} | "
            f"PNG={len(png) / 1024:.0f}KB → JPEG={len(jpeg) / 1024:.0f}KB | "
            f"省 {(1 - len(jpeg) / max(len(png), 1)) * 100:.0f}%"
        )
        return jpeg
    finally:
        # 无论成败都回收 context，避免页面/上下文泄漏把内存吃光
        try:
            await context.close()
        except Exception as exc:  # noqa: BLE001
            logger.warning(f"[render] 回收 BrowserContext 失败：{type(exc).__name__}: {exc}")
        # 临时 HTML 目录一并清掉（内含 page.html；图片在 IMAGE_CACHE_DIR，不在这里）
        shutil.rmtree(workdir, ignore_errors=True)


async def _route_handler(route: Any) -> None:
    """拦截请求：只放行本地/内嵌资源，外部 http(s) 一律阻断。"""
    url = route.request.url
    if url.startswith(_LOCAL_SCHEMES):
        await route.continue_()
        return
    logger.warning(f"[render] 已拦截模板中的外部请求（模板不应依赖外网）：{url[:160]}")
    await route.abort()


async def close_browser() -> None:
    """关闭全局 browser 并停止 Playwright。在 bot 的 on_shutdown 里调用。

    幂等：未启动过、或已关闭时调用都不报错（关机路径不该因为清理而抛异常）。
    """
    global _playwright, _browser
    if _browser is not None:
        try:
            await _browser.close()
            logger.info("[render] Chromium 已关闭")
        except Exception as exc:  # noqa: BLE001
            logger.warning(f"[render] 关闭 Chromium 失败（忽略）：{type(exc).__name__}: {exc}")
        finally:
            _browser = None

    if _playwright is not None:
        try:
            await _playwright.stop()
        except Exception as exc:  # noqa: BLE001
            logger.warning(f"[render] 停止 Playwright 失败（忽略）：{type(exc).__name__}: {exc}")
        finally:
            _playwright = None


# ---------------------------------------------------------------------------
# 命令行自测：不依赖 QQ、不依赖其他业务模块，直接产出一张图
# ---------------------------------------------------------------------------
def _sample_weapon_data() -> dict[str, Any]:
    """离线示例数据：**直接照抄「隼月」真实跑出来的卡片数据**。

    来源：用真实 Manifest 调 `plugins.weapon._build_card_data(「隼月」)` 后 dump 的快照
    （2026-09-21，Manifest version 244213.26.06.29.2000-1-bnet.65864）。

    为什么必须是真实快照 —— 这份数据的第一价值就是「与线上结构一致」：
      · **含 `frame`（框架 / 固有特性），且它与 `perk_pools` 互斥**：框架已从 Perk 列剥离，
        所以这里**不能**再出现 `{"title": "框架", ...}` 那种列；
      · `perk_pools` 只剩 枪管 / 弹匣 / 特性 / 握把 四列 —— 模组槽（武器模组 / 击杀记录器）
        与装饰列（武器皮肤）已按 `weapon.MOD_TYPE_NAMES` 过滤掉；
      · `stats` 的分母与 `displayAsNumeric` 都是真实值（RPM / 弹匣 / 后坐方向不画进度条）；
      · **`perks` 每项是 dict**（name / icon / icon_local / icon_src），不再是裸字符串 ——
        v4 起 perk 带图标，模板用 `perk.icon_src` 决定「画图」还是「首字徽标」。

    以前这里是一份**手写拼装体**（借隼月的名字、混入别人的「月之暗面」、多加一列假「框架」），
    会让离线示例图与真实 `/武器` 输出不一致、进而误导排查 —— 已按真实快照重写。

    ⚠️ 图片字段（icon_local / icon_src / screenshot_src）**一律留空串**：
       离线自检若写死某个 file:// 路径，在「没跑过 warmup、缓存里没这张图」的机器上
       会加载失败。留空正好走到模板的「首字徽标 / 空截图位」分支 —— 这条降级路径
       必须随时可用，让它天天被自检覆盖反而是好事。
    """
    def perk(name: str) -> dict[str, Any]:
        """perk 最小结构（无图标 → 模板回退首字徽标）。"""
        return {"name": name, "icon": "", "icon_local": "", "icon_src": ""}

    return {
        "name": "隼月",
        "type": "手炮",
        "rarity": "异域",
        "damage_type": "动能",
        "ammo_type": "主武器",
        # 隼月的 displayProperties.description 实测为空 ⇒ 模板的 .desc 区块不会渲染。
        # 这是真实行为（不是漏字段）；要演示描述区块换一把有描述的武器即可。
        "description": "",
        "icon": "",
        "icon_local": "",
        "icon_src": "",
        "screenshot": "",
        "screenshot_local": "",
        "screenshot_src": "",
        "item_hash": 3856705927,
        # 框架：识别链命中 socketCategories 里的「固有特性」分类（hash 3956125808）
        "frame": {
            "name": "超因果射击",
            "description": (
                "使用隼月造成最后一击和精准命中会获得“超因果充能”层数，"
                "提升对战斗人员的伤害。弹匣中最后一发弹药的伤害将根据层数大幅提升。"
                "只剩最后一发弹药时将隼月收起会移除此…"
            ),
            "icon": "",
            "icon_local": "",
            "icon_src": "",
        },
        "stats": [
            {"name": "伤害", "value": 84, "max": 100, "numeric": False},
            {"name": "射程", "value": 52, "max": 100, "numeric": False},
            {"name": "稳定性", "value": 63, "max": 100, "numeric": False},
            {"name": "操控性", "value": 71, "max": 100, "numeric": False},
            {"name": "填装速度", "value": 59, "max": 100, "numeric": False},
            {"name": "辅助瞄准", "value": 93, "max": 100, "numeric": False},
            {"name": "变焦", "value": 14, "max": 100, "numeric": False},
            {"name": "空中效率", "value": 26, "max": 100, "numeric": False},
            {"name": "弹药生成", "value": 52, "max": 100, "numeric": False},
            # 以下三项在游戏里是纯数字，不画进度条
            {"name": "每分钟发射数", "value": 140, "max": 100, "numeric": True},
            {"name": "弹匣", "value": 8, "max": 100, "numeric": True},
            {"name": "后坐方向", "value": 96, "max": 100, "numeric": True},
        ],
        "perk_pools": [
            {
                "title": "枪管",
                "perks": [
                    perk("箭头制退器"),
                    perk("枪膛修正钮"),
                    perk("螺旋膛线"),
                    perk("加长枪管"),
                    perk("槽化枪管"),
                    perk("全口径枪膛"),
                    perk("锻造膛线"),
                    perk("多边形膛线"),
                    perk("小口径枪膛"),
                    perk("高密度收束器"),
                    perk("膛线枪管"),
                ],
                "more": 0,
            },
            {"title": "弹匣", "perks": [perk("合金弹匣")], "more": 0},
            {
                "title": "特性",
                "perks": [
                    perk("强力首发"),
                    perk("测距仪"),
                    perk("移动目标"),
                    perk("杀人风"),
                    perk("速射瞄准"),
                    perk("风暴之眼"),
                    perk("腰射握把"),
                    perk("光速拔枪"),
                    perk("充盈"),
                    perk("变幻无常"),
                ],
                "more": 0,
            },
            {
                "title": "握把",
                "perks": [
                    perk("战斗握把"),
                    perk("重型握把"),
                    perk("聚合物握把"),
                    perk("光面握把"),
                    perk("糙面握把"),
                ],
                "more": 0,
            },
        ],
    }


def _sample_data_for(template_name: str) -> dict[str, Any]:
    """按模板名取对应的**离线示例数据**（供 CLI 自测出图用）。

    为什么单独拆一个模块 `core/card_samples.py` 而不是写在这里：
      21 张卡片的示例数据加起来有几十 KB，塞进本文件会把「渲染基础设施」变成
      「一坨数据」，本模块只保留一枚按需 import 的钩子。
    为什么必须按模板名取：Jinja 用的是 StrictUndefined，拿武器卡的数据去渲染
      PVP 卡会在第一个缺失变量处直接抛 RenderError —— 也就是
      `python -m core.img_renderer --template pvp_card.html` 根本跑不起来。
    """
    name = Path(template_name).name
    if name == "weapon_card.html":
        return _sample_weapon_data()

    try:
        from core.card_samples import SAMPLES
    except Exception as exc:  # noqa: BLE001 - 示例数据是锦上添花，缺了不该让 CLI 挂掉
        logger.warning(
            f"[render] 无法加载示例数据模块 core.card_samples：{type(exc).__name__}: {exc}"
        )
        return {}

    sample = SAMPLES.get(name)
    if sample is None:
        logger.warning(
            f"[render] {name} 没有登记示例数据，用空数据渲染（很可能报未定义变量）"
        )
        return {}
    return dict(sample)


def _main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(
        prog="python -m core.img_renderer",
        description="渲染一张卡片，用于本地验证（不需要 QQ）。",
    )
    parser.add_argument("--template", default="weapon_card.html", help="模板名（如 pvp_card.html）")
    parser.add_argument("--out", default="weapon_card.png", help="输出 PNG 路径")
    parser.add_argument("--width", type=int, default=DEFAULT_WIDTH, help="输出宽度（px）")
    parser.add_argument("--scale", type=int, default=1, help="设备像素比（2 = @2x）")
    parser.add_argument("--html", action="store_true", help="只导出 HTML，不启动浏览器")
    args = parser.parse_args(argv)

    async def _run() -> bytes:
        data = _sample_data_for(args.template)
        if args.html:
            return render_template_to_html(args.template, data).encode("utf-8")
        try:
            return await render_template(
                args.template, data, width=args.width, scale=args.scale
            )
        finally:
            await close_browser()

    try:
        payload = asyncio.run(_run())
    except RenderError as exc:
        print(f"[失败] {exc}", file=sys.stderr)
        return 1

    out = Path(args.out)
    out.write_bytes(payload)
    print(f"[完成] {out.resolve()} | {len(payload)} bytes")
    if out.suffix.lower() == ".png":
        # 顺带把尺寸打出来，便于确认「宽度 800 / 高度自适应」
        print(f"[尺寸] {_png_size(payload)}")
    return 0


def _png_size(png: bytes) -> str:
    """从 PNG 头部（IHDR）读宽高，避免为了打印尺寸再引一个图像库。"""
    if len(png) < 24 or png[:8] != b"\x89PNG\r\n\x1a\n":
        return "（非 PNG 或头部损坏）"
    width = int.from_bytes(png[16:20], "big")
    height = int.from_bytes(png[20:24], "big")
    return f"{width} x {height} px"


if __name__ == "__main__":  # pragma: no cover
    os.environ.setdefault("QQBOT_SRC_DIR", str(Path(__file__).resolve().parents[1]))
    raise SystemExit(_main())
